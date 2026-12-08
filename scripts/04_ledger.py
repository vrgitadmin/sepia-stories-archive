#!/usr/bin/env python3
"""04_ledger — build ledger/latest.json + ledger/<date>.json from state,

Hardening 2026-12-08: exports id, restored_url and is_photo so the
ledger page can link items and show which have restored images.
and mirror latest.json into site/ for the static archive page."""
import json
import os
from datetime import datetime, timezone

from _store import load_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")


def main():
    state = load_all()
    now = datetime.now(timezone.utc)
    cands = state.get("candidates", [])
    pubs = state.get("published", [])
    items = []
    for c in pubs + cands:
        items.append({
            "id": c.get("id"), "restored_url": c.get("restored_url"),
            "is_photo": c.get("is_photo"),
            "title": c.get("title"), "year": c.get("year"),
            "year_end": c.get("year_end"), "location": c.get("location"),
            "city": c.get("city"), "country": c.get("country"),
            "country_code": c.get("country_code"),
            "lat": c.get("lat"), "lng": c.get("lng"),
            "geo_precision": c.get("geo_precision"),
            "source_name": c.get("source_name"), "license": c.get("license"),
            "source_url": c.get("source_url"), "r2_url": c.get("r2_url"),
            "thumb_url": c.get("thumb_url"),
            "display_url": c.get("display_url"),
            "caption": c.get("caption"), "alt_text": c.get("alt_text"),
            "status": c.get("status"), "channels": c.get("channels"),
        })
    ledger = {
        "generated_at": now.isoformat(),
        "counts": {
            "candidates": len(cands),
            "captioned": sum(1 for c in cands if c.get("caption")),
            "published": len(pubs),
        },
        "items": items,
    }
    os.makedirs(os.path.join(ROOT, "ledger"), exist_ok=True)
    for path in (os.path.join(ROOT, "ledger", "latest.json"),
                 os.path.join(ROOT, "ledger", now.strftime("%Y-%m-%d") + ".json"),
                 os.path.join(ROOT, "site", "ledger.json")):
        with open(path, "w") as f:
            json.dump(ledger, f, ensure_ascii=False, indent=2)
    print(f"Ledger written: {ledger['counts']}")


if __name__ == "__main__":
    main()
