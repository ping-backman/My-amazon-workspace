from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from bs4 import BeautifulSoup
import feedparser
import requests

FEED_URLS = [
    "https://hip2save.com/feed/",
    "https://www.freestufffinder.com/feed/",
    "https://thefreebieguy.com/feed/",
    "https://fabulesslyfrugal.com/deals/feed/",
    "https://moneysavingmom.com/feed/",
    "https://passionatepennypincher.com/feed/",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

ASIN_RE = re.compile(
    r"(?:%2F|/)+(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)(?:%2F|/)([A-Z0-9]{10})(?:[/?&#%]|$)",
    re.IGNORECASE,
)
URL_IN_HTML_RE = re.compile(r"""https?://[^\s"'<>()]+""", re.IGNORECASE)

EXPIRED_RE = re.compile(
    r"\b(?:"
    r"expired|sold\s*out|out\s*of\s*stock|no\s*longer\s*available|"
    r"deal\s*ended|offer\s*ended|price\s*(?:went|jumped|back)\s*up|"
    r"code\s*(?:expired|dead|stopped\s*working)|missed\s*(?:it|this\s*deal)"
    r")\b",
    re.IGNORECASE,
)

EXCLUDE_RE = re.compile(
    r"\b(?:"
    r"shirt|t-?shirt|tee|hoodie|sweatshirt|sweater|cardigan|pullover|jeans|"
    r"leggings|joggers|sweatpants|shorts|skirt|dress|romper|jumpsuit|blouse|"
    r"jacket|coat|blazer|suit|underwear|bra|bralette|boxers|briefs|pajamas|"
    r"socks|apparel|clothing|outfit|"
    r"sectional|sofa|loveseat|recliner|mattress|bed\s*frame|headboard|"
    r"wardrobe|dresser|bookshelf|bookcase|dining\s*table|patio\s*set|gazebos?|pergola|"
    r"refrigerator|fridge|freezer|washing\s*machine|washer|clothes\s*dryer|dish\s*dryer|"
    r"range\s*hood|wine\s*cooler|chest\s*freezer|mini\s*fridge|"
    r"gift\s*card|e-?gift|alcohol|beer|wine|liquor|prescription|"
    r"treadmill|elliptical|rowing\s*machine|weight\s*bench|power\s*rack"
    r")\b",
    re.IGNORECASE,
)

CATEGORY_PATTERNS: dict[str, re.Pattern[str]] = {
    "Home & Kitchen": re.compile(
        r"\b(?:"
        r"air\s*fryer|coffee\s*maker|espresso|kettle|blender|toaster|mixer|"
        r"cookware|pot\s*set|pan\s*set|skillet|cutting\s*board|knife\s*set|utensil|"
        r"food\s*storage|glass\s*container|spice\s*rack|dish\s*rack|sink\s*caddy|"
        r"vacuum|cordless\s*vacuum|robot\s*vacuum|steam\s*mop|carpet\s*cleaner|"
        r"bedding|sheet\s*set|duvet|comforter|pillow|mattress\s*topper|blanket|throw|"
        r"towel\s*set|bath\s*mat|curtain|blackout|rug|organizer|storage\s*bin|"
        r"closet\s*organizer|shoe\s*rack|hanger|lamp|led\s*strip|humidifier|air\s*purifier"
        r")\b",
        re.IGNORECASE,
    ),
    "Everyday Essentials": re.compile(
        r"\b(?:"
        r"laundry\s*detergent|detergent\s*pods|fabric\s*softener|dryer\s*sheets|"
        r"dish\s*soap|dishwasher\s*pods|paper\s*towels|toilet\s*paper|bath\s*tissue|"
        r"trash\s*bags|garbage\s*bags|cling\s*wrap|foil|ziploc|food\s*bags|"
        r"disinfectant|clorox|lysol|all-purpose\s*cleaner|surface\s*cleaner|hand\s*soap|"
        r"diapers|baby\s*wipes|pull-ups|formula|pacifier|bottle\s*brush|"
        r"protein\s*bars|snack\s*pack|granola|electrolytes|coffee\s*pods|k-cups|tea\s*bags|"
        r"subscribe\s*(?:&|and)\s*save|clip\s*(?:the\s*)?\d+%\s*coupon"
        r")\b",
        re.IGNORECASE,
    ),
    "Beauty": re.compile(
        r"\b(?:"
        r"skincare|skin\s*care|moisturizer|cleanser|face\s*wash|micellar|toner|"
        r"serum|retinol|hyaluronic|niacinamide|vitamin\s*c\s*serum|sunscreen|spf|"
        r"lip\s*balm|lip\s*gloss|lip\s*oil|mascara|eyeliner|blush|concealer|foundation|"
        r"shampoo|conditioner|hair\s*mask|hair\s*oil|leave-in|heat\s*protectant|"
        r"hair\s*dryer|blow\s*dryer|flat\s*iron|curling\s*iron|hot\s*air\s*brush|hair\s*wand|"
        r"electric\s*toothbrush|water\s*flosser|teeth\s*whitening|razor|epilator|gua\s*sha|jade\s*roller"
        r")\b",
        re.IGNORECASE,
    ),
    "Tech Accessories": re.compile(
        r"\b(?:"
        r"usb-?c|usb\s*cable|charging\s*cable|lightning\s*cable|braided\s*cable|"
        r"wall\s*charger|gan\s*charger|charging\s*station|wireless\s*charger|magsafe|"
        r"power\s*bank|portable\s*charger|battery\s*pack|"
        r"earbuds|wireless\s*earbuds|headphones|over-ear|bluetooth\s*speaker|soundbar|"
        r"phone\s*case|screen\s*protector|camera\s*lens\s*protector|pop\s*socket|car\s*mount|"
        r"smart\s*plug|wifi\s*plug|surge\s*protector|power\s*strip|extension\s*cord|"
        r"webcam|ring\s*light|tripod|desk\s*mat|laptop\s*stand|monitor\s*arm|airtag\s*holder|dash\s*cam"
        r")\b",
        re.IGNORECASE,
    ),
}

PCT_OFF_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%\s*(?:off|\+|savings|discount)?", re.IGNORECASE)
DOLLAR_PRICE_RE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")
PROMO_CODE_RE = re.compile(
    r"(?:promo\s*code|coupon\s*code|code)\s*[:\-]?\s*([A-Z0-9]{4,20})",
    re.IGNORECASE,
)

BAD_IMAGE_RE = re.compile(
    r"(?:pixel|tracking|spacer|1x1|avatar|gravatar|logo|icon|badge|button|"
    r"facebook|twitter|pinterest|instagram|tiktok|youtube|feedburner|"
    r"doubleclick|googlesyndication|amazon-adsystem)",
    re.IGNORECASE,
)

PROMO_NOISE_RE = re.compile(
    r"\b(?:"
    r"amazon|deal|deals|promo\s*code|coupon\s*code|code|clip\s*coupon|"
    r"subscribe\s*(?:&|and)\s*save|lightning\s*deal|reg\.?|regular|was|now|"
    r"only|just|save|off|free\s*shipping|prime"
    r")\b",
    re.IGNORECASE,
)
PRICE_OR_PCT_RE = re.compile(r"(?:\$\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d+)?\s*%)", re.IGNORECASE)
NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")

D1_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS amazon_deals (
    deal_key TEXT PRIMARY KEY,
    asin TEXT,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    source_feed TEXT,
    source_url TEXT,
    canonical_amazon_url TEXT,
    image_url TEXT,
    promo_code TEXT,
    was_price REAL,
    now_price REAL,
    discount_pct REAL,
    deal_score REAL,
    published_at TEXT,
    updated_at TEXT NOT NULL
);
"""

D1_UPSERT_SQL = """
INSERT INTO amazon_deals (
    deal_key, asin, title, category, source_feed, source_url,
    canonical_amazon_url, image_url, promo_code, was_price,
    now_price, discount_pct, deal_score, published_at, updated_at
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(deal_key) DO UPDATE SET
    asin = COALESCE(excluded.asin, amazon_deals.asin),
    image_url = COALESCE(excluded.image_url, amazon_deals.image_url),
    promo_code = excluded.promo_code,
    was_price = COALESCE(excluded.was_price, amazon_deals.was_price),
    now_price = excluded.now_price,
    discount_pct = COALESCE(excluded.discount_pct, amazon_deals.discount_pct),
    deal_score = excluded.deal_score,
    updated_at = excluded.updated_at
WHERE
    excluded.now_price IS NOT amazon_deals.now_price
    OR excluded.promo_code IS NOT amazon_deals.promo_code
    OR excluded.discount_pct IS NOT amazon_deals.discount_pct
    OR (amazon_deals.image_url IS NULL AND excluded.image_url IS NOT NULL);
"""


def init_sqlite_cache(db_path: str | Path = "deals_cache.db") -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS url_cache (
                raw_url TEXT PRIMARY KEY,
                canonical_url TEXT,
                asin TEXT,
                resolved_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_deals (
                dedup_key TEXT PRIMARY KEY,
                asin TEXT,
                promo_code TEXT,
                discount_pct REAL,
                now_price REAL,
                title TEXT,
                source_url TEXT,
                first_seen_at TEXT NOT NULL
            )
            """
        )
    return conn


def extract_asin_from_url(url: str) -> str | None:
    match = ASIN_RE.search(unquote(url))
    return match.group(1).upper() if match else None


def normalize_title(title: str) -> str:
    cleaned = PRICE_OR_PCT_RE.sub(" ", title.lower())
    cleaned = PROMO_NOISE_RE.sub(" ", cleaned)
    cleaned = NON_ALNUM_RE.sub(" ", cleaned)
    tokens = cleaned.split()
    return " ".join(sorted(set(tokens)))


def is_similar_title(norm_a: str, norm_b: str, threshold: float = 0.84) -> bool:
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    return SequenceMatcher(None, norm_a, norm_b).ratio() >= threshold


def build_deal_key(asin: str | None, canonical_url: str | None, norm_title: str) -> str:
    if asin:
        return f"asin:{asin}"
    seed = canonical_url or norm_title
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]
    return f"deal:{digest}"


def resolve_amazon_url(
    candidate_urls: list[str],
    session: requests.Session,
    cache_conn: sqlite3.Connection,
    timeout: float = 5.0,
) -> tuple[str | None, str | None]:
    now_iso = datetime.now(timezone.utc).isoformat()

    for raw_url in candidate_urls:
        url = raw_url.strip().rstrip('.,;"\'')
        if not url:
            continue

        row = cache_conn.execute(
            "SELECT canonical_url, asin FROM url_cache WHERE raw_url = ?",
            (url,),
        ).fetchone()
        if row is not None:
            if row["canonical_url"] or row["asin"]:
                return row["canonical_url"], row["asin"]
            continue

        asin = extract_asin_from_url(url)
        parsed = urlparse(url)
        if "amazon.com" in parsed.netloc.lower() and asin:
            canonical = f"https://www.amazon.com/dp/{asin}"
            with cache_conn:
                cache_conn.execute(
                    """
                    INSERT INTO url_cache (raw_url, canonical_url, asin, resolved_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(raw_url) DO UPDATE SET
                        canonical_url = excluded.canonical_url,
                        asin = excluded.asin,
                        resolved_at = excluded.resolved_at
                    """,
                    (url, canonical, asin, now_iso),
                )
            return canonical, asin

        final_url = url
        try:
            resp = session.head(url, headers=HEADERS, allow_redirects=True, timeout=timeout)
            if resp.status_code in (403, 405):
                resp = session.get(
                    url, headers=HEADERS, allow_redirects=True, timeout=timeout, stream=True
                )
                resp.close()
            final_url = resp.url or url
        except requests.RequestException:
            with cache_conn:
                cache_conn.execute(
                    "INSERT OR REPLACE INTO url_cache (raw_url, canonical_url, asin, resolved_at) VALUES (?, NULL, NULL, ?)",
                    (url, now_iso),
                )
            continue

        final_asin = extract_asin_from_url(final_url)
        final_host = urlparse(final_url).netloc.lower()
        if "amazon.com" in final_host:
            canonical = (
                f"https://www.amazon.com/dp/{final_asin}"
                if final_asin
                else final_url.split("?")[0]
            )
            with cache_conn:
                cache_conn.execute(
                    """
                    INSERT INTO url_cache (raw_url, canonical_url, asin, resolved_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(raw_url) DO UPDATE SET
                        canonical_url = excluded.canonical_url,
                        asin = excluded.asin,
                        resolved_at = excluded.resolved_at
                    """,
                    (url, canonical, final_asin, now_iso),
                )
            return canonical, final_asin

        with cache_conn:
            cache_conn.execute(
                "INSERT OR REPLACE INTO url_cache (raw_url, canonical_url, asin, resolved_at) VALUES (?, NULL, NULL, ?)",
                (url, now_iso),
            )

    return None, None


def _is_valid_image_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    return not BAD_IMAGE_RE.search(url)


def extract_deal_image(
    entry: Any,
    raw_html: str,
    source_url: str = "",
    session: requests.Session | None = None,
    fetch_page_fallback: bool = True,
) -> str | None:
    for attr in ("media_thumbnail", "media_content"):
        for item in getattr(entry, attr, None) or []:
            url = (item.get("url") or "").strip()
            if _is_valid_image_url(url):
                return url

    for enc in getattr(entry, "enclosures", None) or []:
        enc_type = (enc.get("type") or "").lower()
        url = (enc.get("href") or enc.get("url") or "").strip()
        if (
            "image" in enc_type or url.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        ) and _is_valid_image_url(url):
            return url

    if raw_html:
        soup = BeautifulSoup(raw_html, "html.parser")
        for img in soup.find_all("img"):
            for prop in ("data-lazy-src", "data-src", "data-orig-file", "src"):
                candidate = (img.get(prop) or "").strip()
                if candidate.startswith("//"):
                    candidate = "https:" + candidate
                if _is_valid_image_url(candidate):
                    return candidate

    if fetch_page_fallback and source_url and session is not None:
        try:
            resp = session.get(source_url, headers=HEADERS, timeout=5.0)
            if resp.ok and resp.text:
                page_soup = BeautifulSoup(resp.text, "html.parser")
                og_img = page_soup.find("meta", attrs={"property": "og:image"})
                if og_img and og_img.get("content"):
                    og_url = urljoin(source_url, str(og_img["content"]).strip())
                    if _is_valid_image_url(og_url):
                        return og_url
        except requests.RequestException:
            pass

    return None


def strip_html_and_links(raw_html: str) -> tuple[str, list[str]]:
    if not raw_html:
        return "", []
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()

    links: list[str] = []
    for a_tag in soup.find_all("a", href=True):
        href = str(a_tag["href"]).strip()
        if href.startswith(("http://", "https://")):
            links.append(href)

    text = re.sub(r"\s+", " ", soup.get_text(separator=" ", strip=True)).strip()
    extra_urls = URL_IN_HTML_RE.findall(raw_html)

    seen: set[str] = set()
    ordered_links: list[str] = []
    for u in links + extra_urls:
        clean_u = u.rstrip('.,;"\'')
        if clean_u not in seen:
            seen.add(clean_u)
            ordered_links.append(clean_u)

    return text, ordered_links


def score_deal(deal: dict[str, Any]) -> float:
    score = 0.0
    discount_pct = deal.get("discount_pct")
    now_price = deal.get("now_price")

    if isinstance(discount_pct, (int, float)):
        if discount_pct >= 50:
            score += 35.0
        elif discount_pct >= 30:
            score += 25.0
        elif discount_pct >= 20:
            score += 12.0

    if isinstance(now_price, (int, float)):
        if 8.0 <= now_price <= 40.0:
            score += 20.0
        elif 0.50 <= now_price < 8.0 or 40.0 < now_price <= 75.0:
            score += 10.0
        elif now_price > 150.0:
            score -= 10.0

    if deal.get("promo_code"):
        score += 15.0
    if deal.get("asin"):
        score += 15.0
    if deal.get("image_url"):
        score += 10.0

    category_weights = {
        "Home & Kitchen": 8.0,
        "Everyday Essentials": 7.0,
        "Beauty": 6.0,
        "Tech Accessories": 5.0,
    }
    score += category_weights.get(str(deal.get("category", "")), 0.0)
    return round(score, 2)


def export_deals_json(deals: list[dict[str, Any]], output_path: str | Path = "deals.json") -> Path:
    path = Path(output_path)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(deals),
        "deals": deals,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def sync_deals_to_d1(
    deals: list[dict[str, Any]],
    account_id: str | None = None,
    database_id: str | None = None,
    api_token: str | None = None,
    batch_size: int = 25,
) -> int:
    acct = account_id or os.getenv("CF_ACCOUNT_ID", "").strip()
    db_id = database_id or os.getenv("CF_D1_DATABASE_ID", "").strip()
    token = api_token or os.getenv("CF_API_TOKEN", "").strip()

    if not (acct and db_id and token):
        print("[INFO] Cloudflare D1 credentials not set; skipping D1 sync.")
        return 0

    endpoint = f"https://api.cloudflare.com/client/v4/accounts/{acct}/d1/database/{db_id}/query"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    now_iso = datetime.now(timezone.utc).isoformat()

    # Ensure table exists
    schema_resp = requests.post(
        endpoint,
        headers=headers,
        json={"sql": D1_SCHEMA_SQL, "params": []},
        timeout=15.0,
    )
    schema_resp.raise_for_status()

    statements: list[dict[str, Any]] = []
    for d in deals:
        params = [
            d["deal_key"],
            d.get("asin"),
            d["title"],
            d["category"],
            d.get("source_feed"),
            d.get("source_url"),
            d.get("canonical_amazon_url"),
            d.get("image_url"),
            d.get("promo_code"),
            d.get("was_price"),
            d.get("now_price"),
            d.get("discount_pct"),
            d.get("deal_score"),
            d.get("published_at"),
            now_iso,
        ]
        statements.append({"sql": D1_UPSERT_SQL, "params": params})

    synced_batches = 0
    for i in range(0, len(statements), batch_size):
        chunk = statements[i : i + batch_size]
        resp = requests.post(endpoint, headers=headers, json=chunk, timeout=20.0)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success", False):
            raise RuntimeError(f"D1 batch failed: {data.get('errors')}")
        synced_batches += 1

    return synced_batches


def run_pipeline(
    feed_urls: list[str] = FEED_URLS,
    db_path: str | Path = "deals_cache.db",
    json_output: str | Path = "deals.json",
    min_discount_pct: float = 20.0,
) -> list[dict[str, Any]]:
    cache_conn = init_sqlite_cache(db_path)
    collected: list[dict[str, Any]] = []
    seen_in_run_keys: set[str] = set()
    seen_in_run_titles: list[str] = []

    try:
        with requests.Session() as session:
            for url in feed_urls:
                parsed = feedparser.parse(url)
                feed_title = getattr(parsed.feed, "title", url)

                for entry in getattr(parsed, "entries", []):
                    raw_html = ""
                    if getattr(entry, "content", None):
                        raw_html = "\n".join(
                            c.get("value", "") for c in entry.content if c.get("value")
                        )
                    else:
                        raw_html = getattr(entry, "summary", "") or getattr(
                            entry, "description", ""
                        )

                    clean_title = BeautifulSoup(
                        getattr(entry, "title", "") or "", "html.parser"
                    ).get_text(" ", strip=True)
                    if not clean_title:
                        continue

                    body_text, links = strip_html_and_links(raw_html)
                    combined = f"{clean_title}\n{body_text}".strip()

                    if EXPIRED_RE.search(combined) or EXCLUDE_RE.search(combined):
                        continue

                    matched_category = None
                    for category, pattern in CATEGORY_PATTERNS.items():
                        if pattern.search(combined):
                            matched_category = category
                            break
                    if not matched_category:
                        continue

                    prices = [
                        float(p)
                        for p in DOLLAR_PRICE_RE.findall(combined)
                        if 0.50 <= float(p) <= 2000.0
                    ]
                    was_price = max(prices) if len(prices) >= 2 else None
                    now_price = (
                        min(prices)
                        if len(prices) >= 2
                        else (prices[0] if len(prices) == 1 else None)
                    )

                    pct_values = [float(x) for x in PCT_OFF_RE.findall(combined)]
                    discount_pct = max(pct_values) if pct_values else None
                    if was_price and now_price and was_price > now_price:
                        computed_pct = round(((was_price - now_price) / was_price) * 100, 1)
                        discount_pct = max(discount_pct or 0.0, computed_pct)

                    if discount_pct is not None and discount_pct < min_discount_pct:
                        continue

                    code_match = PROMO_CODE_RE.search(combined)
                    promo_code = code_match.group(1).upper() if code_match else None

                    entry_link = (getattr(entry, "link", "") or "").strip()
                    candidate_urls = ([entry_link] if entry_link else []) + links
                    canonical_url, asin = resolve_amazon_url(
                        candidate_urls, session=session, cache_conn=cache_conn
                    )

                    norm_title = normalize_title(clean_title)
                    deal_key = build_deal_key(asin, canonical_url, norm_title)

                    if deal_key in seen_in_run_keys:
                        continue
                    if any(is_similar_title(norm_title, prev) for prev in seen_in_run_titles):
                        continue

                    image_url = extract_deal_image(
                        entry=entry,
                        raw_html=raw_html,
                        source_url=entry_link,
                        session=session,
                        fetch_page_fallback=True,
                    )

                    dt = getattr(entry, "published_parsed", None) or getattr(
                        entry, "updated_parsed", None
                    )
                    published_at = (
                        datetime(*dt[:6], tzinfo=timezone.utc).isoformat() if dt else None
                    )

                    deal_record: dict[str, Any] = {
                        "deal_key": deal_key,
                        "asin": asin,
                        "title": clean_title,
                        "category": matched_category,
                        "source_feed": feed_title,
                        "source_url": entry_link,
                        "canonical_amazon_url": canonical_url,
                        "image_url": image_url,
                        "promo_code": promo_code,
                        "was_price": was_price,
                        "now_price": now_price,
                        "discount_pct": discount_pct,
                        "published_at": published_at,
                    }
                    deal_record["deal_score"] = score_deal(deal_record)

                    seen_in_run_keys.add(deal_key)
                    if norm_title:
                        seen_in_run_titles.append(norm_title)
                    collected.append(deal_record)

        ranked_deals = sorted(
            collected,
            key=lambda d: (
                d["deal_score"],
                float(d.get("discount_pct") or 0.0),
                d.get("published_at") or "",
            ),
            reverse=True,
        )

        export_deals_json(ranked_deals, json_output)
        sync_deals_to_d1(ranked_deals)
        return ranked_deals
    finally:
        cache_conn.close()


if __name__ == "__main__":
    final_deals = run_pipeline()
    print(f"Exported {len(final_deals)} ranked deals.")

