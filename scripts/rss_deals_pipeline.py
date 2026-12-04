#!/usr/bin/env python3
import hashlib, html, json, os, re, sqlite3, time, urllib.parse
from datetime import datetime, timezone
from typing import Any
import feedparser, requests
from bs4 import BeautifulSoup

# --- Configuration ---
RSS_FEEDS = [
    {"name": "DealNews Amazon", "url": "https://www.dealnews.com/c196/Amazon/?rss=1", "priority": 9},
    {"name": "Hip2Save", "url": "https://hip2save.com/feed/", "priority": 10},
    {"name": "9to5Toys Tech Deals", "url": "https://9to5toys.com/feed/", "priority": 9},
    {"name": "Free Stuff Finder", "url": "https://www.freestufffinder.com/feed/", "priority": 8},
    {"name": "The Freebie Guy", "url": "https://thefreebieguy.com/feed/", "priority": 8},
    {"name": "Money Saving Mom", "url": "https://moneysavingmom.com/feed/", "priority": 8},
]

MAX_PRICE_USD = 40.0
MIN_DISCOUNT_PCT = 20.0
MAX_DEALS_OUTPUT = 120
CACHE_DB_PATH = os.getenv("DEALS_CACHE_DB", "data/deals_cache.db")
JSON_OUTPUT_PATH = os.getenv("DEALS_JSON_PATH", "data/deals.json")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# --- Regexes (Keep your existing ones) ---
ASIN_PATH_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?![A-Z0-9])", re.IGNORECASE)
DOLLAR_PRICE_RE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)")
WAS_PRICE_RE = re.compile(r"(?:reg\.?|regular|was|list\s*price|msrp|compare\s*at|before|originally|value)\s*[:\-]?\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
NOW_PRICE_RE = re.compile(r"(?:now|only|just|down\s+to|as\s+low\s+as|for\s+just|for|at|sale|final\s*price)\s*[:\-]?\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
PCT_OFF_RE = re.compile(r"([1-9][0-9]?)\s*%\s*(?:off|savings?|discount)", re.IGNORECASE)
PROMO_CUE_RE = re.compile(r"(?:promo\s*code|coupon\s*code|discount\s*code|use\s*code|enter\s*code|apply\s*code|with\s*code|code\s*[:#])\s*['\"“”]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{3,15})", re.IGNORECASE)

FALSE_CODE_WORDS = {"EXPIRES", "EXPIRED", "THANKS", "COUPON", "CODES", "CODE", "PROMO", "SALE", "TODAY", "ONLY", "AMAZON", "PRIME", "BLACK", "FRIDAY", "CYBER", "DEAL", "DEALS", "EXTRA", "SAVE", "FREE", "OFFER", "DISCOUNT", "APPLY", "CLIP", "CART", "PAGE", "HOT", "NEW", "OFF", "USE", "ENTER", "WITH", "THIS", "THAT", "YOUR", "PRICE", "DROP", "WHILE", "SUPPLIES", "LAST", "CHECKOUT"}

# --- Helper Functions (Keep your existing ones) ---
def clean_url_string(raw):
    if not raw: return ""
    u = html.unescape(raw).strip()
    return "https:" + u if u.startswith("//") else u

def extract_asin_from_url(url):
    if not url: return None
    m = ASIN_PATH_RE.search(urllib.parse.urlparse(url).path or "")
    if m and len(set(m.group(1).upper())) >= 3: return m.group(1).upper()
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query or "")
    for key in ("asin", "ASIN", "pd_rd_i"):
        for val in qs.get(key, []):
            if re.fullmatch(r"[B0][A-Z0-9]{9}", val.strip().upper()) and len(set(val.strip().upper())) >= 3:
                return val.strip().upper()
    return None

def _parse_float_price(raw):
    try:
        val = float(raw.replace(",", "").strip())
        return round(val, 2) if 0.50 <= val <= 5000.0 else None
    except (ValueError, TypeError): return None

def extract_prices_and_discount(title, clean_text):
    combined = f"{title} — {clean_text}"
    was_vals = [_parse_float_price(m.group(1)) for m in WAS_PRICE_RE.finditer(combined) if _parse_float_price(m.group(1))]
    now_vals = [_parse_float_price(m.group(1)) for m in NOW_PRICE_RE.finditer(combined) if _parse_float_price(m.group(1))]
    all_dollars = [_parse_float_price(m.group(1)) for m in DOLLAR_PRICE_RE.finditer(title) if _parse_float_price(m.group(1))]
    
    now_price = min(now_vals) if now_vals else (min(all_dollars) if all_dollars else None)
    was_price = max([w for w in was_vals if now_price is None or w > now_price * 1.05]) if was_vals else None
    
    discount_pct = None
    if now_price and was_price and was_price > now_price:
        discount_pct = round(((was_price - now_price) / was_price) * 100.0, 1)
    
    pct_matches = [float(m.group(1)) for m in PCT_OFF_RE.finditer(combined) if 10.0 <= float(m.group(1)) <= 92.0]
    if not discount_pct and pct_matches: discount_pct = max(pct_matches)
    
    return was_price, now_price, discount_pct

def extract_promo_code(title, clean_text):
    for source_str in (title, clean_text[:600]):
        for m in PROMO_CUE_RE.finditer(source_str or ""):
            candidate = m.group(1).strip().strip(".,!?;:()[]\"'").upper()
            if 4 <= len(candidate) <= 15 and candidate not in FALSE_CODE_WORDS and not candidate.isdigit() and any(ch.isalpha() for ch in candidate):
                return candidate
    return None

def normalize_title_for_dedup(title):
    t = re.sub(r"\$\s*[0-9]+(?:\.[0-9]+)?", " ", (title or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", t)).strip()

# --- Main Pipeline ---
def run_pipeline():
    now_ts = int(time.time())
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    
    # 1. Load existing deals for cumulative merge
    existing_deals = []
    if os.path.exists(JSON_OUTPUT_PATH):
        try:
            with open(JSON_OUTPUT_PATH, "r", encoding="utf-8") as f:
                existing_deals = json.load(f).get("deals", [])
        except Exception: pass

    raw_candidates = []
    for feed_cfg in RSS_FEEDS:
        try:
            resp = session.get(feed_cfg["url"], timeout=10)
            resp.raise_for_status()
            parsed_feed = feedparser.parse(resp.content)
        except Exception: continue

        for entry in parsed_feed.entries or []:
            raw_title = re.sub(r"\s+", " ", html.unescape(entry.get("title") or "")).strip()
            source_url = clean_url_string(entry.get("link"))
            if not raw_title or not source_url: continue

            html_parts = [str(entry.get("summary", ""))] + [str(c.get("value", "")) for c in (entry.get("content") or []) if isinstance(c, dict)]
            clean_text = re.sub(r"\s+", " ", html.unescape(BeautifulSoup("\n".join(html_parts), "html.parser").get_text(" ", strip=True))).strip()
            
            asin = extract_asin_from_url(source_url)
            amazon_url = f"https://www.amazon.com/dp/{asin}" if asin else None
            
            was_price, now_price, discount_pct = extract_prices_and_discount(raw_title, clean_text)
            if not now_price or now_price > MAX_PRICE_USD or not discount_pct or discount_pct < MIN_DISCOUNT_PCT: continue
            
            promo_code = extract_promo_code(raw_title, clean_text)
            deal_key = f"asin:{asin}" if asin else "title:" + hashlib.md5(normalize_title_for_dedup(raw_title).encode("utf-8")).hexdigest()[:16]
            
            score = float(feed_cfg["priority"]) * 4.0 + min(discount_pct, 80.0) * 0.6 + (15.0 if promo_code else 0.0) + (6.0 if now_price <= 25.0 else 0.0)
            
            raw_candidates.append({
                "deal_key": deal_key, "asin": asin, "title": raw_title, "category": "General", # Add your category logic back if needed
                "source_feed": feed_cfg["name"], "source_url": source_url, "canonical_amazon_url": amazon_url,
                "image_url": None, "promo_code": promo_code, "was_price": was_price, "now_price": now_price,
                "discount_pct": discount_pct, "published_at": datetime.now(timezone.utc).isoformat(), "deal_score": round(score, 1)
            })

    # 2. Merge with existing and deduplicate
    combined = existing_deals + raw_candidates
    seen = {}
    for item in combined:
        key = item.get("deal_key")
        if key not in seen or item.get("deal_score", 0) > seen[key].get("deal_score", 0):
            seen[key] = item

    final_deals = sorted(seen.values(), key=lambda x: x.get("deal_score", 0), reverse=True)[:MAX_DEALS_OUTPUT]
    
    # 3. Save cumulatively
    os.makedirs(os.path.dirname(JSON_OUTPUT_PATH), exist_ok=True)
    with open(JSON_OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump({"generated_at": datetime.now(timezone.utc).isoformat(), "count": len(final_deals), "deals": final_deals}, f, indent=2, ensure_ascii=False)
    
    print(f"[DONE] Wrote {len(final_deals)} cumulative deals to {JSON_OUTPUT_PATH}")

if __name__ == "__main__":
    run_pipeline()
