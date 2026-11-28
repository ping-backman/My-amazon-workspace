#!/usr/bin/env python3
"""
amazon_deals_pipeline.py
Aggregates daily Amazon deals (target: under $40, 20%+ off, Home & Kitchen,
Everyday Essentials, Beauty, Tech Accessories), resolves direct Amazon ASINs,
caches redirects/ASINs in SQLite (deals_cache.db), and exports deals.json.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import feedparser
import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

RSS_FEEDS: list[dict[str, Any]] = [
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
CACHE_DB_PATH = os.getenv("DEALS_CACHE_DB", "deals_cache.db")
JSON_OUTPUT_PATH = os.getenv("DEALS_JSON_PATH", "deals.json")

FETCH_SOURCE_PAGES = True
MAX_PAGE_FETCHES_PER_FEED = 6
MAX_REDIRECT_LOOKUPS_PER_FEED = 20
PAGE_FETCH_DELAY_SEC = 0.2
REQUEST_TIMEOUT_SEC = 5.0
MAX_PIPELINE_RUNTIME_SEC = 240          # headroom for 7 feeds with page fetches + redirect lookups
MAX_HTML_BYTES = 1_000_000
CACHE_TTL_SECONDS = 7 * 24 * 3600       # re-resolve cached URLs after a week

REDIRECT_PARAM_NAMES = {
    "url", "u2", "u", "dest", "target", "r", "out",
    "go", "redirect", "link", "href", "to",
}
REDIRECT_DECODE_DEPTH = 3

REDIRECT_HOST_HINTS = (
    "amzn.to", "skimresources.com", "go.skimresources.com",
    "howl.me", "redirect", "aff.", "track.", "clk.", "click.",
)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Regexes & Filtering Rules
# ---------------------------------------------------------------------------

ASIN_PATH_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?![A-Z0-9])", re.IGNORECASE)

DOLLAR_PRICE_RE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)")
WAS_PRICE_RE = re.compile(
    r"(?:reg\.?|regular|was|list\s*price|msrp|compare\s*at|before|originally|value)\s*[:\-]?\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
NOW_PRICE_RE = re.compile(
    r"(?:now|only|just|down\s+to|as\s+low\s+as|for\s+just|for|at|sale|final\s+price)\s*[:\-]?\s*\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
PCT_OFF_RE = re.compile(r"([1-9][0-9]?)\s*%\s*(?:off|savings?|discount)", re.IGNORECASE)

PROMO_CUE_RE = re.compile(
    r"(?:promo\s*code|coupon\s*code|discount\s*code|use\s*code|enter\s*code|"
    r"apply\s*code|with\s*code|code\s*[:#])\s*['\"“”]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{3,15})",
    re.IGNORECASE,
)

FALSE_CODE_WORDS = {
    "EXPIRES", "EXPIRED", "THANKS", "THANKYOU", "COUPON", "CODES", "CODE",
    "PROMO", "SALE", "TODAY", "ONLY", "SHIPPED", "AMAZON", "PRIME",
    "BLACK", "FRIDAY", "CYBER", "MONDAY", "DEAL", "DEALS", "EXTRA", "SAVE",
    "NEEDED", "CLICK", "HERE", "FREE", "OFFER", "DISCOUNT", "APPLY", "CLIP",
    "CART", "PAGE", "HOT", "NEW", "OFF", "USE", "ENTER", "WITH", "THIS",
    "THAT", "YOUR", "PRICE", "DROP", "WHILE", "SUPPLIES", "LAST", "CHECKOUT",
}

NON_AMAZON_RE = re.compile(
    r"\b(?:at\s+walmart|walmart\.com|walmart\s+black\s+friday|at\s+kohls?|kohl'?s|"
    r"at\s+macy'?s|macy'?s\.com|at\s+ulta|ulta\.com|ulta\s+black\s+friday|"
    r"wayfair|sam'?s\s+club|sam'?s\s+black\s+friday|at\s+target|target\.com|sephora)\b",
    re.IGNORECASE,
)

NON_DEAL_EDITORIAL_RE = re.compile(
    r"(?:^\s*\d+\s+(?:at-?home\s+)?hobbies\b|\bgift\s+guide\b|\bideas\s+you\s+can\b|"
    r"\bthings\s+to\s+do\b|\bhow\s+to\s+(?:make|clean|organize)\b|\bsweepstakes\b|\bgiveaway\b)",
    re.IGNORECASE,
)

EXCLUDED_PRODUCT_RE = re.compile(
    r"\b(?:sofa|couch|sectional|mattress|bed\s*frame|dining\s*table|dresser|bookcase|"
    r"refrigerator|washing\s*machine|dryer|dishwasher|range\s*hood|"
    r"t-?shirt|tee|jeans|hoodie|sweater|dress|leggings|socks|underwear|bra|"
    r"sneakers?|loafers?|boots?|sandals?)\b",
    re.IGNORECASE,
)

BAD_IMAGE_RE = re.compile(
    r"(?:pixel|tracking|spacer|1x1|avatar|gravatar|logo|icon|badge|button|"
    r"facebook|twitter|pinterest|instagram|tiktok|youtube|feedburner|"
    r"doubleclick|googlesyndication|amazon-adsystem|s\.w\.org/images/core/emoji|"
    r"/emoji/|\.gif(?:$|\?))",
    re.IGNORECASE,
)

BAD_LINK_NEIGHBORHOOD_RE = re.compile(
    r"(?:related|sponsored|advertisement|also\s+(?:bought|viewed)|customers\s+also|"
    r"carousel|similar|recommended)",
    re.IGNORECASE,
)

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (
        "Tech Accessories",
        (
            "usb", "usb-c", "charger", "charging", "cable", "cord", "power bank",
            "magsafe", "earbud", "earbuds", "headphone", "headphones", "webcam",
            "adapter", "hub", "stand", "mount", "mouse", "keyboard", "airtag",
            "screen protector", "phone case", "dash cam", "smart plug",
        ),
    ),
    (
        "Beauty",
        (
            "lip tint", "lip gloss", "lip mask", "lip balm", "serum", "moisturizer",
            "cleanser", "toner", "sunscreen", "spf", "mascara", "eyeliner",
            "foundation", "concealer", "blush", "makeup", "skincare", "retinol",
            "hyaluronic", "peptide", "eye patch", "eye patches", "hair mask",
            "hair oil", "heat protectant", "perfume", "fragrance", "body mist",
            "nail polish", "cuticle",
        ),
    ),
    (
        "Home & Kitchen",
        (
            "kitchen", "cookware", "pan", "skillet", "pot", "air fryer", "coffee",
            "mug", "tumbler", "water bottle", "storage container", "food storage",
            "organizer", "organization", "pantry", "sink", "cutting board",
            "utensil", "dish", "towel", "bath mat", "shower curtain", "candle",
            "throw blanket", "blanket", "pillow", "sheet", "rug", "lamp",
        ),
    ),
    (
        "Everyday Essentials",
        (
            "shampoo", "conditioner", "body wash", "soap", "hand soap", "deodorant",
            "toothpaste", "toothbrush", "floss", "lotion", "body lotion", "scrub",
            "trash bag", "trash bags", "paper towel", "toilet paper", "tissue",
            "laundry", "detergent", "dish soap", "sanitizer", "disinfectant",
            "wipes", "vitamin", "vitamins", "supplement", "supplements",
            "collagen", "protein shake", "electrolyte", "tea", "snack", "snacks",
            "dog biscuit", "dog treats", "cat food", "cat treats", "pet",
        ),
    ),
]


# ---------------------------------------------------------------------------
# SQLite Cache (deals_cache.db)
# ---------------------------------------------------------------------------

def init_cache(db_path: str = CACHE_DB_PATH) -> sqlite3.Connection:
    parent_dir = os.path.dirname(db_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS url_cache (
                raw_url TEXT PRIMARY KEY,
                resolved_url TEXT,
                asin TEXT,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(url_cache)").fetchall()}
        if "raw_url" not in cols:
            conn.execute("DROP TABLE url_cache")
            conn.execute(
                """
                CREATE TABLE url_cache (
                    raw_url TEXT PRIMARY KEY,
                    resolved_url TEXT,
                    asin TEXT,
                    updated_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
        else:
            if "resolved_url" not in cols:
                conn.execute("ALTER TABLE url_cache ADD COLUMN resolved_url TEXT")
            if "asin" not in cols:
                conn.execute("ALTER TABLE url_cache ADD COLUMN asin TEXT")
            if "updated_at" not in cols:
                conn.execute("ALTER TABLE url_cache ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_deals (
                deal_key TEXT PRIMARY KEY,
                first_seen_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()
    except sqlite3.DatabaseError:
        conn.close()
        if os.path.exists(db_path):
            os.remove(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE url_cache (
                raw_url TEXT PRIMARY KEY,
                resolved_url TEXT,
                asin TEXT,
                updated_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE seen_deals (
                deal_key TEXT PRIMARY KEY,
                first_seen_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()
    return conn


# ---------------------------------------------------------------------------
# URL & ASIN Resolution
# ---------------------------------------------------------------------------

def clean_url_string(raw: str | None) -> str:
    if not raw:
        return ""
    u = html.unescape(raw).strip()
    if u.startswith("//"):
        u = "https:" + u
    return u


def is_amazon_host(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "amazon.com" or host.endswith(".amazon.com")


def should_follow_redirect(url: str) -> bool:
    if not url.startswith(("http://", "https://")) or is_amazon_host(url):
        return False
    low = url.lower()
    return any(hint in low for hint in REDIRECT_HOST_HINTS)


def extract_asin_from_url(url: str) -> str | None:
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    m = ASIN_PATH_RE.search(parsed.path or "")
    if m:
        asin = m.group(1).upper()
        if len(set(asin)) >= 3:
            return asin
    qs = urllib.parse.parse_qs(parsed.query or "")
    for key in ("asin", "ASIN", "pd_rd_i"):
        for val in qs.get(key, []):
            cand = val.strip().upper()
            if re.fullmatch(r"[A-Z0-9]{10}", cand) and len(set(cand)) >= 3:
                return cand
    return None


def decode_wrapped_url(url: str, depth: int = 0) -> str:
    u = clean_url_string(url)
    if not u or depth >= REDIRECT_DECODE_DEPTH:
        return u
    try:
        parsed = urllib.parse.urlparse(u)
    except ValueError:
        return u
    query = urllib.parse.parse_qs(parsed.query or "")
    for param in REDIRECT_PARAM_NAMES:
        for val in query.get(param, []):
            decoded = clean_url_string(urllib.parse.unquote(urllib.parse.unquote(val)))
            if decoded.startswith(("http://", "https://")):
                return decode_wrapped_url(decoded, depth + 1)
    return u


def canonical_amazon_url_from_asin(asin: str | None) -> str | None:
    if not asin:
        return None
    return f"https://www.amazon.com/dp/{asin.upper()}"


def resolve_redirect_and_asin(
    raw_url: str,
    session: requests.Session,
    cache_conn: sqlite3.Connection,
    redirect_budget: list[int],
    deadline_ts: float,
) -> tuple[str | None, str | None]:
    cleaned_raw = clean_url_string(raw_url)
    unwrapped = decode_wrapped_url(cleaned_raw)
    asin = extract_asin_from_url(unwrapped)
    if asin:
        return canonical_amazon_url_from_asin(asin), asin

    try:
        cached = cache_conn.execute(
            "SELECT resolved_url, asin, updated_at FROM url_cache WHERE raw_url = ?",
            (cleaned_raw,),
        ).fetchone()
        # Cache hit only counts when it holds a REAL resolution and is fresh.
        # Never serve stale negative results: a transient timeout must not
        # permanently blacklist a URL (previous behavior poisoned the cache).
        if (cached is not None and cached[0]
                and (int(time.time()) - (cached[2] or 0)) < CACHE_TTL_SECONDS):
            return cached[0], cached[1]
    except sqlite3.Error:
        pass

    resolved_asin: str | None = None
    if (
        time.monotonic() < deadline_ts
        and redirect_budget[0] > 0
        and should_follow_redirect(unwrapped)
    ):
        redirect_budget[0] -= 1
        try:
            resp = session.get(
                unwrapped,
                timeout=REQUEST_TIMEOUT_SEC,
                allow_redirects=True,
                stream=True,
            )
            final_url = resp.url or unwrapped
            resp.close()
            unwrapped_final = decode_wrapped_url(final_url)
            resolved_asin = extract_asin_from_url(unwrapped_final)
        except Exception:
            resolved_asin = None

    canon_url = canonical_amazon_url_from_asin(resolved_asin)
    # Only successful resolutions are cached. Failed lookups are retried
    # on the next run instead of being frozen into the DB as NULLs.
    if canon_url and resolved_asin:
        try:
            cache_conn.execute(
                """
                INSERT OR REPLACE INTO url_cache (raw_url, resolved_url, asin, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (cleaned_raw, canon_url, resolved_asin, int(time.time())),
            )
            cache_conn.commit()
        except sqlite3.Error:
            pass
    return canon_url, resolved_asin


class BudgetedPageFetcher:
    def __init__(
        self,
        session: requests.Session,
        deadline_ts: float,
        max_fetches: int = MAX_PAGE_FETCHES_PER_FEED,
    ):
        self.session = session
        self.deadline_ts = deadline_ts
        self.max_fetches = max_fetches
        self.count = 0

    def fetch_html(self, url: str) -> str:
        u = clean_url_string(url)
        if (
            not u.startswith(("http://", "https://"))
            or self.count >= self.max_fetches
            or time.monotonic() >= self.deadline_ts
        ):
            return ""
        try:
            resp = self.session.get(u, timeout=REQUEST_TIMEOUT_SEC, stream=True)
            if not resp.ok:
                resp.close()
                return ""
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in content_type and "xml" not in content_type:
                resp.close()
                return ""
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk or time.monotonic() >= self.deadline_ts:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_HTML_BYTES:
                    break
            resp.close()
            self.count += 1
            if PAGE_FETCH_DELAY_SEC > 0 and time.monotonic() < self.deadline_ts:
                time.sleep(PAGE_FETCH_DELAY_SEC)
            return b"".join(chunks).decode("utf-8", errors="replace")
        except Exception:
            return ""


def _in_bad_link_neighborhood(a_tag) -> bool:
    """True when the link sits in a 'related/sponsored' block. Two signals:
    1) class/id/aria-label of the enclosing block(s) — 'sponsored', 'carousel'...
    2) label text immediately preceding the link — 'Customers also viewed:'...
    (The old check scanned the whole parent text, so one sponsored item in a
    shared container poisoned every link in it.)"""
    for anc in list(a_tag.parents)[:3]:
        if anc.name in ("body", "html", "[document]"):
            break
        blob = " ".join(str(anc.get(k) or "") for k in ("class", "id", "aria-label"))
        if BAD_LINK_NEIGHBORHOOD_RE.search(blob):
            return True
    prev_parts: list[str] = []
    sib = a_tag.previous_sibling
    steps = 0
    while sib is not None and steps < 4:
        if getattr(sib, "name", None) == "a":
            break  # local context ends at the previous link
        if isinstance(sib, str):
            prev_parts.append(sib)
        elif getattr(sib, "get_text", None):
            prev_parts.append(sib.get_text(" ", strip=True))
        sib = sib.previous_sibling
        steps += 1
    return bool(BAD_LINK_NEIGHBORHOOD_RE.search(" ".join(prev_parts)))


def find_amazon_links_in_html(html_str: str, title: str) -> list[str]:
    if not html_str:
        return []
    title_words = {w for w in re.findall(r"[a-z0-9]{3,}", (title or "").lower())}
    soup = BeautifulSoup(html_str, "html.parser")
    candidates: list[tuple[int, int, str]] = []

    for idx, a_tag in enumerate(soup.find_all("a", href=True)):
        href = clean_url_string(a_tag.get("href"))
        if not href:
            continue
        if _in_bad_link_neighborhood(a_tag):
            continue
        unwrapped = decode_wrapped_url(href)
        asin = extract_asin_from_url(unwrapped)
        if not asin:
            continue
        anchor_text = a_tag.get_text(" ", strip=True).lower()
        anchor_words = set(re.findall(r"[a-z0-9]{3,}", anchor_text))
        overlap = len(title_words & anchor_words)
        candidates.append((overlap, -idx, f"https://www.amazon.com/dp/{asin}"))

    candidates.sort(reverse=True)
    seen: set[str] = set()
    ordered: list[str] = []
    for _, _, canon in candidates:
        if canon not in seen:
            seen.add(canon)
            ordered.append(canon)
    return ordered


# ---------------------------------------------------------------------------
# Image, Price, Promo Code & Category Extraction
# ---------------------------------------------------------------------------

def is_valid_image_url(url: str | None) -> bool:
    u = clean_url_string(url)
    if not u.startswith(("http://", "https://")):
        return False
    if BAD_IMAGE_RE.search(u):
        return False
    return True


def extract_image_url(entry: Any, html_blob: str, asin: str | None) -> str | None:
    for media_key in ("media_content", "media_thumbnail", "enclosures"):
        items = entry.get(media_key) or []
        if isinstance(items, list):
            for m in items:
                candidate = clean_url_string(m.get("url") or m.get("href"))
                if is_valid_image_url(candidate):
                    return candidate

    if html_blob:
        soup = BeautifulSoup(html_blob, "html.parser")
        for img in soup.find_all("img"):
            w_attr = (img.get("width") or "").strip()
            h_attr = (img.get("height") or "").strip()
            if w_attr in {"1", "16", "24", "32"} or h_attr in {"1", "16", "24", "32"}:
                continue
            for attr in ("data-lazy-src", "data-src", "src"):
                src = clean_url_string(img.get(attr))
                if is_valid_image_url(src):
                    return src

    if asin:
        return f"https://images-na.ssl-images-amazon.com/images/P/{asin}.01._SL500_.jpg"

    return None


def _parse_float_price(raw: str) -> float | None:
    try:
        val = float(raw.replace(",", "").strip())
    except (ValueError, TypeError):
        return None
    if 0.50 <= val <= 5000.0:
        return round(val, 2)
    return None


def extract_prices_and_discount(title: str, clean_text: str) -> tuple[float | None, float | None, float | None]:
    combined = f"{title} — {clean_text}"

    was_vals: list[float] = []
    for m in WAS_PRICE_RE.finditer(combined):
        p = _parse_float_price(m.group(1))
        if p is not None:
            was_vals.append(p)

    now_vals: list[float] = []
    for m in NOW_PRICE_RE.finditer(combined):
        p = _parse_float_price(m.group(1))
        if p is not None:
            now_vals.append(p)

    all_dollars: list[float] = []
    for m in DOLLAR_PRICE_RE.finditer(title):
        p = _parse_float_price(m.group(1))
        if p is not None:
            all_dollars.append(p)
    if not all_dollars:
        for m in DOLLAR_PRICE_RE.finditer(clean_text[:400]):
            p = _parse_float_price(m.group(1))
            if p is not None:
                all_dollars.append(p)

    now_price: float | None = None
    if now_vals:
        now_price = min(now_vals)
    elif all_dollars:
        now_price = min(all_dollars)

    was_price: float | None = None
    if was_vals:
        higher_was = [w for w in was_vals if now_price is None or w > now_price * 1.05]
        if higher_was:
            was_price = max(higher_was)
    elif len(all_dollars) >= 2 and now_price is not None:
        higher_others = [d for d in all_dollars if d > now_price * 1.15]
        if higher_others:
            was_price = max(higher_others)

    discount_pct: float | None = None
    if now_price is not None and was_price is not None and was_price > now_price:
        ratio_off = ((was_price - now_price) / was_price) * 100.0
        if 5.0 <= ratio_off <= 92.0:
            discount_pct = round(ratio_off, 1)

    pct_matches = [
        float(m.group(1))
        for m in PCT_OFF_RE.finditer(combined)
        if 10.0 <= float(m.group(1)) <= 92.0
    ]
    if discount_pct is None and pct_matches:
        discount_pct = max(pct_matches)
    elif discount_pct is not None and pct_matches:
        stated = max(pct_matches)
        if abs(discount_pct - stated) > 25.0:
            discount_pct = stated

    return was_price, now_price, discount_pct


def extract_promo_code(title: str, clean_text: str) -> str | None:
    title_words = {w.lower() for w in re.findall(r"[A-Za-z]+", title or "")}
    for source_str in (title, clean_text[:600]):
        for m in PROMO_CUE_RE.finditer(source_str or ""):
            candidate = m.group(1).strip().strip(".,!?;:()[]\"'")
            upper = candidate.upper()
            if len(upper) < 4 or len(upper) > 15:
                continue
            if upper in FALSE_CODE_WORDS:
                continue
            if upper.isdigit() or re.fullmatch(r"(19|20)\d\d", upper):
                continue
            if not any(ch.isalpha() for ch in upper):
                continue
            if upper.isalpha() and upper.lower() in title_words and not candidate.isupper():
                continue
            return upper
    return None


def classify_category(title: str, clean_text: str) -> str | None:
    t_low = (title or "").lower()
    txt_low = (clean_text or "").lower()

    if EXCLUDED_PRODUCT_RE.search(t_low):
        return None

    # Title matches use the same CATEGORY_KEYWORDS order as text matches,
    # so the same deal classifies identically regardless of where the keyword lands.
    for cat_name, kws in CATEGORY_KEYWORDS:
        if any(kw in t_low for kw in kws):
            return cat_name

    for cat_name, kws in CATEGORY_KEYWORDS:
        if any(kw in txt_low[:300] for kw in kws):
            return cat_name

    return None


# ---------------------------------------------------------------------------
# Deduplication, Scoring & Normalization
# ---------------------------------------------------------------------------

def normalize_title_for_dedup(title: str) -> str:
    t = (title or "").lower()
    # strip trailing source-site attribution ("- amazon.com", "at amazon") so it
    # can't inflate token distance between two titles for the same product
    t = re.sub(r"\s*(?:[-–—|]\s*)?(?:at\s+)?amazon(?:\.?\s*com)?\.?\s*$", " ", t)
    t = re.sub(r"\$\s*[0-9]+(?:\.[0-9]+)?", " ", t)
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def extract_pack_numbers(title: str) -> set[str]:
    return set(re.findall(r"\b\d+\b", normalize_title_for_dedup(title)))


def is_near_duplicate(title_a: str, title_b: str) -> bool:
    if extract_pack_numbers(title_a) != extract_pack_numbers(title_b):
        return False
    tokens_a = {tok for tok in normalize_title_for_dedup(title_a).split() if len(tok) > 2}
    tokens_b = {tok for tok in normalize_title_for_dedup(title_b).split() if len(tok) > 2}
    if not tokens_a or not tokens_b:
        return False
    return (len(tokens_a & tokens_b) / len(tokens_a | tokens_b)) >= 0.75


def compute_deal_score(
    priority: int,
    discount_pct: float | None,
    promo_code: str | None,
    now_price: float | None,
    has_image: bool,
    published_ts: int,
    now_ts: int,
) -> float:
    score = float(priority) * 4.0
    if discount_pct is not None:
        score += min(discount_pct, 80.0) * 0.6
    if promo_code:
        score += 15.0
    if now_price is not None and now_price <= 25.0:
        score += 6.0
    if has_image:
        score += 4.0
    age_hours = max(0.0, (now_ts - published_ts) / 3600.0)
    score -= min(age_hours * 0.35, 15.0)
    return round(score, 1)


def parse_published_timestamp(entry: Any, fallback_ts: int) -> tuple[int, str]:
    parsed_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_struct:
        try:
            dt = datetime(*parsed_struct[:6], tzinfo=timezone.utc)
            return int(dt.timestamp()), dt.isoformat()
        except Exception:
            pass
    dt = datetime.fromtimestamp(fallback_ts, tz=timezone.utc)
    return fallback_ts, dt.isoformat()


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------

def run_pipeline() -> dict[str, Any]:
    now_ts = int(time.time())
    deadline_ts = time.monotonic() + MAX_PIPELINE_RUNTIME_SEC
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
    cache_conn = init_cache(CACHE_DB_PATH)

    raw_candidates: list[dict[str, Any]] = []

    for feed_cfg in RSS_FEEDS:
        if time.monotonic() >= deadline_ts:
            print("[INFO] Reached runtime budget; finishing with collected deals.")
            break

        feed_name = feed_cfg["name"]
        feed_url = feed_cfg["url"]
        priority = int(feed_cfg.get("priority", 5))
        fetcher = BudgetedPageFetcher(session, deadline_ts=deadline_ts, max_fetches=MAX_PAGE_FETCHES_PER_FEED)
        redirect_budget = [MAX_REDIRECT_LOOKUPS_PER_FEED]
        feed_matched = 0

        try:
            resp = session.get(feed_url, timeout=REQUEST_TIMEOUT_SEC)
            resp.raise_for_status()
            parsed_feed = feedparser.parse(resp.content)
        except Exception as exc:
            print(f"[WARN] Feed fetch failed for {feed_name}: {exc}")
            continue

        for entry in parsed_feed.entries or []:
            if time.monotonic() >= deadline_ts:
                break
            try:
                raw_title = re.sub(r"\s+", " ", html.unescape(entry.get("title") or "")).strip()
                source_url = clean_url_string(entry.get("link"))
                if not raw_title or not source_url:
                    continue

                if NON_DEAL_EDITORIAL_RE.search(raw_title):
                    continue

                html_parts: list[str] = []
                if entry.get("summary"):
                    html_parts.append(str(entry["summary"]))
                for c in entry.get("content") or []:
                    if isinstance(c, dict) and c.get("value"):
                        html_parts.append(str(c["value"]))
                html_blob = "\n".join(html_parts)

                soup = BeautifulSoup(html_blob, "html.parser")
                clean_text = re.sub(r"\s+", " ", html.unescape(soup.get_text(" ", strip=True))).strip()
                combined_text = f"{raw_title} {clean_text}"

                amazon_url: str | None = None
                asin: str | None = None

                entry_links: list[str] = []
                for a_tag in soup.find_all("a", href=True):
                    entry_links.append(clean_url_string(a_tag.get("href")))
                for l_obj in entry.get("links") or []:
                    if isinstance(l_obj, dict) and l_obj.get("href"):
                        entry_links.append(clean_url_string(l_obj.get("href")))

                for href in entry_links:
                    if not href:
                        continue
                    cand_url, cand_asin = resolve_redirect_and_asin(
                        href, session, cache_conn, redirect_budget, deadline_ts
                    )
                    if cand_asin:
                        amazon_url = cand_url
                        asin = cand_asin
                        break

                if not asin and FETCH_SOURCE_PAGES:
                    page_html = fetcher.fetch_html(source_url)
                    if page_html:
                        for p_url in find_amazon_links_in_html(page_html, raw_title):
                            cand_url, cand_asin = resolve_redirect_and_asin(
                                p_url, session, cache_conn, redirect_budget, deadline_ts
                            )
                            if cand_asin:
                                amazon_url = cand_url
                                asin = cand_asin
                                break

                if not asin:
                    # Hard gate: this pipeline only publishes deals resolved to an
                    # Amazon product page. Previously, entries that merely MENTIONED
                    # "Amazon" while linking elsewhere (Walmart, Target...) passed all
                    # gates and were exported with canonical_amazon_url: null.
                    continue

                was_price, now_price, discount_pct = extract_prices_and_discount(raw_title, clean_text)

                if now_price is None or now_price > MAX_PRICE_USD:
                    continue
                if discount_pct is None or discount_pct < MIN_DISCOUNT_PCT:
                    continue

                promo_code = extract_promo_code(raw_title, clean_text)
                category = classify_category(raw_title, clean_text)
                if not category:
                    continue

                image_url = extract_image_url(entry, html_blob, asin)
                pub_ts, pub_iso = parse_published_timestamp(entry, now_ts)

                deal_key = f"asin:{asin}" if asin else "title:" + hashlib.md5(
                    normalize_title_for_dedup(raw_title).encode("utf-8")
                ).hexdigest()[:16]

                score = compute_deal_score(
                    priority=priority,
                    discount_pct=discount_pct,
                    promo_code=promo_code,
                    now_price=now_price,
                    has_image=bool(image_url),
                    published_ts=pub_ts,
                    now_ts=now_ts,
                )

                raw_candidates.append(
                    {
                        "deal_key": deal_key,
                        "asin": asin,
                        "title": raw_title,
                        "category": category,
                        "source_feed": feed_name,
                        "source_url": source_url,
                        "canonical_amazon_url": amazon_url,
                        "image_url": image_url,
                        "promo_code": promo_code,
                        "was_price": was_price,
                        "now_price": now_price,
                        "discount_pct": discount_pct,
                        "published_at": pub_iso,
                        "_published_ts": pub_ts,
                        "deal_score": score,
                    }
                )
                feed_matched += 1
            except Exception as item_exc:
                print(f"[WARN] Skipping malformed entry in {feed_name}: {item_exc}")
                continue

        print(
            f"[INFO] {feed_name}: {feed_matched} matching deals "
            f"({fetcher.count} page fetches, {MAX_REDIRECT_LOOKUPS_PER_FEED - redirect_budget[0]} redirects)"
        )

    raw_candidates.sort(key=lambda x: (x["deal_score"], x["_published_ts"]), reverse=True)

    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for item in raw_candidates:
        dk = item["deal_key"]
        if dk in seen_keys:
            continue
        if any(is_near_duplicate(item["title"], existing["title"]) for existing in deduped):
            continue
        seen_keys.add(dk)
        cleaned = {k: v for k, v in item.items() if not k.startswith("_")}
        deduped.append(cleaned)
        if len(deduped) >= MAX_DEALS_OUTPUT:
            break

    cache_conn.close()
    session.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(deduped),
        "deals": deduped,
    }

    out_dir = os.path.dirname(JSON_OUTPUT_PATH)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(JSON_OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(f"[DONE] Wrote {len(deduped)} deals to {JSON_OUTPUT_PATH}")
    return payload


if __name__ == "__main__":
    run_pipeline()
