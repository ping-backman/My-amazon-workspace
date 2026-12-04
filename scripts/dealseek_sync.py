#!/usr/bin/env python3
"""DealSeek -> filtered, scored, cumulative catalog with auto-expiry.

Policy (agreed):
  * Hard velocity floor: >=2000 bought/month for ANY deal type,
    or >=1000 if the deal is visible on the product page
    (price drop / coupon / extra discount / Subscribe & Save), regardless of %.
  * Amazon's Choice and review counts are ranking boosts, NOT gate bypasses.
  * Codes additionally need a fresh last_verified_promo (<=24h) and >=20% off.
  * Drop: sponsored, affiliate_promo, lightning, supplements/health claims,
    zero-review items, grey-market high-ticket items.
  * Fetch uses the site's own sort (lgbm_b) and paginates deep (dedup makes it safe).
"""
import json, os, time, math, logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests

try:
    from ftfy import fix_text as _ftfy
except Exception:
    _ftfy = None

# ---------------- config ----------------
HOSTS = ["https://newestdealflow.dealseek.com", "https://api.dealseek.com"]  # base origins only
FEED = {
    "store": "amazon", "condition": "new", "marketOrder": "1",
    "percentOff": "0", "minRating": "0", "minRatingsCount": "0",   # gates run client-side
    "hasCoupon": "true", "hasPromoCode": "true", "hasPriceDrop": "true",
    "hasLightningDeal": "true", "hasSubscribeAndSave": "true",
    "hasBrandDeal": "false", "hasCommissionDeal": "false",
    "hasCreatorConnectionDeal": "false", "hasWalmartCash": "false",
    "excludeSeen": "false", "feedSource": "explore",
    "useStackingDiscount": "true", "showCommissionAndCC": "true",
    "sortBy": "lgbm_b",          # the site's own ordering: surfaces momentum + big brands
}
LIMIT, MAX_PAGES, PAGE_SLEEP = 50, 20, 1.5
BARREN_STOP = 2                  # stop after 2 pages in a row with no new accepted deals
RUN_BUDGET_SEC = 240             # global runtime guard for the sweep
VEL_ANY, VEL_VISIBLE = 2000, 1000
MIN_REVIEWS, CODE_MIN_PCT, CODE_AGE_H = 25, 20, 24
PRICE_TTL_H, KEEP_DAYS, CAP = 72, 7, 1000
MAX_CONFIRM_CALLS = 10
AMAZON_TAG = os.environ.get("AMAZON_TAG", "")
CONTACT = os.environ.get("BOT_CONTACT", "you@example.com")
UA = f"DealsBot/1.0 (+{CONTACT})"
OUT, HIST = Path("data/dealseek_deals.json"), Path("data/price_history.json")
AMZ = "ATVPDKIKX0DER"
VISIBLE_TYPES = {"price_drop", "coupon", "extra_discount", "subscribe_save"}

BLOCK_SUBCATS = {"vitamins, minerals & supplements"}
BLOCK_KW = ["berberine","gummies","capsule","tablet supplement","melatonin","ashwagandha","weight loss",
    "detox","fat burn","testosterone","nootropic","probiotic","creatine","protein powder","diet pill",
    "quit smoking","anxiety relief","magnesium citrate","sleep aid","appetite"]
BULKY_KW = ["walking pad","treadmill","sauna","gaming chair","recliner","mattress",
    "air compression recovery","leg massager","vibration plate"]
DOWN_KW = ["red light therapy","led mask","led light therapy","pain relief","arthritis"]
HERO = {"apple","jbl","ninja","nike","adidas","skechers","under armour","crock-pot","carote","mueller",
    "maybelline","neutrogena","dr.melaxin","stardrops","arm & hammer","baseus","lisen","coslus",
    "coodoo","kinglucky","soyee","bounty","duracell","milk-bone","saucony","lefant"}
CORE = {"home & kitchen","health & household","beauty & personal care","tools & home improvement",
    "patio, lawn & garden","toys & games"}
SLUG = {"home & kitchen":"home-kitchen","health & household":"household-essentials",
    "beauty & personal care":"beauty","electronics":"tech","cell phones & accessories":"tech",
    "apple products":"tech","tools & home improvement":"home-improvement","patio, lawn & garden":"garden",
    "toys & games":"toys","clothing, shoes & jewelry":"apparel","sports & outdoors":"sports",
    "arts, crafts & sewing":"crafts","automotive":"automotive","industrial & scientific":"industrial"}

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("sync")
now = lambda: datetime.now(timezone.utc)
iso = lambda t: t.isoformat()

def pts(s):
    if not s: return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def clean(s):
    s = str(s or "")
    if _ftfy: return _ftfy(s)
    try: return s.encode("latin1").decode("utf8")
    except Exception: return s

def sold_note(n):
    n = max(0, int(n or 0))
    for cut, lab in [(100000,"100k+"),(50000,"50k+"),(10000,"10k+"),(5000,"5k+"),(1000,"1k+"),(500,"500+"),(100,"100+")]:
        if n >= cut: return f"{lab} bought last month"
    return None

def atomic_write_json(path, obj):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush(); os.fsync(f.fileno())
    if path.exists():
        try: path.with_name(path.name + ".bak").write_bytes(path.read_bytes())
        except OSError: pass
    os.replace(tmp, path)

# ---------------- fetch ----------------
def get_json(sess, base, path, params):
    for host in (HOSTS if base is None else [base]):
        try:
            r = sess.get(host + path, params=params, timeout=15,
                         headers={"User-Agent": UA, "Accept": "application/json"})
            if r.status_code != 200: continue
            return r.json(), host
        except Exception as e:
            log.warning("fetch %s%s failed: %s", host, path, e)
    return None, None

def sponsored_asins(sess):
    data, _ = get_json(sess, None, "/collections/carousel/top_50",
                       {"page": "1", "limit": "50", "top50Refresh": "fast"})
    out = set()
    for d in (data or {}).get("deals", []):
        if d.get("is_sponsored") and d.get("asin"): out.add(d["asin"])
    log.info("sponsored blocklist: %d ASINs", len(out))
    return out

def confirm_alive(sess, asin):
    for host in (HOSTS[1], HOSTS[0]):
        data, _ = get_json(sess, host, "/deals", {"query": asin, "limit": "5"})
        if data is None: continue
        rows = data if isinstance(data, list) else data.get("deals", [])
        if any(d.get("asin") == asin for d in rows): return True
    return False

# ---------------- normalize ----------------
def normalize(d):
    price = float(d.get("price") or 0); disc = float(d.get("discounted_price") or 0)
    lst = float(d.get("list_price") or 0)
    if disc and price and disc < price: original, final = price, disc
    elif lst and lst > (disc or price): original, final = lst, (disc or price)
    else: original, final = None, (disc or price)
    pct = round((1 - final / original) * 100) if original else round(float(d.get("discount_percentage") or 0))
    pct = max(0, pct)
    dt = d.get("discounts") or []
    if "affiliate_promo" in dt: dtype = "affiliate_promo"
    elif d.get("promo_code"): dtype = "promo_code"
    elif d.get("coupon_value"): dtype = "coupon"
    elif d.get("extra_discount_amount"): dtype = "extra_discount"
    elif d.get("sns_base_discount") or d.get("sns_coupon_value"): dtype = "subscribe_save"
    else: dtype = "price_drop"
    exp = pts(d.get("expired_at")); exp = None if (exp and exp.year <= 1970) else exp
    ids = d.get("image_ids") or []
    img_urls = [(i if str(i).startswith("http") else f"https://m.media-amazon.com/images/I/{i}._AC_SL1500_.jpg") for i in ids]
    asin = d["asin"]
    amz_url = f"https://www.amazon.com/dp/{asin}" + (f"?tag={AMAZON_TAG}" if AMAZON_TAG else "")
    cat = clean(d.get("category")).lower()
    return {
        "asin": asin, "parent_asin": d.get("parent_asin"),
        "merchant_id": d.get("merchant_id"), "merchant": clean(d.get("merchant_name")),
        "sold_by_amazon": d.get("merchant_id") == AMZ,
        "title": clean(d.get("title")), "brand": clean(d.get("brand_name")),
        "category": clean(d.get("category")), "category_slug": SLUG.get(cat, "other"),
        "subcategory": clean(d.get("subcategory")),
        "deal_type": dtype, "original_price": original, "final_price": final,
        "savings_pct": pct, "list_price": lst,
        "promo_code": d.get("promo_code") or "", "coupon_value": d.get("coupon_value") or "",
        "extra_discount": d.get("extra_discount_amount") or "",
        "sns_discount": d.get("sns_base_discount") or "",
        "rating": float(d.get("avg_rating") or 0), "ratings_count": int(d.get("ratings_count") or 0),
        "bought": max(0, int(d.get("bought_past_month") or 0)),
        "is_choice": bool(d.get("is_amazon_choice")), "low3m": bool(d.get("lowest_price_3_months")),
        "is_fba": bool(d.get("is_fba")), "is_lightning": bool(d.get("has_lightning_deal") or d.get("is_lightning_deal")),
        "requires_paid_shipping": bool(d.get("requires_paid_shipping")),
        "num_variations": int(d.get("num_variations") or 0),
        "last_verified_promo": d.get("last_verified_promo") or "",
        "expires_at": iso(exp) if exp else None,
        "image": d.get("image"), "image_ids": ids, "image_urls": img_urls,
        "amazon_url": amz_url, "dealseek_url": f"https://dealseek.com/dp/{asin}",
    }

def blurb(r):
    p = [f'{r["savings_pct"]}% off']
    if r["rating"] > 0: p.append(f'{r["rating"]}★ ({r["ratings_count"]:,})')
    elif r["ratings_count"] >= 1000: p.append(f'{r["ratings_count"]:,} ratings')
    if s := sold_note(r["bought"]): p.append(s)
    if r["is_choice"]: p.append("Amazon's Choice")
    if r["low3m"]: p.append("3-month low")
    if r["coupon_value"]: p.append(f'Clip {r["coupon_value"]} coupon')
    elif r["promo_code"]: p.append(f'Code {r["promo_code"]}')
    if r["sns_discount"]: p.append(f'S&S {r["sns_discount"]}')
    e = pts(r.get("expires_at"))
    if e: p.append("Ends " + e.strftime("%b %d"))
    return " • ".join(p)

# ---------------- policy ----------------
def rating_ok(r):
    return r["rating"] >= 4.0 or (r["rating"] >= 3.9 and r["ratings_count"] >= 500) \
        or (r["rating"] == 0 and r["ratings_count"] >= 1000)   # 0-star glitch guard

def hard_block(r, sponsored):
    t = (r["title"] + " " + r["subcategory"]).lower()
    if r["asin"] in sponsored: return "sponsored"
    if r["deal_type"] == "affiliate_promo": return "affiliate_promo"
    if r["is_lightning"]: return "lightning"
    if r["subcategory"].lower() in BLOCK_SUBCATS: return "supplement"
    if any(k in t for k in BLOCK_KW): return "health-claim/ingestible"
    if r["ratings_count"] == 0: return "choice-data-error" if r["is_choice"] else "zero-reviews"
    if (r["final_price"] or 0) >= 100 and not r["is_fba"] and not r["sold_by_amazon"]: return "grey-market"
    return None

def velocity_ok(r):
    b = r["bought"]
    return b >= VEL_ANY or (b >= VEL_VISIBLE and r["deal_type"] in VISIBLE_TYPES)

def code_fresh(r):
    lv = pts(r["last_verified_promo"])
    return bool(lv) and (now() - lv) <= timedelta(hours=CODE_AGE_H)

def accept(r, sponsored):
    if b := hard_block(r, sponsored): return None, b
    if not velocity_ok(r): return None, "low-velocity"          # hard floor, no bypass
    if r["ratings_count"] < MIN_REVIEWS or not rating_ok(r): return None, "low-proof"
    if r["deal_type"] == "promo_code":
        if not code_fresh(r): return None, "code-stale"
        if r["savings_pct"] < CODE_MIN_PCT: return None, "code-weak"
        return 2, "code"
    return 1, "primary"   # visible-on-page deal with >=1000 bought: accept regardless of %

def score(r, tier):
    t = r["title"].lower()
    s = 3.0 * math.log10(r["bought"] + 1)          # momentum dominates
    if r["deal_type"] in VISIBLE_TYPES: s += 3     # S&S / drops / coupons first
    s += 1.0 * r["is_choice"]                      # Choice = boost, not bypass
    s += 1.5 * r["low3m"]
    s += 2 if (r["brand"].lower() in HERO or r["sold_by_amazon"]) else 0
    s += 1 if (r["coupon_value"] or r["sns_discount"]) else 0
    s += 1.5 if 8 <= (r["final_price"] or 0) <= 35 else 0
    s += 1 if r["category"].lower() in CORE else 0
    s += 0.5 if tier == 1 else -0.5                # codes rank last
    if any(k in t for k in BULKY_KW): s -= 2
    if (r["final_price"] or 0) > 80 and r["brand"].lower() not in HERO: s -= 1.5
    if r["num_variations"] > 50: s -= 1
    if any(k in t for k in DOWN_KW): s -= 1
    if r["requires_paid_shipping"]: s -= 0.5
    return round(s, 2)

# ---------------- sweep (deep pagination) ----------------
def sweep(sess, sponsored, deadline):
    accepted, reasons = [], {}
    seen_raw, seen_acc, raw_keys = set(), set(), set()
    raw_count, barren, pinned = 0, 0, None
    for page in range(1, MAX_PAGES + 1):
        if time.monotonic() > deadline:
            log.info("runtime budget reached at page %d", page); break
        p = dict(FEED, page=str(page), limit=str(LIMIT))
        data, host = get_json(sess, pinned, "/deals", p)
        if data is None: break
        if pinned is None: pinned = host
        rows = data if isinstance(data, list) else data.get("deals", [])
        raw_count += len(rows)
        new_acc = 0
        for d in rows:
            if not d.get("asin"): continue
            rk = (d.get("asin"), d.get("merchant_id"))
            if rk in seen_raw: continue
            seen_raw.add(rk)
            r = normalize(d)
            raw_keys.add(key(r))
            tier, why = accept(r, sponsored)
            if tier:
                ak = key(r)
                if ak not in seen_acc:
                    seen_acc.add(ak)
                    accepted.append((r, tier, score(r, tier)))
                    new_acc += 1
            else:
                reasons[why] = reasons.get(why, 0) + 1
        log.info("page %d via %s: %d rows, %d new accepted", page, host, len(rows), new_acc)
        more = isinstance(data, dict) and data.get("has_more")
        if len(rows) < LIMIT or (isinstance(data, dict) and not more): break
        barren = barren + 1 if new_acc == 0 else 0
        if barren >= BARREN_STOP:
            log.info("stopping: %d barren pages in a row", barren); break
        time.sleep(PAGE_SLEEP)
    return accepted, reasons, raw_keys, raw_count

# ---------------- catalog / lifecycle ----------------
def key(r): return f'{r.get("asin")}|{r.get("merchant_id")}'

def load(p):
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, (dict, list)) else {}
    except Exception:
        return {}

def merge(catalog, hist, accepted, raw_keys, sponsored, sess):
    t = iso(now()); acc_keys = set(); attempts = 0
    for r, tier, sc in accepted:
        k = key(r); acc_keys.add(k)
        r.update(blurb=blurb(r), score=sc, tier=tier)
        old = catalog.get(k)
        if old:
            base_price = old.get("deal_price") or old.get("final_price") or r["final_price"]
            base_coupon = old.get("baseline_coupon", bool(old.get("coupon_value")))
            r["deal_price"] = min(base_price, r["final_price"]) if r["final_price"] else base_price
            r["baseline_coupon"] = base_coupon
            rose = r["final_price"] and base_price and r["final_price"] > base_price * 1.02
            lost_coupon = base_coupon and not r["coupon_value"]
            r.update(first_seen=old.get("first_seen", t), missed_cycles=0, gate_miss=0,
                     last_confirmed=t, expired_since=None)
            r["status"], r["cta_enabled"] = ("price_changed", False) if (rose or lost_coupon) else ("live", True)
        else:
            r.update(deal_price=r["final_price"], baseline_coupon=bool(r["coupon_value"]),
                     first_seen=t, last_confirmed=t, missed_cycles=0, gate_miss=0,
                     status="live", cta_enabled=True, expired_since=None)
        catalog[k] = r
        h = hist.setdefault(k, []); h.append({"t": t, "p": r["final_price"]}); hist[k] = h[-30:]

    for k, rec in catalog.items():
        if k in acc_keys or rec.get("status") != "live": continue
        if k in raw_keys:
            # still in feed but no longer passes gates (e.g. code went stale, momentum dropped)
            rec["gate_miss"] = rec.get("gate_miss", 0) + 1
            if rec["gate_miss"] >= 2:
                rec.update(status="expired", cta_enabled=False, expired_since=t)
        else:
            # absent from the whole sweep -> confirm once, then expire
            rec["missed_cycles"] = rec.get("missed_cycles", 0) + 1
            if rec["missed_cycles"] >= 2:
                alive = False
                if attempts < MAX_CONFIRM_CALLS:
                    attempts += 1
                    alive = confirm_alive(sess, rec.get("asin"))
                if alive:
                    rec["missed_cycles"] = 0; rec["last_confirmed"] = t
                else:
                    rec.update(status="expired", cta_enabled=False, expired_since=t)

    for k, rec in catalog.items():
        if rec.get("status") != "live": continue
        exp = pts(rec.get("expires_at")); lv = pts(rec.get("last_verified_promo"))
        lc = pts(rec.get("last_confirmed")) or now()
        if (exp and now() > exp) or \
           (rec.get("deal_type") == "promo_code" and (not lv or now() - lv > timedelta(hours=CODE_AGE_H))) or \
           (now() - lc > timedelta(hours=PRICE_TTL_H)) or \
           (rec.get("asin") in sponsored):
            rec.update(status="expired", cta_enabled=False, expired_since=t)

    keep = {}
    for k, rec in catalog.items():
        es = pts(rec.get("expired_since"))
        if rec.get("status") == "live" or not es or now() - es <= timedelta(days=KEEP_DAYS):
            keep[k] = rec
    if len(keep) > CAP:
        live = sorted((v for v in keep.values() if v.get("status") == "live"),
                      key=lambda x: -(x.get("score") or 0))[:CAP]
        dead = sorted((v for v in keep.values() if v.get("status") != "live"),
                      key=lambda x: x.get("expired_since") or "", reverse=True)[:max(0, CAP - len(live))]
        keep = {key(v): v for v in live + dead}
    return keep, hist

def main():
    start = time.monotonic()
    sess = requests.Session()
    sponsored = sponsored_asins(sess)
    accepted, reasons, raw_keys, raw_count = sweep(sess, sponsored, start + RUN_BUDGET_SEC)

    catalog_raw, hist = load(OUT), load(HIST)
    deals_list = catalog_raw.get("deals", []) if isinstance(catalog_raw, dict) else catalog_raw
    catalog = {key(r): r for r in deals_list if r.get("asin")}
    hist = hist if isinstance(hist, dict) else {}

    if raw_count == 0:
        log.warning("empty fetch (API down or blocked) - keeping catalog unchanged, skipping expiry")
        deals = sorted(catalog.values(), key=lambda x: (x.get("status") != "live", -(x.get("score") or 0)))
        atomic_write_json(OUT, {"updated_at": iso(now()), "count": len(deals), "deals": deals})
        return

    catalog, hist = merge(catalog, hist, accepted, raw_keys, sponsored, sess)
    deals = sorted(catalog.values(), key=lambda x: (x.get("status") != "live", -(x.get("score") or 0)))
    atomic_write_json(OUT, {"updated_at": iso(now()), "count": len(deals), "deals": deals})
    atomic_write_json(HIST, hist)
    live = sum(1 for d in deals if d.get("status") == "live")
    log.info("raw=%d accepted=%d live=%d total=%d dropped=%s",
             raw_count, len(accepted), live, len(deals), reasons)

if __name__ == "__main__":
    main()
