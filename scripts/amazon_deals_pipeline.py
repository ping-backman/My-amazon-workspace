#!/usr/bin/env python3
"""
amazon_deals_pipeline.py
Pulls Amazon deals from RSS blogs, resolves ASINs, caches lookups in SQLite,
and writes data/deals.json (atomic write). Title-first price extraction.
"""

import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests
from bs4 import BeautifulSoup

# ---------------- config ----------------
RSS_FEEDS: list[dict[str, Any]] = [
    {"name": "DealNews Amazon", "url": "https://www.dealnews.com/c196/Amazon/?rss=1", "priority": 9},
    {"name": "Hip2Save", "url": "https://hip2save.com/feed/", "priority": 10},
    {"name": "9to5Toys Tech Deals", "url": "https://9to5toys.com/feed/", "priority": 9},
    {"name": "Free Stuff Finder", "url": "https://www.freestufffinder.com/feed/", "priority": 8},
    {"name": "The Freebie Guy", "url": "https://thefreebieguy.com/feed/", "priority": 8},
    {"name": "Deals - Fabulessly Frugal", "url": "https://fabulesslyfrugal.com/category/deals/feed/", "priority": 8},
    {"name": "Money Saving Mom", "url": "https://moneysavingmom.com/feed/", "priority": 8},
    {"name": "Passionate Penny Pincher", "url": "https://passionatepennypincher.com/feed/", "priority": 7},
]

MAX_PRICE_USD = 40.0
MIN_DISCOUNT_PCT = 20.0
MAX_DEALS_OUTPUT = 120
CACHE_DB_PATH = Path(os.getenv("DEALS_CACHE_DB", "data/deals_cache.db"))
JSON_OUTPUT_PATH = Path(os.getenv("DEALS_JSON_PATH", "data/deals.json"))

FETCH_SOURCE_PAGES = True
MAX_PAGE_FETCHES_PER_FEED = 6
MAX_REDIRECT_LOOKUPS_PER_FEED = 20
PAGE_FETCH_DELAY_SEC = 0.2
REQUEST_TIMEOUT_SEC = 10.0
MAX_PIPELINE_RUNTIME_SEC = 240
MAX_HTML_BYTES = 1_000_000
NEGATIVE_CACHE_TTL_SEC = 12 * 3600

REDIRECT_PARAM_NAMES = {"url", "u2", "u", "dest", "target", "r", "out", "go", "redirect", "link", "href", "to"}
REDIRECT_DECODE_DEPTH = 3
REDIRECT_HOST_HINTS = ("amzn.to", "skimresources.com", "go.skimresources.com", "howl.me",
                       "redirect", "aff.", "track.", "clk.", "click.", "href.li")
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ---------------- regexes ----------------
ASIN_PATH_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?![A-Z0-9])", re.IGNORECASE)
DOLLAR_PRICE_RE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)")
WAS_PRICE_RE = re.compile(
    r"\b(?:reg\.?|regular|was|list\s*price|msrp|compare\s*at|before|originally|value)\s*[:\-]?\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE)
NOW_PRICE_RE = re.compile(
    r"\b(?:now|only|just|down\s+to|as\s+low\s+as|from|for\s+just|for|at|sale|final\s+price|low)\s*[:\-]?\s*\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE)
PCT_OFF_RE = re.compile(r"([1-9][0-9]?)\s*%\s*(?:off|savings?|discount)", re.IGNORECASE)
PER_UNIT_RE = re.compile(r"^\s*(?:each|per\b|/\s*\w+|¢)", re.IGNORECASE)

PROMO_CUE_RE = re.compile(
    r"(?:promo\s*code|coupon\s*code|discount\s*code|use\s*code|enter\s*code|apply\s*code|with\s*code|code\s*[:#])\s*['\"“”]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{3,15})",
    re.IGNORECASE)
FALSE_CODE_WORDS = {"EXPIRES","EXPIRED","THANKS","THANKYOU","COUPON","CODES","CODE","PROMO","SALE","TODAY",
    "ONLY","SHIPPED","AMAZON","PRIME","BLACK","FRIDAY","CYBER","MONDAY","DEAL","DEALS","EXTRA","SAVE",
    "NEEDED","CLICK","HERE","FREE","OFFER","DISCOUNT","APPLY","CLIP","CART","PAGE","HOT","NEW","OFF",
    "USE","ENTER","WITH","THIS","THAT","YOUR","PRICE","DROP","WHILE","SUPPLIES","LAST","CHECKOUT"}

NON_AMAZON_RE = re.compile(
    r"\b(?:walmart|kohls?|kohl'?s|macy'?s|ulta|wayfair|sam'?s\s+club|target\.com|sephora|lowe'?s|"
    r"home\s+depot|best\s+buy|groupon|krispy\s+kreme|dave\s+&?\s*buster|cheesecake\s+factory|spafinder)\b",
    re.IGNORECASE)
GIFT_CARD_RE = re.compile(r"\bgift\s*cards?\b|\be?gift\b", re.IGNORECASE)
HEALTH_BLOCK_RE = re.compile(
    r"\b(?:supplement|vitamin|berberine|gummies|melatonin|ashwagandha|weight\s+loss|detox|fat\s+burn|"
    r"testosterone|nootropic|probiotic|creatine|protein\s+powder|diet\s+pill|quit\s+smoking|"
    r"anxiety\s+relief|sleep\s+aid|red\s+light\s+therapy|led\s+mask|light\s+therapy)\b", re.IGNORECASE)
NON_DEAL_EDITORIAL_RE = re.compile(
    r"(?:^\s*\d+\s+(?:at-?home\s+)?hobbies\b|\bgift\s+guide\b|\bideas\s+you\s+can\b|\bthings\s+to\s+do\b|"
    r"\bhow\s+to\s+(?:make|clean|organize)\b|\bsweepstakes\b|\bgiveaway\b)", re.IGNORECASE)
EXCLUDED_PRODUCT_RE = re.compile(
    r"\b(?:sofa|couch|sectional|mattress|bed\s*frame|dining\s+table|dresser|bookcase|refrigerator|"
    r"washing\s+machine|dryer|dishwasher|range\s*hood|t-?shirt|tee|jeans|hoodie|sweater|dress|"
    r"leggings|socks|underwear|bra|sneakers?|loafers?|boots?|sandals?|pants|sweatpants|joggers|shorts|skirt|skort)\b",
    re.IGNORECASE)
BAD_IMAGE_RE = re.compile(
    r"(?:pixel|tracking|spacer|1x1|avatar|gravatar|logo|icon|badge|button|facebook|twitter|pinterest|"
    r"instagram|tiktok|youtube|feedburner|doubleclick|googlesyndication|amazon-adsystem|"
    r"s\.w\.org/images/core/emoji|/emoji/|\.gif(?:$|\?))", re.IGNORECASE)
BAD_LINK_NEIGHBORHOOD_RE = re.compile(
    r"(?:related|sponsored|advertisement|also\s+(?:bought|viewed)|customers\s+also|carousel|similar|recommended)",
    re.IGNORECASE)

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("Tech Accessories", ("usb","usb-c","charger","charging","cable","cord","power bank","magsafe","earbud",
        "earbuds","headphone","headphones","webcam","adapter","hub","stand","mount","mouse","keyboard",
        "airtag","screen protector","phone case","dash cam","smart plug")),
    ("Beauty", ("lip tint","lip gloss","lip mask","lip balm","serum","moisturizer","cleanser","toner",
        "sunscreen","spf","mascara","eyeliner","foundation","concealer","blush","makeup","skincare",
        "retinol","hyaluronic","peptide","eye patch","eye patches","hair mask","hair oil","heat protectant",
        "perfume","fragrance","body mist","nail polish","cuticle")),
    ("Home & Kitchen", ("kitchen","cookware","pan","skillet","pot","air fryer","coffee","mug","tumbler",
        "water bottle","storage container","food storage","organizer","organization","pantry","sink",
        "cutting board","utensil","dish","towel","bath mat","shower curtain","candle","throw blanket",
        "blanket","pillow","sheet","rug","lamp")),
    ("Everyday Essentials", ("shampoo","conditioner","body wash","soap","hand soap","deodorant","toothpaste",
        "toothbrush","floss","lotion","body lotion","scrub","trash bag","trash bags","paper towel",
        "toilet paper","tissue","laundry","detergent","dish soap","sanitizer","disinfectant","wipes",
        "tea","snack","snacks","dog biscuit","dog treats","cat food","cat treats","pet")),
]

# ---------------- atomic json ----------------
def atomic_write_json(path: Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        try:
            path.with_name(path.name + ".bak").write_bytes(path.read_bytes())
        except OSError:
            pass
    os.replace(tmp, path)

# ---------------- cache ----------------
def init_cache(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE IF NOT EXISTS url_cache (
        raw_url TEXT PRIMARY KEY, resolved_url TEXT, asin TEXT,
        updated_at INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS seen_deals (
        deal_key TEXT PRIMARY KEY, first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL)""")
    conn.commit()
    return conn

# ---------------- url / asin ----------------
def clean_url_string(raw):
    if not raw: return ""
    u = html.unescape(raw).strip()
    if u.startswith("//"): u = "https:" + u
    return u

def is_amazon_host(url):
    try: host = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError: return False
    return host == "amazon.com" or host.endswith(".amazon.com")

def should_follow_redirect(url):
    if not url.startswith(("http://", "https://")) or is_amazon_host(url): return False
    low = url.lower()
    return any(h in low for h in REDIRECT_HOST_HINTS)

def extract_asin_from_url(url):
    if not url: return None
    try: parsed = urllib.parse.urlparse(url)
    except ValueError: return None
    m = ASIN_PATH_RE.search(parsed.path or "")
    if m:
        a = m.group(1).upper()
        if len(set(a)) >= 3: return a
    qs = urllib.parse.parse_qs(parsed.query or "")
    for key in ("asin", "ASIN", "pd_rd_i"):
        for val in qs.get(key, []):
            c = val.strip().upper()
            if re.fullmatch(r"[B0][A-Z0-9]{9}", c) and len(set(c)) >= 3: return c
    return None

def decode_wrapped_url(url, depth=0):
    u = clean_url_string(url)
    if not u or depth >= REDIRECT_DECODE_DEPTH: return u
    try: parsed = urllib.parse.urlparse(u)
    except ValueError: return u
    q = urllib.parse.parse_qs(parsed.query or "")
    for param in REDIRECT_PARAM_NAMES:
        for val in q.get(param, []):
            d = clean_url_string(urllib.parse.unquote(urllib.parse.unquote(val)))
            if d.startswith(("http://", "https://")): return decode_wrapped_url(d, depth + 1)
    return u

def canonical_amazon_url_from_asin(asin):
    return f"https://www.amazon.com/dp/{asin.upper()}" if asin else None

def resolve_redirect_and_asin(raw_url, session, conn, budget, deadline):
    cleaned = clean_url_string(raw_url)
    unwrapped = decode_wrapped_url(cleaned)
    asin = extract_asin_from_url(unwrapped)
    if asin: return canonical_amazon_url_from_asin(asin), asin
    try:
        row = conn.execute("SELECT resolved_url, asin, updated_at FROM url_cache WHERE raw_url=?", (cleaned,)).fetchone()
        if row is not None:
            if row[1]: return row[0], row[1]
            if time.time() - (row[2] or 0) < NEGATIVE_CACHE_TTL_SEC: return None, None
    except sqlite3.Error:
        pass
    resolved = None
    if time.monotonic() < deadline and budget[0] > 0 and should_follow_redirect(unwrapped):
        budget[0] -= 1
        try:
            resp = session.get(unwrapped, timeout=REQUEST_TIMEOUT_SEC, allow_redirects=True, stream=True)
            final = resp.url or unwrapped
            resp.close()
            resolved = extract_asin_from_url(decode_wrapped_url(final))
        except Exception:
            resolved = None
    canon = canonical_amazon_url_from_asin(resolved)
    try:
        conn.execute("INSERT OR REPLACE INTO url_cache (raw_url,resolved_url,asin,updated_at) VALUES (?,?,?,?)",
                     (cleaned, canon, resolved, int(time.time())))
        conn.commit()
    except sqlite3.Error:
        pass
    return canon, resolved

class BudgetedPageFetcher:
    def __init__(self, session, deadline, max_fetches=MAX_PAGE_FETCHES_PER_FEED):
        self.session, self.deadline, self.max_fetches, self.count = session, deadline, max_fetches, 0
    def fetch_html(self, url):
        u = clean_url_string(url)
        if not u.startswith(("http://","https://")) or self.count >= self.max_fetches or time.monotonic() >= self.deadline:
            return ""
        try:
            resp = self.session.get(u, timeout=REQUEST_TIMEOUT_SEC, stream=True)
            if not resp.ok: resp.close(); return ""
            ct = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in ct and "xml" not in ct: resp.close(); return ""
            chunks, total = [], 0
            for ch in resp.iter_content(chunk_size=16384):
                if not ch or time.monotonic() >= self.deadline: break
                chunks.append(ch); total += len(ch)
                if total >= MAX_HTML_BYTES: break
            resp.close(); self.count += 1
            if PAGE_FETCH_DELAY_SEC > 0 and time.monotonic() < self.deadline: time.sleep(PAGE_FETCH_DELAY_SEC)
            return b"".join(chunks).decode("utf-8", errors="replace")
        except Exception:
            return ""

def find_amazon_links_in_html(html_str, title):
    if not html_str: return []
    tw = {w for w in re.findall(r"[a-z0-9]{3,}", (title or "").lower())}
    soup = BeautifulSoup(html_str, "html.parser")
    cands = []
    for idx, a in enumerate(soup.find_all("a", href=True)):
        href = clean_url_string(a.get("href"))
        if not href: continue
        pt = a.parent.get_text(" ", strip=True) if a.parent else ""
        if BAD_LINK_NEIGHBORHOOD_RE.search(pt): continue
        asin = extract_asin_from_url(decode_wrapped_url(href))
        if not asin: continue
        aw = set(re.findall(r"[a-z0-9]{3,}", a.get_text(" ", strip=True).lower()))
        cands.append((len(tw & aw), -idx, f"https://www.amazon.com/dp/{asin}"))
    cands.sort(reverse=True)
    seen, out = set(), []
    for _, _, c in cands:
        if c not in seen: seen.add(c); out.append(c)
    return out

# ---------------- image / price / code / category ----------------
def is_valid_image_url(url):
    u = clean_url_string(url)
    return u.startswith(("http://","https://")) and not BAD_IMAGE_RE.search(u)

def extract_image_url(entry, html_blob, asin):
    for k in ("media_content","media_thumbnail","enclosures"):
        for m in (entry.get(k) or []):
            if isinstance(m, dict):
                c = clean_url_string(m.get("url") or m.get("href"))
                if is_valid_image_url(c): return c
    if html_blob:
        for img in BeautifulSoup(html_blob, "html.parser").find_all("img"):
            if (img.get("width") or "").strip() in {"1","16","24","32"} or (img.get("height") or "").strip() in {"1","16","24","32"}:
                continue
            for attr in ("data-lazy-src","data-src","src"):
                s = clean_url_string(img.get(attr))
                if is_valid_image_url(s): return s
    if asin: return f"https://images-na.ssl-images-amazon.com/images/P/{asin}.01._SL500_.jpg"
    return None

def _pf(raw):
    try: v = float(raw.replace(",", "").strip())
    except (ValueError, TypeError): return None
    return round(v, 2) if 0.50 <= v <= 5000.0 else None

def _first_cue_price(text, cue_re):
    for m in cue_re.finditer(text or ""):
        tail = (text or "")[m.end():m.end() + 14]
        if PER_UNIT_RE.search(tail): continue
        p = _pf(m.group(1))
        if p is not None: return p
    return None

def extract_prices_and_discount(title, clean_text):
    body = (clean_text or "")[:400]
    now = _first_cue_price(title, NOW_PRICE_RE)
    if now is None:
        td = [_pf(m.group(1)) for m in DOLLAR_PRICE_RE.finditer(title)]
        td = [p for p in td if p is not None]
        if td: now = min(td)
    if now is None:
        now = _first_cue_price(body, NOW_PRICE_RE)
        if now is None:
            bd = [_pf(m.group(1)) for m in DOLLAR_PRICE_RE.finditer(body)]
            bd = [p for p in bd if p is not None]
            if bd: now = min(bd)

    was = None
    for src in (title, body):
        vals = [_pf(m.group(1)) for m in WAS_PRICE_RE.finditer(src)]
        vals = [w for w in vals if w is not None and (now is None or w > now * 1.05)]
        if vals: was = max(vals); break
    if was is None and now is not None:
        for src in (title, body):
            vals = [_pf(m.group(1)) for m in DOLLAR_PRICE_RE.finditer(src)]
            vals = [d for d in vals if d is not None and d > now * 1.15]
            if vals: was = max(vals); break
    if was is not None and now is not None and was <= now: was = None

    pct = None
    if now is not None and was is not None and was > now:
        r = (was - now) / was * 100.0
        if 5.0 <= r <= 92.0: pct = round(r, 1)
    if pct is None:
        for src in (title, body):
            ms = [float(m.group(1)) for m in PCT_OFF_RE.finditer(src) if 10.0 <= float(m.group(1)) <= 92.0]
            if ms: pct = max(ms); break
    return was, now, pct

def extract_promo_code(title, clean_text):
    tw = {w.lower() for w in re.findall(r"[A-Za-z]+", title or "")}
    for src in (title, (clean_text or "")[:600]):
        for m in PROMO_CUE_RE.finditer(src or ""):
            c = m.group(1).strip().strip(".,!?;:()[]\"'")
            u = c.upper()
            if not (4 <= len(u) <= 15) or u in FALSE_CODE_WORDS: continue
            if u.isdigit() or re.fullmatch(r"(19|20)\d\d", u): continue
            if not any(ch.isalpha() for ch in u): continue
            if u.isalpha() and u.lower() in tw and not c.isupper(): continue
            return u
    return None

def classify_category(title, clean_text):
    t, x = (title or "").lower(), (clean_text or "").lower()
    if EXCLUDED_PRODUCT_RE.search(t): return None
    kw = dict(CATEGORY_KEYWORDS)
    for cat in ("Beauty","Tech Accessories","Everyday Essentials","Home & Kitchen"):
        if any(k in t for k in kw[cat]): return cat
    for cat, ks in CATEGORY_KEYWORDS:
        if any(k in x[:300] for k in ks): return cat
    return None

def skip_entry(title, text):
    if NON_DEAL_EDITORIAL_RE.search(title): return True
    if NON_AMAZON_RE.search(title): return True
    if GIFT_CARD_RE.search(title): return True
    if HEALTH_BLOCK_RE.search(title): return True
    if EXCLUDED_PRODUCT_RE.search(title): return True
    return False

# ---------------- dedup / score ----------------
def normalize_title_for_dedup(t):
    t = (t or "").lower()
    t = re.sub(r"\$\s*[0-9]+(?:\.[0-9]+)?", " ", t)
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()

def extract_pack_numbers(t): return set(re.findall(r"\b\d+\b", normalize_title_for_dedup(t)))

def is_near_duplicate(a, b):
    if extract_pack_numbers(a) != extract_pack_numbers(b): return False
    ta = {t for t in normalize_title_for_dedup(a).split() if len(t) > 2}
    tb = {t for t in normalize_title_for_dedup(b).split() if len(t) > 2}
    if not ta or not tb: return False
    return len(ta & tb) / len(ta | tb) >= 0.75

def compute_deal_score(priority, pct, code, now, has_image, pub_ts, now_ts):
    s = float(priority) * 4.0
    if pct is not None: s += min(pct, 80.0) * 0.6
    if code: s += 15.0
    if now is not None and now <= 25.0: s += 6.0
    if has_image: s += 4.0
    s -= min(max(0.0, (now_ts - pub_ts) / 3600.0) * 0.35, 15.0)
    return round(s, 1)

def parse_published_timestamp(entry, fallback):
    st = entry.get("published_parsed") or entry.get("updated_parsed")
    if st:
        try:
            dt = datetime(*st[:6], tzinfo=timezone.utc)
            return int(dt.timestamp()), dt.isoformat()
        except Exception: pass
    return fallback, datetime.fromtimestamp(fallback, tz=timezone.utc).isoformat()

# ---------------- pipeline ----------------
def run_pipeline():
    now_ts = int(time.time())
    deadline = time.monotonic() + MAX_PIPELINE_RUNTIME_SEC
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
    conn = init_cache(CACHE_DB_PATH)
    raw = []

    for cfg in RSS_FEEDS:
        if time.monotonic() >= deadline:
            print("[INFO] runtime budget reached; finishing."); break
        name, url, prio = cfg["name"], cfg["url"], int(cfg.get("priority", 5))
        fetcher = BudgetedPageFetcher(session, deadline)
        budget = [MAX_REDIRECT_LOOKUPS_PER_FEED]
        matched = 0
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT_SEC)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"[WARN] feed failed {name}: {e}"); continue

        for entry in feed.entries or []:
            if time.monotonic() >= deadline: break
            try:
                title = re.sub(r"\s+", " ", html.unescape(entry.get("title") or "")).strip()
                source_url = clean_url_string(entry.get("link"))
                if not title or not source_url or skip_entry(title, ""): continue

                parts = []
                if entry.get("summary"): parts.append(str(entry["summary"]))
                for c in entry.get("content") or []:
                    if isinstance(c, dict) and c.get("value"): parts.append(str(c["value"]))
                blob = "\n".join(parts)
                text = re.sub(r"\s+", " ", html.unescape(BeautifulSoup(blob, "html.parser").get_text(" ", strip=True))).strip()
                if skip_entry(title, text): continue

                amazon_url = asin = None
                links = [clean_url_string(a.get("href")) for a in BeautifulSoup(blob, "html.parser").find_all("a", href=True)]
                links += [clean_url_string(l.get("href")) for l in (entry.get("links") or []) if isinstance(l, dict) and l.get("href")]
                for href in links:
                    if not href: continue
                    cu, ca = resolve_redirect_and_asin(href, session, conn, budget, deadline)
                    if ca: amazon_url, asin = cu, ca; break
                if not asin and FETCH_SOURCE_PAGES:
                    ph = fetcher.fetch_html(source_url)
                    if ph:
                        for pu in find_amazon_links_in_html(ph, title):
                            cu, ca = resolve_redirect_and_asin(pu, session, conn, budget, deadline)
                            if ca: amazon_url, asin = cu, ca; break
                if not asin:
                    if NON_AMAZON_RE.search(text) and "amazon" not in text.lower(): continue
                    if NON_AMAZON_RE.search(title) and "amazon" not in title.lower(): continue

                was, now, pct = extract_prices_and_discount(title, text)
                if now is None or now > MAX_PRICE_USD: continue
                if pct is None or pct < MIN_DISCOUNT_PCT: continue
                code = extract_promo_code(title, text)
                cat = classify_category(title, text)
                if not cat: continue
                image = extract_image_url(entry, blob, asin)
                pub_ts, pub_iso = parse_published_timestamp(entry, now_ts)
                dk = f"asin:{asin}" if asin else "title:" + hashlib.md5(normalize_title_for_dedup(title).encode()).hexdigest()[:16]
                score = compute_deal_score(prio, pct, code, now, bool(image), pub_ts, now_ts)
                raw.append({"deal_key": dk, "asin": asin, "title": title, "category": cat,
                    "source_feed": name, "source_url": source_url, "canonical_amazon_url": amazon_url,
                    "image_url": image, "promo_code": code, "was_price": was, "now_price": now,
                    "discount_pct": pct, "published_at": pub_iso, "_ts": pub_ts, "deal_score": score})
                matched += 1
            except Exception as e:
                print(f"[WARN] bad entry in {name}: {e}"); continue
        print(f"[INFO] {name}: {matched} deals ({fetcher.count} pages, {MAX_REDIRECT_LOOKUPS_PER_FEED - budget[0]} redirects)")

    raw.sort(key=lambda x: (x["deal_score"], x["_ts"]), reverse=True)
    deduped, seen = [], set()
    for it in raw:
        if it["deal_key"] in seen: continue
        if any(is_near_duplicate(it["title"], e["title"]) for e in deduped): continue
        seen.add(it["deal_key"])
        deduped.append({k: v for k, v in it.items() if not k.startswith("_")})
        if len(deduped) >= MAX_DEALS_OUTPUT: break

    conn.close(); session.close()
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "count": len(deduped), "deals": deduped}
    atomic_write_json(JSON_OUTPUT_PATH, payload)
    print(f"[DONE] wrote {len(deduped)} deals to {JSON_OUTPUT_PATH}")
    return payload

if __name__ == "__main__":
    run_pipeline()
