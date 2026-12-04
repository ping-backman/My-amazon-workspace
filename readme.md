# Amazon Deals Workspace

An automated workbench that finds high-momentum Amazon deals, keeps them fresh,
and presents them for publishing. Two bots collect deals; a workspace page lets
you pick what to post. Current focus: **Facebook traffic + the public homepage**,
not manual vetting.

**Stage:** pre-Amazon-Associates. Goal now = traffic, retention, trust.
Affiliate tagging comes later.

---

## How it works

```
  Deal blogs (RSS)                 DealSeek feed (site sort)
        |                                |
  amazon_deals_pipeline.py         dealseek_sync.py
  (every 6 hours, passive)         (every 30 minutes, primary)
        |                                |
        v                                v
   data/deals.json              data/dealseek_deals.json
        |                        + data/price_history.json
        +------------+-------------------+
                     |
               index.html (workspace)
        tabs: RSS Staging | Published | DealSeek API
                     |
              you pick & publish -> Facebook / site
                     |
          data/published_deals.json -> green "Published" badge
```

The DealSeek bot is the primary source. It applies a **momentum floor** so only
deals people are actually buying get through. The RSS bot is a passive backup.

---

## Folder layout

```
.
├── index.html                     # workspace page (3 tabs)
├── requirements.txt
├── .gitignore                     # keeps .tmp / .bak out of git
├── data/
│   ├── deals.json                 # RSS output (staging, passive)
│   ├── dealseek_deals.json        # DealSeek catalog (primary, cumulative)
│   ├── published_deals.json       # deals you posted (you edit)
│   ├── price_history.json         # bot-made price snapshots (auto)
│   └── deals_cache.db             # RSS link->ASIN memory (auto)
├── scripts/
│   ├── amazon_deals_pipeline.py
│   └── dealseek_sync.py
└── .github/workflows/
    ├── rss-deals-bot.yml
    └── dealseek-sync.yml
```

Use lowercase `data/` (GitHub servers are case-sensitive).

---

## DealSeek bot (primary)

Fetches the site's own ordering (`sortBy=lgbm_b`), up to 20 pages, with host
failover and polite pacing. Then filters:

**Momentum floor (hard gate):**
- `bought_past_month >= 2000` for any deal type, OR
- `>= 1000` if the deal is visible on the product page
  (price drop / coupon / extra-discount / Subscribe & Save), regardless of %.
- Amazon's Choice and review counts are ranking boosts, NOT bypasses.

**Trust gates:** >=25 reviews and >=4.0 stars (with a 0-star glitch guard for
items that have many ratings but a missing star value).

**Codes (secondary tier):** also need `last_verified_promo` within 24h and >=20% off.

**Dropped:** sponsored (cross-checked against the Top-50 carousel), affiliate_promo,
lightning deals, supplements/health-claim items, zero-review items, and grey-market
high-ticket items (>= $100, not FBA, not sold by Amazon).

**Lifecycle:** each deal is `live`, `price_changed`, or `expired`. Expired deals keep
a badge + disabled button for 7 days, then are removed. The catalog is cumulative
(upsert by ASIN+merchant), never wiped. If the API is down, the catalog is kept as-is.

Typical output: ~100 live deals, mostly household essentials, home/kitchen, beauty,
and brand price drops, with codes as a minority.

## RSS bot (passive backup)

Reads 8 deal blogs, keeps deals under $40 with 20%+ off in target categories,
resolves ASINs (cached), dedupes, scores, writes `data/deals.json`.
Runs every 6h. **No manual verification needed right now** — treat it as a supplement.

---

## Data files

- `dealseek_deals.json` — `{updated_at, count, deals[]}`. Each deal has: asin, title,
  brand, category/category_slug, deal_type, original/final price, savings_pct,
  promo_code/coupon_value/sns_discount, rating/ratings_count, bought, is_choice,
  low3m, image/image_ids/image_urls, amazon_url, dealseek_url, blurb, score, tier,
  status, cta_enabled, first_seen, last_confirmed, expired_since.
- `deals.json` — RSS staging list.
- `published_deals.json` — array you edit after posting (asin, title, source_url,
  clean_amazon_url). Drives the green "Published" badge.
- `price_history.json`, `deals_cache.db` — auto; don't edit.

---

## Workspace page (index.html)

Three tabs (RSS Staging / Published / DealSeek API). Shows a green **Published**
badge when a deal matches something you already posted (by ASIN, title, or URL).
DealSeek cards show Live / Price changed / Expired badges; the button is disabled
unless `live`. Copy button for codes. Image fallback across `image_urls`.
Loads each JSON safely (empty/missing file won't break the page).

Serve over http (not file://): GitHub Pages, or `python -m http.server 8000`.

---

## Automation

| Workflow | Schedule | Commits |
|---|---|---|
| dealseek-sync.yml | every 30 min | everything in data/ |
| rss-deals-bot.yml | every 6 hours | data/deals.json + deals_cache.db |

Both: concurrency lock, `git pull --rebase` before push, `[skip ci]` commits.
Run manually: Actions -> pick workflow -> Run workflow. GitHub cron can lag a few minutes.

---

## First-time setup

1. Rename folder `Data` -> `data`.
2. Ensure `requirements.txt` and `.gitignore` (`*.tmp`, `*.bak`) exist at root.
3. Settings -> Actions -> General -> Workflow permissions -> **Read and write**.
4. Optional: secret `BOT_CONTACT` (email for UA); variable `AMAZON_TAG` (leave empty
   until you join Associates).
5. Actions -> dealseek-api Sync -> Run workflow. Check the
   `raw=… accepted=… live=…` log line and that data/dealseek_deals.json committed.
6. Optional: Settings -> Pages -> deploy from main /(root) to view the workspace online.

## Run locally

```bash
pip install -r requirements.txt ftfy
python scripts/dealseek_sync.py
python scripts/amazon_deals_pipeline.py   # optional, passive
python -m http.server 8000
```

---

## Daily routine (traffic-first)

1. Open the workspace, DealSeek tab (live deals, best score first).
2. Skip anything with the green Published badge.
3. Pick 3-8 strong deals for Facebook: image + brand + price + % off +
   "Nk+ bought last month". Link to YOUR site/page (with UTM), not straight to Amazon.
4. After posting, add the deal to data/published_deals.json.
5. Let the bots handle freshness/expiry. Spend saved time on FB distribution
   and the public homepage, not on manual RSS vetting.

---

## Tuning (scripts/dealseek_sync.py)

| Setting | Default | Meaning |
|---|---|---|
| VEL_ANY / VEL_VISIBLE | 2000 / 1000 | momentum floor |
| MIN_REVIEWS / CODE_MIN_PCT / CODE_AGE_H | 25 / 20 / 24 | trust + code gates |
| MAX_PAGES / LIMIT | 20 / 50 | fetch depth |
| PRICE_TTL_H / KEEP_DAYS / CAP | 72 / 7 / 1000 | lifecycle |
| HERO / CORE / BLOCK_KW / BULKY_KW / DOWN_KW | lists | brand/category/keyword policy |

RSS: MAX_PRICE_USD=40, MIN_DISCOUNT_PCT=20, MAX_DEALS_OUTPUT=120, RSS_FEEDS.

---

## Known limits

- **DealSeek velocity lags Amazon** (e.g. 1k shown vs 6k actual). The floor is
  conservative by design; don't hand-correct it.
- DealSeek's feed is unofficial/internal; it can change or block. Host failover +
  outage guard mitigate; keep the source swappable.
- Images are hotlinked from Amazon's CDN; plan to swap sources later.
- Pre-Associate: no tag yet. Once accepted, pull displayed prices/images from the
  Creators API, add "as of" + disclaimer, set AMAZON_TAG, and remember the
  3-sales-in-180-days rule and the price-alert restriction.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Page blank / error | Serve over http; folder must be `data/`; check JSON exists |
| Workflow can't push | Workflow permissions = Read and write |
| Wrong script path | Use `scripts/amazon_deals_pipeline.py` |
| Push rejected | Workflows already rebase; re-run |
| .bak/.tmp in repo | Add .gitignore; delete existing ones once |
| Catalog wiped | Outage guard prevents this; re-run |
| Good deal missing | Velocity lag or it left the feed; it returns if it re-qualifies |
| Both hosts fail | Likely IP block; move to a VPS cron |

## Roadmap
- Public homepage reading the same JSON (categories, expiry badges, "as of" stamp).
- Facebook posting cadence + UTM tracking.
- Optional: hard-block health-claim devices; collapse near-duplicate variants.
- Email/push digest of the day's best live deals.
- Creators API migration + affiliate tagging after acceptance.
