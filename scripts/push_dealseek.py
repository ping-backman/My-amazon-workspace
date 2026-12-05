#!/usr/bin/env python3
"""Push the live catalog + the expired list to the deals-api Worker."""
import json, os
from pathlib import Path
import requests

data = json.loads(Path("data/dealseek_deals.json").read_text(encoding="utf-8"))
deals = data.get("deals", [])
live = [d for d in deals if d.get("status") == "live" and d.get("cta_enabled")]
expired = [{"asin": d["asin"]} for d in deals if d.get("status") in ("expired", "price_changed") and d.get("asin")]
payload = {"generated_at": data.get("updated_at"), "deals": live, "expired": expired}
url = os.environ.get("DEALS_API_URL", "https://api2.getstackdeals.xyz").rstrip("/") + "/api/ingest/dealseek"
r = requests.post(url, json=payload, headers={"Authorization": f"Bearer {os.environ['INGEST_SECRET']}"}, timeout=60)
r.raise_for_status()
print("pushed live=", len(live), "expired=", len(expired), "->", r.json())
