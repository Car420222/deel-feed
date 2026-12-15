#!/usr/bin/env python3
"""One-shot deal / price-error watcher for GitHub Actions.

Each run polls every RSS source once, posts qualifying new deals to Discord,
and exits. Seen IDs live in seen.json (committed back by the workflow) so a
deal is never posted twice.

Webhook URLs are read from the environment only. They are never logged,
written to seen.json, or written to the outbox.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
SEEN_PATH = os.environ.get("SEEN_PATH", os.path.join(BASE, "seen.json"))
OUTBOX_PATH = os.environ.get("OUTBOX_PATH", os.path.join(BASE, "outbox.json"))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("dealfeed")

SESSION = requests.Session()
SECRETS: set[str] = set()
WEBHOOK_RE = re.compile(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+", re.I)

CHANNEL_ORDER = [
    "DISCORD_DEALS_WEBHOOK",
    "DISCORD_WEBHOOK_TECH",
    "DISCORD_WEBHOOK_SNEAKERS",
    "DISCORD_WEBHOOK_FASHION",
    "DISCORD_WEBHOOK_FOOD",
    "DISCORD_WEBHOOK_COUPONS",
]
CHANNEL_HINT = {
    "DISCORD_DEALS_WEBHOOK": "price errors and fallback",
    "DISCORD_WEBHOOK_TECH": "tech / electronics",
    "DISCORD_WEBHOOK_SNEAKERS": "sneakers",
    "DISCORD_WEBHOOK_FASHION": "fashion",
    "DISCORD_WEBHOOK_FOOD": "food deals",
    "DISCORD_WEBHOOK_COUPONS": "coupon codes",
}
BLOCKING_STATUSES = {"posted", "capped", "seeded", "deduped"}
TIER_RANK = {"price_error": 3, "hot_deal": 2, "coupon": 1}
TIER_LABEL = {"price_error": "🚨 PRICE ERROR", "hot_deal": "🔥 HOT DEAL", "coupon": "🎟️ COUPON"}
CAT_EMOJI = {"tech": "💻", "sneakers": "👟", "fashion": "👕", "food": "🍔"}
CAT_LABEL = {"tech": "Tech & Electronics", "sneakers": "Sneakers", "fashion": "Fashion", "food": "Food"}

STORE_NAMES = {
    "amazon.com": "Amazon", "amazon": "Amazon", "walmart.com": "Walmart", "walmart": "Walmart",
    "bestbuy.com": "Best Buy", "bestbuy": "Best Buy", "best buy": "Best Buy",
    "target.com": "Target", "target": "Target", "nike.com": "Nike", "nike": "Nike",
    "adidas.com": "Adidas", "adidas": "Adidas", "costco.com": "Costco", "costco": "Costco",
    "ebay.com": "eBay", "ebay.io": "eBay", "woot.com": "Woot", "woot!": "Woot",
    "electronics.woot!": "Woot", "newegg.com": "Newegg", "newegg": "Newegg",
    "homedepot.com": "Home Depot", "lowes.com": "Lowe's", "macys.com": "Macy's",
    "nordstrom.com": "Nordstrom", "nordstromrack.com": "Nordstrom Rack",
    "nordstrom rack": "Nordstrom Rack", "nordstromrack": "Nordstrom Rack",
    "kohls.com": "Kohl's", "samsclub.com": "Sam's Club",
    "bhphotovideo.com": "B&H", "bhphoto.com": "B&H", "b&h": "B&H", "b&h photo": "B&H",
    "dell.com": "Dell", "hp.com": "HP", "lenovo.com": "Lenovo", "apple.com": "Apple",
    "footlocker.com": "Foot Locker", "foot locker": "Foot Locker", "footlocker": "Foot Locker",
    "dickssportinggoods.com": "Dick's Sporting Goods", "jcpenney.com": "JCPenney",
    "microcenter.com": "Micro Center", "adorama.com": "Adorama", "gamestop.com": "GameStop",
    "6pm.com": "6pm", "zappos.com": "Zappos", "rei.com": "REI",
}
STORE_CONTAINS = (
    ("nordstrom rack", "Nordstrom Rack"),
    ("foot locker", "Foot Locker"),
    ("best buy", "Best Buy"),
    ("b&h", "B&H"),
    ("walmart", "Walmart"),
    ("newegg", "Newegg"),
    ("costco", "Costco"),
    ("adidas", "Adidas"),
    ("amazon", "Amazon"),
    ("target", "Target"),
    ("nike", "Nike"),
)

NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "media": "http://search.yahoo.com/mrss/",
    "dn": "https://www.dealnews.com/ns/rss/1.1.htm",
}
TAG_RE = re.compile(r"<[^>]+>")
MONEY = r"\$\s?(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
STOP = {"free", "shipping", "s", "h", "with", "at", "the", "and", "for", "w", "more", "off", "a", "of", "in"}
SHOE_WORDS = [
    "shoes", "shoe", "sneaker", "sneakers", "jordan", "air max", "air force 1", "dunk", "slides",
    "boots", "samba", "gazelle", "yeezy", "pegasus", "cleats", "sandals", "footwear", "trainers",
]
BRAND_ONLY = ("nike", "adidas", "reebok", "puma", "vans", "converse", "new balance", "ugg")
CODE_STOP = {
    "SAVE", "HERE", "CODE", "WITH", "CHECKOUT", "APPLY", "CLIP", "THE", "THIS", "PAGE", "PRICE",
    "WHEN", "BELOW", "ABOVE", "AUTO", "APPLIED", "PROMO", "COUPON", "DISCOUNT", "FREE", "SHIPPING",
    "REQUIRED", "NEEDED", "INSTEAD", "AND", "FOR", "CART", "USE", "ENTER", "GET", "OFF", "THAT", "WILL",
}
_last_post = [0.0]


def load_config():
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    for key in ("sources", "tiers", "routing", "limits", "categories", "colors"):
        if key not in cfg:
            raise SystemExit(f"config.json missing {key}")
    return cfg


CFG = load_config()


def scrub(value):
    text = str(value)
    for sec in SECRETS:
        if sec:
            text = text.replace(sec, "<webhook>")
    return WEBHOOK_RE.sub("<webhook>", text)


def empty_seen():
    return {"version": 1, "seeded": False, "sources_seeded": {}, "seen": {}}


def load_seen(path=None):
    path = path or SEEN_PATH
    if not os.path.exists(path):
        log.info("seen.json not found; this run can seed")
        return empty_seen()
    try:
        with open(path) as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        log.error("seen.json is corrupt (%s); refusing to continue so deals are not reposted", exc)
        raise SystemExit(1)
    if not isinstance(data, dict) or not isinstance(data.get("seen"), dict):
        log.error("seen.json has an unexpected shape; refusing to continue so deals are not reposted")
        raise SystemExit(1)
    data.setdefault("version", 1)
    data.setdefault("seeded", False)
    data.setdefault("sources_seeded", {})
    return data


def prune_seen(data):
    limits = CFG["limits"]
    cutoff = time.time() - float(limits.get("seen_retention_days", 30)) * 86400
    seen = data["seen"]
    for key, rec in list(seen.items()):
        if float(rec.get("ts") or 0) < cutoff:
            del seen[key]
    cap = int(limits.get("seen_max_entries", 4000))
    if len(seen) > cap:
        oldest = sorted(seen.items(), key=lambda kv: float(kv[1].get("ts") or 0))
        for key, _rec in oldest[: len(seen) - cap]:
            del seen[key]
    return data


def save_json_atomic(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def save_seen(data, path=None):
    path = path or SEEN_PATH
    prune_seen(data)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if os.path.exists(path):
        with open(path) as handle:
            if handle.read() == payload:
                return False
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        handle.write(payload)
    os.replace(tmp, path)
    return True


def strip_html(raw):
    text = raw or ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", "\n", text)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def money(value):
    try:
        return float(str(value).replace(",", "").replace("$", "").strip())
    except Exception:
        return None


def parse_date(value):
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except Exception:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return None


def first_img(raw):
    match = re.search(r"<img[^>]+src=['\"]([^'\"]+)['\"]", raw or "", re.I)
    if not match:
        return None
    url = html.unescape(match.group(1))
    if url.startswith("//"):
        return "https:" + url
    return url


def title_key(title):
    text = title.lower()
    text = re.sub(r"\$\s?[\d,.]+", " ", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    words = [word for word in text.split() if word not in STOP]
    return " ".join(words[:9])


def norm_store(name):
    if not name:
        return None
    cleaned = name.strip()
    key = cleaned.lower().replace("www.", "")
    if key in STORE_NAMES:
        return STORE_NAMES[key]
    for needle, canonical in STORE_CONTAINS:
        if needle in key:
            return canonical
    if "." in key and " " not in key:
        return key.split(".")[0].capitalize()
    return cleaned


def guess_store_from_text(title, text):
    patterns = [
        r"\bat ([A-Z][\w'&.\- ]{1,30}?)(?:\s*[\(\|!,.]|$|\s+(?:for|w/|with)\b)",
        r"^([A-Z][\w'&.\- ]{1,25}?)\s*(?:\[[^\]]*\])?\s+(?:has|offers|is offering)\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, title) or re.search(pattern, (text or "")[:200])
        if not match:
            continue
        cand = match.group(1).strip()
        if 1 < len(cand) < 30 and not cand.lower().startswith(("select", "various")):
            return norm_store(cand)
    blob = (text or "").lower()
    for domain, store_name in STORE_NAMES.items():
        if "." in domain and domain in blob:
            return store_name
    return None


def remember_store_from_title(item):
    if item.get("store"):
        item["store"] = norm_store(item["store"])
        return
    title = item.get("title") or ""
    low = title.lower()
    for store_name in CFG.get("boosted_stores", []):
        if re.search(r"(?<![a-z0-9])" + re.escape(store_name.lower()) + r"(?![a-z0-9])", low):
            item["store"] = store_name
            return
    item["store"] = guess_store_from_text(title, item.get("text") or "")


def is_boosted(store):
    if not store:
        return False
    return store.lower() in {name.lower() for name in CFG.get("boosted_stores", [])}


def parse_feed(src, content):
    root = ET.fromstring(content)
    out = []
    for node in root.findall(".//item"):
        title = html.unescape((node.findtext("title") or "").strip())
        link = (node.findtext("link") or "").strip()
        guid = (node.findtext("guid") or link).strip()
        desc = node.findtext("description") or ""
        encoded = node.findtext("content:encoded", default="", namespaces=NS) or ""
        body_html = encoded or desc
        text = strip_html(body_html)
        if encoded and desc:
            text += "\n" + strip_html(desc)
        image = None
        store = None
        score = None
        price_hint = None
        merchant_link = None
        cats = [html.unescape(cat.text or "") for cat in node.findall("category")]
        if src["type"] == "slickdeals":
            match = re.search(r"thread-(\d+)", guid)
            if match:
                guid = "sd-" + match.group(1)
            image = first_img(encoded) or first_img(desc)
            match = re.search(r"Thumb Score:\s*([+-]?\d+)", encoded)
            if match:
                score = int(match.group(1))
            match = re.search(r'data-product-exitWebsite="([^"]+)"', encoded)
            if match and match.group(1) and "slickdeals" not in match.group(1):
                store = norm_store(match.group(1))
            for href in re.findall(r'href="(https://slickdeals\.net/click\?[^"]+)"', encoded):
                query = parse_qs(urlparse(html.unescape(href)).query)
                if "trd" in query and query["trd"][0].startswith("http"):
                    merchant_link = query["trd"][0]
                    break
        elif src["type"] == "dealnews":
            image = first_img(desc)
            media = node.find("media:content", NS)
            if media is not None and media.get("url"):
                image = media.get("url")
            store = norm_store(node.findtext("dn:retailer", default="", namespaces=NS))
            price = node.findtext("dn:price", default="", namespaces=NS)
            if price:
                price_hint = money(price)
            cats.append(node.findtext("dn:category", default="", namespaces=NS) or "")
            guid = re.sub(r"\?.*$", "", guid)
        elif src["type"] == "techbargains":
            image = (node.findtext("imagelink") or "").strip() or first_img(desc)
            store = norm_store(node.findtext("vendorname"))
            merchant_link = link
        else:
            image = first_img(desc) or first_img(encoded)
            match = re.match(r"^(Amazon|Walmart|Target|Best Buy|eBay|Costco|Newegg|Woot!?)\s+-\s+", title)
            if match:
                store = norm_store(match.group(1))
                title = title[match.end():]
            match = re.search(r"\bAt ([A-Z][\w.]+(?:\.com)?)", strip_html(desc))
            if not store and match:
                store = norm_store(match.group(1))
        if not store:
            store = guess_store_from_text(title, text)
        out.append({
            "source": src["name"],
            "curated": bool(src.get("curated")),
            "hot_without_pct": bool(src.get("hot_without_pct")),
            "default_category": src.get("default_category"),
            "guid": guid,
            "title": re.sub(r"\s+", " ", title).strip(),
            "link": link,
            "merchant_link": merchant_link,
            "text": text,
            "image": image,
            "store": store,
            "score": score,
            "price_hint": price_hint,
            "feed_categories": [cat for cat in cats if cat],
            "published": parse_date(node.findtext("pubDate")),
        })
    return out[:100]


def extract_prices(item):
    title, text = item["title"], item["text"]
    blob = title + "\n" + text
    new = None
    candidates = []
    for match in re.finditer(MONEY, title):
        before = title[max(0, match.start() - 12):match.start()].lower()
        after = title[match.end():match.end() + 10].lower()
        if re.search(r"(off|save|under|over|up to|w/|with)\s*$", before) or after.lstrip().startswith("off"):
            continue
        if re.match(r"\s*(shipping|s&h|gift card|walmart cash|back|a pop|each|per)\b", after):
            continue
        candidates.append(money(match.group(1)))
    if candidates:
        new = candidates[0]
    if new is None and item.get("price_hint"):
        new = item["price_hint"]
    if new is None:
        match = re.search(r"(?:for|only|now|price:?|sale price:?|drops? to|down to)\s*(?:just\s*)?" + MONEY, text, re.I)
        if match:
            new = money(match.group(1))
    old = None
    patterns = [
        r"(?:down from|was|orig(?:inally|\.)?|reg(?:ularly|\.)?|list(?: price)?|msrp|retail(?:s| price)?|normally|valued at|compare at)\s*(?:price\s*)?(?:of\s*)?(?:~\s*)?" + MONEY,
        MONEY + r"\s*(?:->|→)\s*\$",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, blob, re.I):
            value = money(match.group(1))
            if value and (new is None or value > new * 1.05) and value < 100000:
                old = value
                break
        if old:
            break
    pct = None
    if old and new is not None and old > new:
        pct = round((old - new) / old * 100)
    if pct is None:
        title_l = title.lower()
        match = re.search(r"(\d{1,2})%\s*off", title_l)
        if match and "up to" not in title_l[max(0, match.start() - 7):match.start()]:
            pct = int(match.group(1))
        else:
            found = []
            for match in re.finditer(r"(\d{1,2})%\s*off", blob, re.I):
                pre = blob[max(0, match.start() - 8):match.start()].lower()
                if "up to" in pre or "extra" in pre:
                    continue
                found.append(int(match.group(1)))
            found = [value for value in found if 0 < value < 100]
            if found and new is not None:
                pct = max(found)
        if pct is not None and old is None and new is not None and 0 < pct < 100:
            old = round(new / (1 - pct / 100), 2)
    if pct is not None and not (0 < pct < 100):
        pct = None
    return new, old, pct


def kw_hit(words, blob):
    for word in words:
        word = word.strip().lower()
        if not word:
            continue
        # "80-Pc" is a pack count, not a PC.
        if word == "pc":
            if re.search(r"(?<![a-z0-9])(?<![\d]-)(?<![\d] )pc(?![a-z0-9])", blob):
                return word
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", blob):
            return word
    return None


def looks_like_food_title(title):
    """Restaurant, grocery, or delivery-app deals. Bare 'food' or 'free' is not enough."""
    low = (title or "").lower()
    if re.search(r"\b(coffee maker|air fryer|instant pot|pizza oven)\b", low):
        return False
    cats = CFG.get("categories") or {}
    if kw_hit(cats.get("food_chains") or [], low):
        return True
    if kw_hit(cats.get("food_items") or [], low):
        return True
    return False


def find_expiration(item):
    """Short expiration phrase from the title or the start of the body, if any."""
    title = item.get("title") or ""
    blob = title + "\n" + (item.get("text") or "")[:600]
    titled = re.search(
        r"\b(today only|ends tonight|ends today|tonight only|\d{1,2}(?::\d{2})?\s*[ap]m\s*(?:-|–|to)\s*\d{1,2}(?::\d{2})?\s*[ap]m(?:\s+tonight)?|\d{1,2}\s*-\s*\d{1,2}\s*[ap]m(?:\s+tonight)?)\b",
        title,
        re.I,
    )
    if titled:
        return re.sub(r"\s+", " ", titled.group(0)).strip()
    if re.search(r"\b(today only|ends tonight|ends today)\b", blob, re.I):
        return "Today only"
    dated = re.search(
        r"(?:expires?|valid (?:through|until|thru)|through|thru|until|ends)\s+"
        r"([A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?|\d{1,2}/\d{1,2}(?:/\d{2,4})?)",
        blob,
        re.I,
    )
    if dated:
        return re.sub(r"\s+", " ", dated.group(0)).strip()[:48]
    named = re.search(
        r"\b((?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?)\b",
        title,
        re.I,
    )
    if named:
        return named.group(1)
    return None


def food_skip_title(title):
    low = (title or "").lower()
    return bool(re.search(
        r"\b(gift cards?|cigars?|wines?|vodka|whiskey|whisky|bourbon|tequila|play\s?set|cookbook|wrapping paper|beanies?|ornaments?)\b",
        low,
    ))


def food_offer(item, ev):
    """Why a food item is worth posting, or None when it is low-value noise."""
    if ev.get("roundup") or food_skip_title(item.get("title")):
        return None
    title = item.get("title") or ""
    low = title.lower()
    pct = ev.get("pct_off")
    coupon = ev.get("coupon")
    new = ev.get("price_new")
    cents = re.search(r"\b(\d{1,2})\s*¢", title)
    if cents and new is None:
        new = int(cents.group(1)) / 100.0
        ev["price_new"] = new
    free_word = bool(re.search(r"\bfree\b", low)) and not re.search(r"\bfree shipping\b", low)
    chains = CFG.get("categories", {}).get("food_chains") or []
    items = CFG.get("categories", {}).get("food_items") or []
    chain = kw_hit(chains, low)
    # Ignore a food word that is only part of the restaurant name ("burger" in Burger King).
    stripped = low
    for name in chains:
        stripped = stripped.replace(name, " ")
    food_noun = kw_hit(items, stripped)
    if free_word and (food_noun or re.search(r"\beat free\b|\bfree (?:with|w/)\s+purchase\b", low)):
        ev["price_is_free"] = True
        return "free"
    if re.search(r"\bbogo\b|buy one,? get one|buy 1,? get 1|\bb1g1\b", low):
        return "bogo"
    hot_min = int(CFG.get("tiers", {}).get("food_hot_min_pct", 40))
    if ev.get("error_keyword") or (pct is not None and pct >= CFG["tiers"]["price_error_min_pct"]):
        return "price error"
    if pct is not None and pct >= hot_min:
        return "discount"
    delivery = bool(re.search(r"doordash|uber\s*eats|ubereats|grubhub|postmates", low))
    if delivery and coupon:
        return "delivery code"
    if chain and re.search(r"\b(?:only|just)\s+\$\s?1(?:\.00)?\b", low):
        return "dollar deal"
    if new is not None and new < 1:
        return "under a dollar"
    if re.search(r"\b(meal|feast|combo)\b", low) and re.search(r"\$\s?\d", low) and (chain or food_noun):
        return "meal deal"
    if coupon and (delivery or chain):
        return "coupon code"
    return None


def classify_category(item):
    cats = CFG["categories"]
    title = item["title"].lower()
    if looks_like_food_title(title):
        return "food"
    feedcats = " ".join(item.get("feed_categories") or []).lower()
    for scope in (title, feedcats):
        hit = kw_hit(cats["sneakers"], scope)
        if hit:
            if hit in BRAND_ONLY and not kw_hit(SHOE_WORDS, scope):
                if kw_hit(cats["fashion"], scope):
                    return "fashion"
                if kw_hit(cats["tech"], scope):
                    return "tech"
            return "sneakers"
        # Apparel words beat an incidental "laptop"/"pc" mention (a backpack
        # with a laptop sleeve is fashion).
        if kw_hit(cats["fashion"], scope):
            return "fashion"
        if kw_hit(cats["tech"], scope):
            return "tech"
    default = item.get("default_category")
    if default in ("tech", "fashion", "sneakers", "food"):
        return default
    return None


def error_keyword(item):
    tiers = CFG["tiers"]
    title_l = item["title"].lower()
    blob = (item["title"] + "\n" + item["text"]).lower()
    if any(phrase in blob for phrase in tiers.get("error_keyword_exclude", [])):
        return None
    for keyword in tiers["price_error_keywords"]:
        if r"\d{2}%" in keyword:
            match = re.search(r"\b(\d{2})%\s*off", title_l)
            if match and int(match.group(1)) >= tiers.get("price_error_keyword_min_pct_in_list", 80) and "up to" not in title_l:
                return match.group(0)
            continue
        if "glitch" in keyword:
            if re.search(keyword, title_l):
                return "glitch"
            continue
        if re.search(keyword, blob):
            return re.sub(r"\\[bB]|\\", "", keyword)
    return None


def find_coupon(item):
    coupons = CFG["coupons"]
    if not coupons.get("enabled", True):
        return None
    blob = item["title"] + "\n" + item["text"]
    for pattern in coupons["patterns"]:
        for match in re.finditer(pattern, blob, re.I):
            code = match.group(1).strip("*")
            if code.upper() in CODE_STOP or len(code) < 4:
                continue
            raw = blob[match.start(1):match.end(1)]
            if raw != raw.upper():
                continue
            if not (any(ch.isdigit() for ch in raw) or len(raw) >= 5):
                continue
            return code
    return None


def is_roundup(item):
    title = item["title"].lower()
    return any(re.search(pattern, title) for pattern in CFG.get("roundup_patterns", []))


def is_video_game(item):
    """Console game listings, not the console, a controller, or a dock."""
    title = item["title"].lower()
    if not re.search(
        r"\b(?:ps[45]|playstation\s*[45]|xbox (?:series [xs]|one)|nintendo switch|switch 2)\b",
        title,
    ):
        return False
    if re.search(r"\b(console|controller|dock|headset|joy-?con|steering wheel)\b", title):
        return False
    if re.search(r"\boled\b", title) and not re.search(r"\b(game|edition|collection|trilogy)\b", title):
        return False
    return True


def evaluate(item):
    tiers = CFG["tiers"]
    result = {"post": False, "reason": "", "boosted": is_boosted(item.get("store"))}
    title_l = item["title"].lower()
    for phrase in CFG.get("exclude_keywords", []):
        if phrase.lower() in title_l:
            result["reason"] = "excluded keyword"
            return result
    for pattern in CFG.get("exclude_title_patterns", []):
        if re.search(pattern, title_l):
            result["reason"] = "excluded title"
            return result
    if is_video_game(item):
        result["reason"] = "video game"
        return result
    category = classify_category(item)
    new, old, pct = extract_prices(item)
    err_kw = error_keyword(item)
    coupon = find_coupon(item)
    # A roundup title ("up to 60% off", "deals at") must not inherit a
    # was/now pair scraped from a different product in the body.
    roundup = is_roundup(item)
    if roundup:
        pct = None
        old = None
        new = None
    result.update({
        "category": category,
        "price_new": new,
        "price_old": old,
        "pct_off": pct,
        "error_keyword": err_kw,
        "coupon": coupon,
        "roundup": roundup,
    })
    if category == "food":
        offer = food_offer(item, result)
        result["expires"] = find_expiration(item)
        if offer == "price error":
            result.update({"post": True, "tier": "price_error", "reason": offer, "food_reason": offer})
        elif offer in ("delivery code", "coupon code"):
            result.update({"post": True, "tier": "coupon", "reason": offer, "food_reason": offer})
        elif offer:
            result.update({"post": True, "tier": "hot_deal", "reason": offer, "food_reason": offer})
        else:
            result["reason"] = "roundup" if roundup else "below food bar"
        return result
    if not category:
        result["reason"] = "not tech/fashion/sneakers/food"
        return result
    penny = new is not None and new <= 0.01
    if err_kw or penny or (pct is not None and pct >= tiers["price_error_min_pct"]):
        result.update({"post": True, "tier": "price_error", "reason": "price error"})
        return result
    hot_min = tiers["hot_deal_min_pct_boosted"] if result["boosted"] else tiers["hot_deal_min_pct"]
    if pct is not None and pct >= hot_min:
        result.update({"post": True, "tier": "hot_deal", "reason": "discount"})
        return result
    if item.get("hot_without_pct") and not roundup:
        result.update({"post": True, "tier": "hot_deal", "reason": "slickdeals frontpage/popular"})
        return result
    # Roundups ("up to 60% off") often repeat one sitewide code across many
    # headlines. Single-product posts with a code still qualify.
    if coupon and not roundup:
        result.update({"post": True, "tier": "coupon", "reason": "coupon code"})
        return result
    result["reason"] = "roundup" if roundup else "below thresholds"
    return result


def fmt_money(value):
    return "$" + format(value, ",.2f")


def build_payload(item, ev):
    tier = ev["tier"]
    category = ev["category"]
    title = CAT_EMOJI.get(category, "🏷️") + " " + item["title"]
    if len(title) > 250:
        title = title[:247] + "..."
    store = item.get("store")
    lines = ["**" + TIER_LABEL[tier] + "**"]
    if ev.get("boosted") and store:
        lines.append("**" + store.replace("*", "") + "**")
    new, old, pct = ev.get("price_new"), ev.get("price_old"), ev.get("pct_off")
    if ev.get("price_is_free") or ev.get("food_reason") == "free":
        lines.append("**FREE**")
    elif old and new is not None and old > new:
        lines.append("~~" + fmt_money(old) + "~~ → **" + fmt_money(new) + "**")
    elif new is not None:
        lines.append("**" + fmt_money(new) + "**")
    if pct:
        lines.append("# " + str(pct) + "% OFF")
    if ev.get("coupon"):
        code = str(ev["coupon"]).replace("`", "")
        lines.append("🎟️ Code: `" + code + "`")
    if ev.get("expires"):
        lines.append("⏳ " + str(ev["expires"]))
    if ev.get("error_keyword") and tier == "price_error":
        lines.append("_Flagged by keyword: " + str(ev["error_keyword"]) + "_")
    if item.get("published"):
        lines.append("🕒 <t:" + str(int(item["published"].timestamp())) + ":R>")
    source_value = item["source"]
    if item.get("score") is not None:
        source_value += " (👍 " + format(item["score"], "+d") + ")"
    store_value = (store or "See deal").replace("*", "")
    if ev.get("boosted") and store:
        store_value = "**" + store_value + "**"
    embed = {
        "title": title,
        "url": item["link"],
        "description": "\n".join(lines)[:4000],
        "color": CFG["colors"].get(tier, 3447003),
        "fields": [
            {"name": "Store", "value": store_value[:1024], "inline": True},
            {"name": "Category", "value": CAT_LABEL.get(category, category), "inline": True},
            {"name": "Source", "value": source_value[:1024], "inline": True},
        ],
        "footer": {"text": CFG.get("bot_username", "Price Error Bot") + " • verify price at checkout"},
    }
    if store:
        embed["author"] = {"name": store.replace("*", "")[:256]}
    if item.get("merchant_link") and item["merchant_link"] != item["link"]:
        embed["fields"].append({
            "name": "Links",
            "value": "[Deal page](" + item["link"] + ") • [Store page](" + item["merchant_link"] + ")",
            "inline": False,
        })
    if item.get("image") and str(item["image"]).startswith("http"):
        embed["thumbnail"] = {"url": item["image"]}
    if item.get("published"):
        embed["timestamp"] = item["published"].isoformat()
    payload = {
        "username": CFG.get("bot_username", "Price Error Bot"),
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }
    if CFG.get("bot_avatar_url"):
        payload["avatar_url"] = CFG["bot_avatar_url"]
    return payload


def intended_env(ev):
    for rule in CFG["routing"]["rules"]:
        if "tier" in rule and rule["tier"] != ev["tier"]:
            continue
        if "category" in rule and rule["category"] != ev["category"]:
            continue
        env = rule["env"]
        if isinstance(env, list):
            env = env[0]
        return env
    return CFG["routing"]["fallback_env"]


_fallback_logged = set()


def resolve_webhook(env_name):
    """Return (env_name_used, url) or (None, None).

    Food tries DISCORD_WEBHOOK_FOOD, then DISCORD_WEBHOOK_COUPONS, then the
    global fallback. Other channels fall straight back to the global fallback.
    Webhook values are never logged.
    """
    chain = [env_name]
    if env_name == "DISCORD_WEBHOOK_FOOD":
        chain.append("DISCORD_WEBHOOK_COUPONS")
    fallback = CFG["routing"]["fallback_env"]
    if fallback not in chain:
        chain.append(fallback)
    for name in chain:
        url = os.environ.get(name, "").strip()
        if not url:
            continue
        SECRETS.add(url)
        if name != env_name and (env_name, name) not in _fallback_logged:
            _fallback_logged.add((env_name, name))
            log.info("env %s unset; using %s", env_name, name)
        return name, url
    return None, None


def discord_post(url, payload):
    gap = CFG["limits"].get("min_seconds_between_discord_posts", 1.2)
    for _attempt in range(5):
        wait = _last_post[0] + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            response = SESSION.post(url, params={"wait": "true"}, json=payload, timeout=20)
        except Exception as exc:
            log.warning("discord post error: %s", scrub(exc))
            time.sleep(3)
            continue
        _last_post[0] = time.time()
        if response.status_code == 429:
            retry_after = 2.0
            try:
                retry_after = float(response.json().get("retry_after", 2))
            except Exception:
                header = response.headers.get("Retry-After")
                if header:
                    try:
                        retry_after = float(header)
                    except ValueError:
                        retry_after = 2.0
            log.warning("discord 429, retry_after=%.2fs", retry_after)
            time.sleep(retry_after + 0.2)
            continue
        if response.status_code >= 500:
            log.warning("discord %s, retrying", response.status_code)
            time.sleep(3)
            continue
        if not (200 <= response.status_code < 300):
            log.warning("discord rejected post: HTTP %s %s", response.status_code, scrub(response.text[:200]))
        return response.status_code
    return None


def rank(ev, item):
    food_rank = {
        "price error": 4,
        "free": 3,
        "bogo": 3,
        "delivery code": 2,
        "dollar deal": 2,
        "meal deal": 2,
        "under a dollar": 2,
        "discount": 1,
        "coupon code": 1,
    }.get(ev.get("food_reason"), 0)
    return (
        TIER_RANK[ev["tier"]],
        food_rank,
        1 if ev.get("boosted") else 0,
        ev.get("pct_off") or 0,
        item.get("score") or 0,
    )


def _cap_posts(pairs, *, first_run, posted_today, first_cap, run_cap, day_cap):
    cap = first_cap if first_run else run_cap
    room = int(day_cap) - int(posted_today)
    cap = max(0, min(int(cap), room))
    ordered = sorted(pairs, key=lambda pair: rank(pair[1], pair[0]), reverse=True)
    return ordered[:cap], ordered[cap:]


def select_for_run(qualifying, *, first_run, posted_today, food_first_run=None, food_posted_today=0):
    """Non-food keeps the shared 6/24 caps. Food uses its own smaller caps."""
    if food_first_run is None:
        food_first_run = first_run
    limits = CFG["limits"]
    food = [pair for pair in qualifying if pair[1].get("category") == "food"]
    other = [pair for pair in qualifying if pair[1].get("category") != "food"]
    other_keep, other_drop = _cap_posts(
        other,
        first_run=first_run,
        posted_today=posted_today,
        first_cap=limits["first_run_seed_posts"],
        run_cap=limits["max_posts_per_run"],
        day_cap=limits["max_posts_per_day"],
    )
    food_keep, food_drop = _cap_posts(
        food,
        first_run=food_first_run,
        posted_today=food_posted_today,
        first_cap=limits.get("food_first_run_seed_posts", 2),
        run_cap=limits.get("max_food_posts_per_run", 2),
        day_cap=limits.get("max_food_posts_per_day", 8),
    )
    return other_keep + food_keep, other_drop + food_drop


def item_key(item):
    if item["source"].startswith("Slickdeals"):
        return "slickdeals:" + item["guid"]
    return item["source"].split()[0].lower() + ":" + item["guid"]


def prefer_item(candidate, current):
    """True when candidate should replace current as the canonical copy of a deal."""
    cand_hot = bool(candidate.get("hot_without_pct"))
    curr_hot = bool(current.get("hot_without_pct"))
    if cand_hot != curr_hot:
        return cand_hot
    return (candidate.get("score") or -10**9) > (current.get("score") or -10**9)


def should_skip_seen(prev, item):
    """True when an existing seen record should block this observation."""
    status = prev.get("status")
    if status in BLOCKING_STATUSES or not status:
        return True
    # A deal that was only seen on a non-highlight feed can still be posted
    # once it shows up on Slickdeals frontpage or popular.
    if item.get("hot_without_pct") and not prev.get("hot"):
        return False
    return True


def count_posted_since(data, seconds, category=None, exclude_category=None):
    cutoff = time.time() - seconds
    total = 0
    for rec in data["seen"].values():
        if rec.get("status") != "posted" or float(rec.get("ts") or 0) < cutoff:
            continue
        if category is not None and rec.get("category") != category:
            continue
        if exclude_category is not None and rec.get("category") == exclude_category:
            continue
        total += 1
    return total


def blocking_title_keys(data):
    hours = float(CFG["limits"].get("cross_source_title_dedupe_hours", 72))
    cutoff = time.time() - hours * 3600
    keys = set()
    for rec in data["seen"].values():
        title = rec.get("title_key")
        if not title or rec.get("status") not in BLOCKING_STATUSES:
            continue
        if float(rec.get("ts") or 0) >= cutoff:
            keys.add(title)
    return keys


def fetch(src):
    headers = {
        "User-Agent": CFG["user_agent"],
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    timeout = CFG.get("fetch_timeout_seconds", 15)
    try:
        response = SESSION.get(src["url"], headers=headers, timeout=timeout)
    except Exception as exc:
        log.warning("[%s] fetch error: %s", src["name"], scrub(exc))
        return None
    if response.status_code != 200:
        log.warning("[%s] HTTP %s", src["name"], response.status_code)
        return None
    try:
        items = parse_feed(src, response.content)
    except Exception as exc:
        log.warning("[%s] parse error: %s", src["name"], scrub(exc))
        return None
    for item in items:
        item["hot_without_pct"] = bool(src.get("hot_without_pct"))
        remember_store_from_title(item)
    log.info("[%s] fetched %d items", src["name"], len(items))
    return items


def too_old(item):
    published = item.get("published")
    if not published:
        return False
    max_age = float(CFG["limits"].get("max_item_age_hours", 36)) * 3600
    return time.time() - published.timestamp() > max_age


def age_histogram(pairs):
    now = time.time()
    buckets = {"<1h": 0, "<6h": 0, "<24h": 0, "older": 0, "undated": 0}
    for item, _ev in pairs:
        published = item.get("published")
        if not published:
            buckets["undated"] += 1
            continue
        age = now - published.timestamp()
        if age < 3600:
            buckets["<1h"] += 1
        elif age < 6 * 3600:
            buckets["<6h"] += 1
        elif age < 24 * 3600:
            buckets["<24h"] += 1
        else:
            buckets["older"] += 1
    return buckets


def channel_counts(pairs):
    counts = {env: 0 for env in CHANNEL_ORDER}
    for _item, ev in pairs:
        env = intended_env(ev)
        counts[env] = counts.get(env, 0) + 1
    return counts


def format_counts(counts):
    lines = []
    for env in CHANNEL_ORDER:
        lines.append(f"  {env}: {counts.get(env, 0)} ({CHANNEL_HINT.get(env, '')})")
    extra = [f"  {env}: {n}" for env, n in counts.items() if env not in CHANNEL_ORDER and n]
    return "\n".join(lines + extra)


def write_step_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a") as handle:
        handle.write(text)
        if not text.endswith("\n"):
            handle.write("\n")


def fallback_configured():
    name = CFG["routing"]["fallback_env"]
    return bool(os.environ.get(name, "").strip())


def webhook_names():
    names = [CFG["routing"]["fallback_env"]]
    for rule in CFG["routing"]["rules"]:
        env = rule["env"]
        names.extend(env if isinstance(env, list) else [env])
    # preserve order, drop dupes
    seen = set()
    ordered = []
    for name in names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def remember(data, item, status, now, category=None):
    data["seen"][item["key"]] = {
        "ts": now,
        "title_key": item.get("tkey") or "",
        "source": item.get("source") or "",
        "status": status,
        "hot": bool(item.get("hot_without_pct")),
        "category": category or "",
    }


def build_outbox(pairs):
    deals = []
    for item, ev in pairs:
        deals.append({
            "env": intended_env(ev),
            "title": item["title"],
            "link": item["link"],
            "tier": ev["tier"],
            "category": ev["category"],
            "store": item.get("store"),
            "payload": build_payload(item, ev),
        })
    return {"version": 1, "deals": deals}


def poll(dry_run=False):
    global CFG
    CFG = load_config()
    configured = fallback_configured()
    effective_dry = dry_run or not configured
    present = [name for name in webhook_names() if os.environ.get(name, "").strip()]
    log.info("webhook env vars set: %s", ", ".join(present) or "none")
    if dry_run:
        log.info("dry-run: evaluating feeds only; nothing will be posted or recorded")
    elif not configured:
        log.warning(
            "%s is not set; dry run (no posts, seen IDs unchanged). "
            "Add it under Settings > Secrets and variables > Actions.",
            CFG["routing"]["fallback_env"],
        )

    data = load_seen()
    blocking_titles = blocking_title_keys(data)
    succeeded = []
    failed = []
    observations = []

    sources = [src for src in CFG["sources"] if src.get("enabled") is not False]
    for index, src in enumerate(sources):
        if index:
            time.sleep(float(CFG.get("pause_between_sources_seconds", 0.4)))
        try:
            items = fetch(src)
        except Exception as exc:
            log.warning("[%s] unexpected error: %s", src["name"], scrub(exc))
            items = None
        if items is None:
            failed.append(src["name"])
            continue
        succeeded.append(src["name"])
        for item in items:
            item["key"] = item_key(item)
            item["tkey"] = title_key(item["title"])
            observations.append(item)

    by_key = {}
    for item in observations:
        prev = data["seen"].get(item["key"])
        if prev and should_skip_seen(prev, item):
            continue
        current = by_key.get(item["key"])
        if current is None or prefer_item(item, current):
            by_key[item["key"]] = item

    title_dupes = []
    best_by_title = {}
    no_title = []
    for item in by_key.values():
        tkey = item.get("tkey") or ""
        if tkey and tkey in blocking_titles:
            title_dupes.append(item)
            continue
        if not tkey:
            no_title.append(item)
            continue
        current = best_by_title.get(tkey)
        if current is None:
            best_by_title[tkey] = item
        elif prefer_item(item, current):
            title_dupes.append(current)
            best_by_title[tkey] = item
        else:
            title_dupes.append(item)
    candidates = list(best_by_title.values()) + no_title

    qualifying = []
    reason_counts = {}
    near_misses = []
    category_by_key = {}
    for item in candidates:
        try:
            ev = evaluate(item)
        except Exception:
            log.error("evaluate error: %s", scrub(traceback.format_exc()))
            ev = {"post": False, "reason": "error", "category": None}
        if ev.get("post") and too_old(item):
            ev = dict(ev, post=False, reason="too old")
        if item.get("key"):
            category_by_key[item["key"]] = ev.get("category")
        reason = ev.get("reason") or ("post" if ev.get("post") else "skip")
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if ev.get("post"):
            qualifying.append((item, ev))
        elif effective_dry and ev.get("category") and ev.get("reason") == "below thresholds" and len(near_misses) < 20:
            near_misses.append((item, ev))

    # First-run cap applies when a source we actually fetched has never been
    # seeded. A feed that is down forever does not pin every later run to the
    # seed cap; when it recovers, its backlog is seeded (at most 3 posts).
    source_by_name = {src["name"]: src for src in CFG["sources"]}
    seeded = data.get("sources_seeded", {})
    new_sources = [name for name in succeeded if name not in seeded]
    new_food = [name for name in new_sources if source_by_name.get(name, {}).get("feed_group") == "food"]
    new_other = [name for name in new_sources if name not in new_food]
    first_run = bool(new_other)
    food_first_run = bool(new_food)
    posted_today = count_posted_since(data, 86400, exclude_category="food")
    food_posted_today = count_posted_since(data, 86400, category="food")
    to_post, overflow = select_for_run(
        qualifying,
        first_run=first_run,
        posted_today=posted_today,
        food_first_run=food_first_run,
        food_posted_today=food_posted_today,
    )

    log.info(
        "sources ok=%d failed=%d | fresh=%d qualifying=%d | first_run=%s posted_today=%d | this run selects %d",
        len(succeeded), len(failed), len(candidates), len(qualifying),
        first_run, posted_today, len(to_post),
    )
    if failed:
        log.warning("source failures (run continues): %s", ", ".join(failed))
    log.info("skip/post reasons: %s", ", ".join(f"{k}={v}" for k, v in sorted(reason_counts.items())) or "none")
    eligible_counts = channel_counts(qualifying)
    selected_counts = channel_counts(to_post)
    log.info("qualifying now, by channel (before per-run cap):\n%s", format_counts(eligible_counts))
    log.info("this run would post, by channel:\n%s", format_counts(selected_counts))
    log.info("qualifying item ages: %s", age_histogram(qualifying))
    show = qualifying if effective_dry else to_post
    for item, ev in show[:40]:
        log.info(
            "QUALIFY %s/%s %s store=%s pct=%s score=%s | %s",
            ev["tier"], ev.get("category"), intended_env(ev), item.get("store"),
            ev.get("pct_off"), item.get("score"), item["title"][:140],
        )
    if len(show) > 40:
        log.info("... and %d more qualifying", len(show) - 40)
    food_hits = [(item, ev) for item, ev in qualifying if ev.get("category") == "food"]
    log.info("food qualifying: %d (daily cap %s, per-run cap %s)", len(food_hits), CFG["limits"].get("max_food_posts_per_day", 8), CFG["limits"].get("max_food_posts_per_run", 2))
    for item, ev in food_hits[:12]:
        log.info(
            "FOOD %s pct=%s free=%s code=%s exp=%s | %s",
            ev.get("food_reason") or ev.get("reason"),
            ev.get("pct_off"),
            bool(ev.get("price_is_free")),
            ev.get("coupon"),
            ev.get("expires"),
            item["title"][:140],
        )
    if effective_dry:
        for item, ev in near_misses:
            log.info(
                "near-miss %s store=%s pct=%s | %s",
                ev.get("category"), item.get("store"), ev.get("pct_off"), item["title"][:140],
            )

    summary = [
        "### Deal watcher",
        "",
        f"- Sources ok: {len(succeeded)}; failed: {len(failed)}",
        f"- Fresh items evaluated: {len(candidates)}",
        f"- Qualifying before cap: {len(qualifying)}",
        f"- Selected this run: {len(to_post)} (first run: {bool(succeeded) and first_run})",
        "",
        "| Channel | Qualifying now | Selected this run |",
        "| --- | ---: | ---: |",
    ]
    for env in CHANNEL_ORDER:
        summary.append(f"| `{env}` | {eligible_counts.get(env, 0)} | {selected_counts.get(env, 0)} |")
    if effective_dry:
        summary.append("")
        summary.append("Dry run: nothing was posted and seen.json was not changed.")
    write_step_summary("\n".join(summary) + "\n")

    if not succeeded:
        log.warning("no sources returned items; leaving seen.json unchanged")
        return 0
    if effective_dry:
        log.info("dry-run complete")
        return 0

    now = time.time()
    post_keys = {item["key"] for item, _ev in to_post}
    overflow_keys = {item["key"] for item, _ev in overflow}
    new_source_set = set(new_sources)
    for item in by_key.values():
        if item["key"] in post_keys:
            status = "posted"
        elif item["key"] in overflow_keys:
            # Only a source's own first fetch is a seed. Other feeds keep the normal cap.
            status = "seeded" if item.get("source") in new_source_set else "capped"
        elif any(item["key"] == dupe["key"] for dupe in title_dupes):
            status = "deduped"
        else:
            # Skipped (not posted, not a seed drop) can be reconsidered if the
            # same deal later appears on a frontpage/popular feed.
            status = "skipped"
        remember(data, item, status, now, category=category_by_key.get(item["key"]))
    for name in succeeded:
        data["sources_seeded"][name] = True
    enabled = [src["name"] for src in CFG["sources"] if src.get("enabled") is not False]
    data["seeded"] = all(data["sources_seeded"].get(name) for name in enabled)
    save_seen(data)
    save_json_atomic(OUTBOX_PATH, build_outbox(to_post))
    log.info("recorded %d seen ids; outbox has %d deal(s)", len(data["seen"]), len(to_post))
    return 0


def deliver():
    if not os.path.exists(OUTBOX_PATH):
        log.info("no outbox; nothing to post")
        return 0
    try:
        with open(OUTBOX_PATH) as handle:
            box = json.load(handle)
    except json.JSONDecodeError as exc:
        log.error("outbox.json is corrupt: %s", exc)
        return 1
    deals = box.get("deals") or []
    if not deals:
        log.info("outbox empty")
        return 0
    if not fallback_configured():
        log.warning("%s is not set; not posting. Exiting 0.", CFG["routing"]["fallback_env"])
        return 0
    posted = 0
    for deal in deals:
        env_name, url = resolve_webhook(deal["env"])
        if not url:
            log.warning(
                "skipping %s; %s and %s are unset",
                (deal.get("title") or "")[:80], deal.get("env"), CFG["routing"]["fallback_env"],
            )
            continue
        status = discord_post(url, deal["payload"])
        log.info(
            "POST %s [%s/%s] %s via %s",
            status, deal.get("tier"), deal.get("category"), (deal.get("title") or "")[:90], env_name,
        )
        if status and 200 <= status < 300:
            posted += 1
    log.info("delivered %d/%d", posted, len(deals))
    try:
        os.remove(OUTBOX_PATH)
    except OSError:
        pass
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Poll deal feeds once and post new deals to Discord.")
    parser.add_argument("--once", action="store_true", help="Poll every source once (this is the default).")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate only. Do not post or update seen.json.")
    parser.add_argument("--deliver", action="store_true", help="Post the deals written to the outbox by --once.")
    args = parser.parse_args(argv)
    if args.deliver and args.dry_run:
        log.error("--deliver and --dry-run cannot be combined")
        return 2
    try:
        if args.deliver:
            return deliver()
        return poll(dry_run=args.dry_run)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 1


if __name__ == "__main__":
    sys.exit(main())
