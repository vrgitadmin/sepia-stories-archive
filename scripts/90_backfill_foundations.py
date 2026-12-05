#!/usr/bin/env python3
"""90_backfill_foundations — one-off backfill for the two Day-2 foundations:
DEPRECATED after the 2026-12-05 store migration (91): this script reads
and writes data/state.json directly. Do not re-run; use _store instead.
(1) WebP thumbnail (400px) + display (1024px) variants in R2 for every
    existing candidate, (2) structured geo fields (city / country /
    country_code from the gateway model over title+caption text only,
    coordinates from OSM Nominatim — never from the model).
Also records the manual X publication of the Seoul 1904 item
(2026-12-05) by moving it from candidates to published.
Safe to re-run: items that already have a field are skipped.
"""
import importlib.util
import io
import json
import os
import urllib.request
from datetime import datetime, timezone

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
STATE_PATH = os.path.join(ROOT, "data", "state.json")
GATEWAY = "https://api.199.dpdns.org/v1/chat/completions"
MODEL = "group/analysis"
GEO_PROMPT = """You extract structured place data for a historical photo archive.
From the title, year and caption below, identify where the photo was taken.
Reply with ONLY a JSON object: {"city": "...", "country": "...", "country_code": "..."}
- "city": English name of the city or town, or "" if not identifiable.
- "country": modern English country name, or "" if not identifiable.
- "country_code": ISO 3166-1 alpha-2 code (e.g. "KR", "US"), or "".
Never invent a specific city when only a country or region is known."""

SEOUL_ID = "commons-6c6ada7430"
SEOUL_X_POST = {
    "platform": "x",
    "url": "https://x.com/SepiaStoriesHQ/status/2129198033288228898",
    "at": "2026-12-05T12:55:00+00:00",
    "via": "manual-web",
}


def load_mod(name, fname):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(SCRIPTS, fname))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fetch = load_mod("fetch01", "01_fetch.py")
caption = load_mod("caption02", "02_caption.py")


def geo_extract(key, cand):
    meta = (f"Title: {cand.get('title')}\nYear: {cand.get('year')}\n"
            f"Known place field: {cand.get('location') or '(empty)'}\n"
            f"Caption: {cand.get('caption') or '(none)'}")
    payload = {"model": MODEL,
               "messages": [{"role": "user",
                             "content": GEO_PROMPT + "\n\n" + meta}],
               "max_tokens": 200}
    req = urllib.request.Request(GATEWAY, method="POST",
                                 data=json.dumps(payload).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["choices"][0]["message"]["content"].strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    obj = json.loads(text)
    return {k: (obj.get(k) or "").strip()
            for k in ("city", "country", "country_code")}


def main():
    key = caption.load_key()
    if not key:
        raise SystemExit("No gateway key available.")
    state = json.load(open(STATE_PATH))
    thumbs_done = geo_done = 0
    for cand in state["candidates"]:
        # (1) WebP variants
        if not cand.get("thumb_url") and cand.get("r2_url") and cand.get("r2_key"):
            try:
                raw = fetch.http_get(cand["r2_url"], timeout=30,
                                     max_bytes=12_000_000, deadline_s=60)
                img = Image.open(io.BytesIO(raw))
                base = cand["r2_key"].rsplit(".", 1)[0]
                cand["thumb_url"] = fetch.r2_upload(
                    f"thumb/{base}.webp", fetch.make_webp(img, 400, 80),
                    "image/webp")
                cand["display_url"] = fetch.r2_upload(
                    f"disp/{base}.webp", fetch.make_webp(img, 1024, 82),
                    "image/webp")
                if cand["thumb_url"]:
                    thumbs_done += 1
                    print(f"  thumb ok: {cand['id']}")
                else:
                    print(f"  thumb FAILED: {cand['id']}")
            except Exception as e:  # noqa: BLE001
                print(f"  thumb error {cand['id']}: {e}")
        # (2) geo fields
        if "country_code" not in cand:
            try:
                geo = geo_extract(key, cand)
                cand.update(geo)
                lat, lng, prec = caption.geocode(
                    geo.get("city"), geo.get("country"))
                cand["lat"], cand["lng"], cand["geo_precision"] = lat, lng, prec
                geo_done += 1
                print(f"  geo {cand['id']}: {geo.get('city')!r}, "
                      f"{geo.get('country')!r} ({geo.get('country_code')}) "
                      f"-> {lat}, {lng} [{prec}]")
            except Exception as e:  # noqa: BLE001
                print(f"  geo error {cand['id']}: {e}")
    # (3) record the manual X publication of the Seoul item
    moved = None
    rest = []
    for cand in state["candidates"]:
        if cand["id"] == SEOUL_ID:
            moved = cand
        else:
            rest.append(cand)
    if moved is not None:
        moved["status"] = "published"
        moved.setdefault("publications", []).append(SEOUL_X_POST)
        state["candidates"] = rest
        state.setdefault("published", []).append(moved)
        print(f"  published -> X: {SEOUL_ID}")
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    total = len(state["candidates"]) + len(state.get("published", []))
    print(f"Done. thumbs+={thumbs_done}, geo+={geo_done}, items={total}, "
          f"candidates={len(state['candidates'])}, "
          f"published={len(state.get('published', []))}")


if __name__ == "__main__":
    main()
