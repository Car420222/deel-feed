#!/usr/bin/env python3
"""Unit tests for filter, routing, dedupe, and workflow safety. No network."""
import json
import os
import time
import unittest
from datetime import datetime, timezone

import requests

import watcher

ROOT = os.path.dirname(os.path.abspath(__file__))


def make_item(**overrides):
    item = {
        "source": "Slickdeals Newest",
        "curated": False,
        "hot_without_pct": False,
        "default_category": None,
        "guid": "x",
        "title": "Something",
        "link": "https://example.com/deal",
        "merchant_link": None,
        "text": "",
        "image": None,
        "store": None,
        "score": None,
        "price_hint": None,
        "feed_categories": [],
        "published": datetime.now(timezone.utc),
    }
    item.update(overrides)
    return item


class EvaluateTests(unittest.TestCase):
    def test_price_error_requires_80_percent(self):
        item = make_item(title="Anker USB-C charger $10 was $80")
        ev = watcher.evaluate(item)
        self.assertTrue(ev["post"])
        self.assertEqual(ev["tier"], "price_error")
        self.assertEqual(ev["category"], "tech")
        self.assertGreaterEqual(ev["pct_off"], 80)
        shallow = make_item(title="Anker USB-C charger $20 was $50")
        self.assertFalse(watcher.evaluate(shallow)["post"])

    def test_hot_deal_and_boosted_paths_do_not_post_under_80(self):
        hot = make_item(title="Anker USB-C charger $35 was $50")
        boosted = make_item(title="Kindle Paperwhite $20 was $100", store="Amazon")
        self.assertFalse(watcher.evaluate(hot)["post"])
        # $20 from $100 is 80%, so this one does post. A 22% Amazon deal does not.
        self.assertTrue(watcher.evaluate(boosted)["post"])
        mild = make_item(title="Kindle Paperwhite $78 was $100", store="Amazon")
        self.assertFalse(watcher.evaluate(mild)["post"])

    def test_frontpage_without_parsed_discount_does_not_post(self):
        item = make_item(
            title="Lenovo laptop sleeve",
            source="Slickdeals Frontpage",
            hot_without_pct=True,
        )
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["category"], "tech")

    def test_newest_without_discount_does_not_post(self):
        item = make_item(title="Lenovo laptop sleeve", source="Slickdeals Newest")
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["reason"], "below thresholds")

    def test_coupon_without_80_percent_does_not_post(self):
        item = make_item(title="Nike socks promo code SAVE20 at checkout", store="Nike")
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["coupon"], "SAVE20")
        self.assertEqual(ev["category"], "fashion")

    def test_outside_categories_are_dropped(self):
        item = make_item(title="Paper towels $5 was $12", store="Costco")
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["reason"], "not tech/fashion/sneakers/food")

    def test_roundup_percent_is_not_a_price_error(self):
        item = make_item(title="Sneakers up to 70% off sitewide this weekend")
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertNotEqual(ev.get("tier"), "price_error")

    def test_glitch_keyword_is_price_error(self):
        item = make_item(title="AirPods Pro glitch at checkout")
        ev = watcher.evaluate(item)
        self.assertTrue(ev["post"])
        self.assertEqual(ev["tier"], "price_error")
        known_under = make_item(title="AirPods Pro glitch 65% off")
        self.assertFalse(watcher.evaluate(known_under)["post"])

    def test_roundup_body_prices_are_not_a_price_error(self):
        item = make_item(
            title="Electronics Liquidation Sale at Woot: Up to 64% off + free shipping",
            text="One camera is $83. Another listing was $6448 now $1999.",
            default_category="tech",
        )
        ev = watcher.evaluate(item)
        self.assertNotEqual(ev.get("tier"), "price_error")
        self.assertFalse(ev["post"])

    def test_single_product_deep_discount_is_price_error(self):
        item = make_item(
            title="Creative Pebble SE RGB speaker for $20",
            text="These are $15 at Woot, down from $100.",
        )
        ev = watcher.evaluate(item)
        self.assertTrue(ev["post"])
        self.assertEqual(ev["tier"], "price_error")
        self.assertGreaterEqual(ev["pct_off"], 80)

    def test_pack_count_is_not_a_pc(self):
        item = make_item(
            title="80-Pc Band-Aid Travel Ready Portable First Aid Kit $7.70",
            hot_without_pct=True,
        )
        self.assertIsNone(watcher.classify_category(item))
        self.assertFalse(watcher.evaluate(item)["post"])

    def test_backpack_with_laptop_sleeve_is_fashion(self):
        item = make_item(title="JanSport Main Campus Backpack w/ 15-Inch Laptop Sleeve $18")
        self.assertEqual(watcher.classify_category(item), "fashion")

    def test_desktop_pc_is_still_tech(self):
        item = make_item(title="Dell gaming PC with RTX 4070 $899 was $1299")
        self.assertEqual(watcher.classify_category(item), "tech")

    def test_console_game_is_excluded_console_is_not(self):
        game = make_item(
            title="$29.99: Digimon Story: Time Stranger PS5 at Amazon",
            hot_without_pct=True,
            source="Slickdeals Popular",
        )
        console = make_item(title="Nintendo Switch OLED Console $200 was $350")
        self.assertEqual(watcher.evaluate(game)["reason"], "video game")
        ev = watcher.evaluate(console)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["category"], "tech")

    def test_quoted_code_on_one_product_is_a_coupon(self):
        item = make_item(
            title="adidas Men's Messi House of Tiro Tee for $20",
            text='Use promo code "DN15" to drop the tee to $19.55.',
            store="Adidas",
        )
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["coupon"], "DN15")
        self.assertEqual(ev["category"], "fashion")

    def test_sitewide_roundup_code_does_not_post(self):
        item = make_item(
            title="Nike Finish Strong Sale: Up to 60% off + extra 25% off",
            text='Use promo code "FINISH" to get an extra 25% off shoes and apparel.',
            default_category="sneakers",
        )
        ev = watcher.evaluate(item)
        self.assertFalse(ev["post"])
        self.assertEqual(ev["coupon"], "FINISH")

    def test_game_bundle_is_excluded(self):
        item = make_item(
            title="Turok Trilogy Bundle (Switch / PS5) $20",
            hot_without_pct=True,
            source="Slickdeals Frontpage",
        )
        self.assertEqual(watcher.evaluate(item)["reason"], "video game")

    def test_free_food_posts_and_ten_percent_does_not(self):
        free = make_item(title="Dunkin' Medium Signature Latte: Free w/ purchase 2-6pm tonight")
        weak = make_item(title="Cheerios cereal 10% off at Target", store="Target")
        gift = make_item(title="$50 Starbucks Gift Card Just $42.50")
        bogo = make_item(title="BOGO sandwiches at Arby's today only")
        deep = make_item(title="Cheerios cereal $2 was $20")
        free_ev = watcher.evaluate(free)
        weak_ev = watcher.evaluate(weak)
        self.assertTrue(free_ev["post"])
        self.assertEqual(free_ev["category"], "food")
        self.assertEqual(free_ev["food_reason"], "free")
        self.assertTrue(free_ev["price_is_free"])
        self.assertIn("2-6pm", free_ev["expires"].lower())
        self.assertFalse(weak_ev["post"])
        self.assertEqual(weak_ev["reason"], "below food bar")
        self.assertFalse(watcher.evaluate(gift)["post"])
        pickup = make_item(title="Walgreens: Various King Size Candy Bars 2 for $1.60 + Free Pickup")
        self.assertFalse(watcher.evaluate(pickup)["post"])
        beanie = make_item(title="Burger King Giving Away 100,000 FREE Snoopy Holiday Beanies Today at 3pm ET")
        self.assertFalse(watcher.evaluate(beanie)["post"])
        self.assertFalse(watcher.evaluate(bogo)["post"])
        deep_ev = watcher.evaluate(deep)
        self.assertTrue(deep_ev["post"])
        self.assertEqual(deep_ev["food_reason"], "discount")
        self.assertGreaterEqual(deep_ev["pct_off"], 80)
        self.assertEqual(watcher.intended_env(free_ev), "DISCORD_WEBHOOK_FOOD")
        self.assertEqual(
            watcher.intended_env({"tier": "price_error", "category": "food"}),
            "DISCORD_WEBHOOK_FOOD",
        )

    def test_food_card_shows_free_code_and_expiry(self):
        item = make_item(title="DoorDash promo code EATS10 for a free sandwich, expires Dec 20")
        ev = watcher.evaluate(item)
        self.assertTrue(ev["post"])
        self.assertEqual(ev["coupon"], "EATS10")
        payload = watcher.build_payload(item, ev)
        desc = payload["embeds"][0]["description"]
        self.assertTrue(payload["embeds"][0]["title"].startswith("🍔 "))
        self.assertIn("**FREE**", desc)
        self.assertIn("`EATS10`", desc)
        self.assertIn("Dec 20", desc)
        self.assertNotIn("discord.com/api/webhooks", json.dumps(payload))

    def test_glitch_cookie_is_not_a_keyword_hit(self):
        item = make_item(title="Glitch cookie snack 12 pack $3 was $6")
        ev = watcher.evaluate(item)
        self.assertIsNone(ev["error_keyword"])


class RoutingTests(unittest.TestCase):
    def tearDown(self):
        for name in watcher.CHANNEL_ORDER:
            os.environ.pop(name, None)
        watcher.SECRETS.clear()
        watcher._fallback_logged.clear()

    def test_price_error_beats_category_channel(self):
        env = watcher.intended_env({"tier": "price_error", "category": "tech"})
        self.assertEqual(env, "DISCORD_DEALS_WEBHOOK")

    def test_coupon_and_category_routing(self):
        self.assertEqual(
            watcher.intended_env({"tier": "coupon", "category": "fashion"}),
            "DISCORD_WEBHOOK_COUPONS",
        )
        self.assertEqual(
            watcher.intended_env({"tier": "hot_deal", "category": "sneakers"}),
            "DISCORD_WEBHOOK_SNEAKERS",
        )
        self.assertEqual(
            watcher.intended_env({"tier": "hot_deal", "category": "tech"}),
            "DISCORD_WEBHOOK_TECH",
        )
        self.assertEqual(
            watcher.intended_env({"tier": "hot_deal", "category": "fashion"}),
            "DISCORD_WEBHOOK_FASHION",
        )

    def test_missing_channel_falls_back_and_scrubs(self):
        os.environ["DISCORD_DEALS_WEBHOOK"] = "https://discord.com/api/webhooks/123/secretTOKEN"
        resolved, url = watcher.resolve_webhook("DISCORD_WEBHOOK_TECH")
        self.assertEqual(resolved, "DISCORD_DEALS_WEBHOOK")
        self.assertIn("secretTOKEN", url)
        self.assertNotIn("secretTOKEN", watcher.scrub("posted to " + url))
        self.assertNotIn("secretTOKEN", watcher.scrub(url))

    def test_missing_fallback_returns_nothing(self):
        resolved, url = watcher.resolve_webhook("DISCORD_WEBHOOK_FASHION")
        self.assertIsNone(resolved)
        self.assertIsNone(url)

    def test_food_secret_falls_back_to_coupons_then_deals(self):
        os.environ["DISCORD_WEBHOOK_COUPONS"] = "https://discord.com/api/webhooks/123/couponsTOKEN"
        resolved, url = watcher.resolve_webhook("DISCORD_WEBHOOK_FOOD")
        self.assertEqual(resolved, "DISCORD_WEBHOOK_COUPONS")
        self.assertNotIn("couponsTOKEN", watcher.scrub(url))
        os.environ.pop("DISCORD_WEBHOOK_COUPONS", None)
        watcher.SECRETS.clear()
        os.environ["DISCORD_DEALS_WEBHOOK"] = "https://discord.com/api/webhooks/123/dealsTOKEN"
        resolved, url = watcher.resolve_webhook("DISCORD_WEBHOOK_FOOD")
        self.assertEqual(resolved, "DISCORD_DEALS_WEBHOOK")
        self.assertNotIn("dealsTOKEN", watcher.scrub(url))


class CardTests(unittest.TestCase):
    def test_embed_style(self):
        item = make_item(
            title="Anker charger",
            store="Amazon",
            source="Slickdeals Frontpage",
            score=12,
            image="https://example.com/img.jpg",
        )
        ev = {
            "tier": "price_error",
            "category": "tech",
            "boosted": True,
            "price_new": 19.99,
            "price_old": 79.99,
            "pct_off": 75,
            "coupon": None,
            "error_keyword": "price error",
        }
        payload = watcher.build_payload(item, ev)
        self.assertEqual(payload["username"], "Price Error Bot")
        embed = payload["embeds"][0]
        self.assertEqual(embed["color"], watcher.CFG["colors"]["price_error"])
        self.assertTrue(embed["title"].startswith("💻 "))
        self.assertIn("**🚨 PRICE ERROR**", embed["description"])
        self.assertIn("**Amazon**", embed["description"])
        self.assertIn("~~$79.99~~", embed["description"])
        self.assertIn("**$19.99**", embed["description"])
        self.assertIn("# 75% OFF", embed["description"])
        self.assertEqual(embed["author"]["name"], "Amazon")
        self.assertEqual(embed["thumbnail"]["url"], "https://example.com/img.jpg")
        self.assertNotIn("discord.com/api/webhooks", json.dumps(payload))


class DedupeTests(unittest.TestCase):
    def test_select_caps(self):
        qualifying = []
        for i in range(10):
            qualifying.append((
                {"score": i, "title": str(i)},
                {"tier": "hot_deal", "pct_off": 30 + i, "boosted": False},
            ))
        # one price error should outrank hot deals
        qualifying.append((
            {"score": 0, "title": "err"},
            {"tier": "price_error", "pct_off": 70, "boosted": False},
        ))
        first, rest = watcher.select_for_run(qualifying, first_run=True, posted_today=0)
        self.assertEqual(len(first), 3)
        self.assertEqual(len(rest), 8)
        self.assertEqual(first[0][1]["tier"], "price_error")
        normal, overflow = watcher.select_for_run(qualifying, first_run=False, posted_today=0)
        self.assertEqual(len(normal), 6)
        self.assertEqual(len(overflow), 5)
        none, dropped = watcher.select_for_run(qualifying, first_run=False, posted_today=24)
        self.assertEqual(none, [])
        self.assertEqual(len(dropped), 11)

    def test_food_cap_does_not_consume_other_slots(self):
        other = [
            ({"score": i, "title": "tech %s" % i}, {"tier": "hot_deal", "category": "tech", "pct_off": 40, "boosted": False})
            for i in range(8)
        ]
        food = [
            ({"score": i, "title": "food %s" % i}, {"tier": "hot_deal", "category": "food", "pct_off": 50, "boosted": False})
            for i in range(6)
        ]
        kept, _dropped = watcher.select_for_run(
            other + food, first_run=False, posted_today=0, food_first_run=False, food_posted_today=0,
        )
        cats = [ev["category"] for _item, ev in kept]
        self.assertEqual(cats.count("tech"), 6)
        self.assertEqual(cats.count("food"), 2)
        kept, _dropped = watcher.select_for_run(
            other + food, first_run=False, posted_today=0, food_first_run=False, food_posted_today=8,
        )
        cats = [ev["category"] for _item, ev in kept]
        self.assertEqual(cats.count("tech"), 6)
        self.assertEqual(cats.count("food"), 0)

    def test_frontpage_beats_newest_for_same_deal(self):
        newest = make_item(source="Slickdeals Newest", hot_without_pct=False, score=1)
        front = make_item(source="Slickdeals Frontpage", hot_without_pct=True, score=1)
        self.assertTrue(watcher.prefer_item(front, newest))
        self.assertFalse(watcher.prefer_item(newest, front))

    def test_skipped_newest_can_be_revisited_on_frontpage(self):
        newest = {"hot_without_pct": False}
        front = {"hot_without_pct": True}
        self.assertFalse(watcher.should_skip_seen({"status": "skipped", "hot": False}, front))
        self.assertTrue(watcher.should_skip_seen({"status": "skipped", "hot": False}, newest))
        self.assertTrue(watcher.should_skip_seen({"status": "posted", "hot": False}, front))
        self.assertTrue(watcher.should_skip_seen({"status": "seeded", "hot": True}, front))

    def test_prune_drops_old_and_caps_size(self):
        now = time.time()
        data = {"seen": {
            "old": {"ts": now - 40 * 86400, "status": "posted"},
            "new": {"ts": now, "status": "posted"},
        }}
        watcher.prune_seen(data)
        self.assertNotIn("old", data["seen"])
        self.assertIn("new", data["seen"])

        limits = watcher.CFG["limits"]
        previous = limits["seen_max_entries"]
        limits["seen_max_entries"] = 2
        try:
            now = time.time()
            data = {"seen": {str(i): {"ts": now - (5 - i), "status": "skipped"} for i in range(5)}}
            watcher.prune_seen(data)
            self.assertEqual(set(data["seen"]), {"3", "4"})
        finally:
            limits["seen_max_entries"] = previous


class FetchTests(unittest.TestCase):
    def tearDown(self):
        # restore the real session method if a test replaced it
        if hasattr(self, "_orig_get"):
            watcher.SESSION.get = self._orig_get

    def test_timeout_and_403_do_not_raise(self):
        self._orig_get = watcher.SESSION.get

        def boom(*_args, **_kwargs):
            raise requests.Timeout("timed out")

        watcher.SESSION.get = boom
        src = {"name": "Example", "type": "generic", "url": "https://example.com/rss"}
        self.assertIsNone(watcher.fetch(src))

        class Denied:
            status_code = 403
            content = b""

        watcher.SESSION.get = lambda *_args, **_kwargs: Denied()
        self.assertIsNone(watcher.fetch(src))


class RepoSafetyTests(unittest.TestCase):
    def test_config_and_workflow_have_no_webhook_urls(self):
        for rel in ("config.json", ".github/workflows/deal-watcher.yml", "watcher.py", "README.md"):
            with open(os.path.join(ROOT, rel)) as handle:
                text = handle.read()
            self.assertNotIn("discord.com/api/webhooks/", text, rel)
            self.assertNotIn("discordapp.com/api/webhooks/", text, rel)

    def test_workflow_contract(self):
        with open(os.path.join(ROOT, ".github/workflows/deal-watcher.yml")) as handle:
            text = handle.read()
        self.assertIn("*/5 * * * *", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("contents: write", text)
        self.assertIn("concurrency:", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("[skip ci]", text)
        for name in watcher.CHANNEL_ORDER:
            self.assertIn("secrets." + name, text)
        with open(os.path.join(ROOT, "config.json")) as handle:
            self.assertIn('"fetch_timeout_seconds": 15', handle.read())

    def test_boosted_store_list(self):
        self.assertEqual(
            set(watcher.CFG["boosted_stores"]),
            {
                "Amazon", "Walmart", "Target", "Best Buy", "Nike", "Newegg",
                "B&H", "Costco", "Adidas", "Foot Locker", "Nordstrom Rack",
            },
        )


if __name__ == "__main__":
    unittest.main()
