# deel-feed

Scheduled GitHub Actions workflow that polls deal RSS feeds and posts price errors, hot deals, and coupon codes to Discord.

## How it works

`.github/workflows/deal-watcher.yml` runs on a cron (`*/5 * * * *`, UTC) and when you start it by hand. Each run does **one** pass and exits. Nothing stays running between runs.

1. Fetch every source in `config.json`. Each request times out after 15 seconds. A timeout, HTTP 403, or bad feed is logged and skipped. The rest of the run still succeeds.
2. Keep tech / electronics, fashion, and sneakers. Score each deal as **PRICE ERROR**, **HOT DEAL**, or **COUPON**.
3. Record seen IDs in `seen.json` (about 30 days, capped so the file stays small).
4. Commit that file back to the repo as `github-actions[bot]` with the message `Update seen deal IDs [skip ci]`, using the workflow's `contents: write` permission.
5. Post the deals selected for this run, then exit.

Seen IDs are committed **before** Discord posts. If the push fails, nothing is posted, and the next run can try again. A deal that was recorded is not posted a second time.

`concurrency` uses the group `deal-watcher` with `cancel-in-progress: false`, so two runs never overlap.

The first time a feed is fetched successfully, every item from that feed is recorded and **at most 3** deals are posted. That seeds the backlog instead of dumping it into the channel. Later runs post at most **6** new deals, and at most **24** in a rolling day.

If `DISCORD_DEALS_WEBHOOK` is not set, the run logs a dry run and exits 0. It does not post, and it does not change `seen.json`.

## Secrets

Add these under **Settings → Secrets and variables → Actions → New repository secret**. The value is the Discord webhook URL. Never commit a webhook URL, and never paste one into `config.json`, `seen.json`, or the workflow file.

| Secret | Used for |
| --- | --- |
| `DISCORD_DEALS_WEBHOOK` | Price errors, and the fallback when another channel secret is missing |
| `DISCORD_WEBHOOK_TECH` | Tech / electronics hot deals |
| `DISCORD_WEBHOOK_SNEAKERS` | Sneaker hot deals |
| `DISCORD_WEBHOOK_FASHION` | Fashion hot deals |
| `DISCORD_WEBHOOK_FOOD` | Free and discounted food. If this secret is empty, food posts go to `DISCORD_WEBHOOK_COUPONS`, then to `DISCORD_DEALS_WEBHOOK` |
| `DISCORD_WEBHOOK_COUPONS` | Coupon-code deals |

In Discord: open the channel → **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook** → copy the URL into the matching secret.

Routing:

- **Food** (freebies, BOGO, $1 meals, delivery-app codes, grocery or snack deals at 40% off or more) → `DISCORD_WEBHOOK_FOOD`
- **PRICE ERROR** → `DISCORD_DEALS_WEBHOOK`
- **COUPON** → `DISCORD_WEBHOOK_COUPONS`
- **HOT DEAL** → tech, sneakers, or fashion
- If that channel's secret is empty, the deal goes to `DISCORD_DEALS_WEBHOOK`
- If `DISCORD_DEALS_WEBHOOK` is empty as well, the run is a dry run and exits 0

A price error or a percentage-off hot deal keeps that tier when a code is also present. The code is still printed on the card. The coupons channel is for deals that qualify because a code was found and they did not already qualify as a price error or a hot deal.

## The card

Discord username **Price Error Bot**.

- Tier label: **🚨 PRICE ERROR**, **🔥 HOT DEAL**, or **🎟️ COUPON**
- Category emoji + title (💻 tech, 👟 sneakers, 👕 fashion, 🍔 food)
- Store. Boosted stores are also the embed author and a bold line under the tier
- ~~old~~ → **new**, and a large `% OFF`, when prices parse. Food cards say **FREE** when the item is free, and show an expiration when the post includes one.
- Thumbnail, deal link, and (when we have one) a store link
- Color by tier

HTTP 429 from Discord waits for `retry_after` and tries again.

## Filters

Edit `config.json`. The next run picks the change up; there is no process to restart.

- **PRICE ERROR:** at least 60% off, a price of $0.01 or less, or an error keyword (`price error`, `glitch`, penny pricing, and the rest of `tiers.price_error_keywords`)
- **HOT DEAL:** at least 30% off, **or** at least 20% off at a boosted store, **or** an in-category item on the Slickdeals frontpage or popular feed even when a percent cannot be parsed (`hot_without_pct` on those sources)
- **COUPON:** a promo code is present
- Categories are tech / electronics, fashion, sneakers, and food. Food is its own channel: a free latte or a DoorDash code is not dropped for failing the tech filter, and it does not use the tech/sneaker post budget.
- Food qualifies when it is free (not just free shipping), BOGO, a chain dollar menu or meal/feast price, a delivery-app code, under $1, or at least 40% off. A generic 10% off grocery post does not qualify. Gift cards, cigars, and wine packs are skipped.
- Food caps: `limits.max_food_posts_per_run` (2), `limits.food_first_run_seed_posts` (2), `limits.max_food_posts_per_day` (8). Those slots are separate from the 6-per-run and 24-per-day caps, so food cannot take a tech or sneaker slot.
- Food feeds: DealNews Food & Drink, Hip2Save restaurants, Hip2Save groceries, and a Slickdeals restaurant search. The Krazy Coupon Lady site did not return an RSS feed, so it is not polled.
- Boosted stores (lower bar, store shown prominently): Amazon, Walmart, Target, Best Buy, Nike, Newegg, B&H, Costco, Adidas, Foot Locker, Nordstrom Rack
- Caps: `limits.max_posts_per_run` (6), `limits.first_run_seed_posts` (3), `limits.max_posts_per_day` (24)
- Items older than `limits.max_item_age_hours` (36) are recorded and not posted
- Roundups (`up to`, sitewide, holiday sales, "deals at", gift guides) are not treated as one product's discount, even if the article body mentions two unrelated prices. A code in that post can still land in the coupons channel.
- Pack counts such as "80-Pc" are not computers. Console game listings are skipped; consoles and controllers still qualify.

`seen.json` remembers rejects as well as posts, so a threshold change applies to deals that arrive afterward. Removing `seen.json` starts another seed (at most 3 posts). Prefer that only if you mean to reset dedupe.

To drop a feed, set `"enabled": false` on that source. To let another feed post in-category items without a parsed discount, set `"hot_without_pct": true`.

## Schedule and manual runs

GitHub's scheduler often starts a `*/5` cron several minutes late, and it can skip a slot while the previous run is still in progress. That delay is normal.

Scheduled runs happen only after this workflow file is on the default branch (`main`) and Actions is enabled (**Settings → Actions → General**).

Run it yourself: **Actions → Deal watcher → Run workflow**.

- Leave **Evaluate only** off to post
- Turn **Evaluate only** on for a dry run (no posts, `seen.json` unchanged)

The same dry run locally, with no secrets:

```bash
python3 -m pip install -r requirements.txt
python3 watcher.py --dry-run
```

The log lists how many current items qualify for each channel, and how many this run would actually send after the per-run cap.

## Pushing seen IDs

The workflow pushes `seen.json` with the default `GITHUB_TOKEN`. If `main` is protected, allow `github-actions[bot]` to push (or the seen-ID commit never lands, and a later run can post the same deal again). The commit message includes `[skip ci]` so that push does not start the test workflow.

Webhook URLs are read from the environment only. They are not written to the log, `seen.json`, or the outbox.
