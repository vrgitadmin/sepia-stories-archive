#!/usr/bin/env python3
"""02_caption — generate English captions + alt text via the Magpie gateway

Hardening 2026-12-08: model also returns is_photo (real photo vs poster/
painting/graphic); 03_publish skips is_photo=false items.
vision model (group/analysis). Caption <= 240 chars incl. the plain-text
source line. Key from MAGPIE_API_KEY env, else the local muse auth store.
The key is never printed or written anywhere.
"""
import base64
import io
import json
import os
import urllib.request
from datetime import datetime, timezone

from PIL import Image

from _store import load_all, save_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")
GATEWAY = "https://api.199.dpdns.org/v1/chat/completions"
MODEL = "group/analysis"
PROMPT = """You caption photos for "Sepia Stories", an archive of verified historical photos.
Given the photo and its metadata (title, year, place, source), write:
1. "caption": an engaging English caption, MAX 240 characters total, that includes the year, the place (if known), and one concrete detail or mini-story visible in the photo. End with a new line: "Source: {source_name}" — keep the whole caption (including that line) within 240 characters.
2. "alt_text": a factual description of the image for accessibility, one or two sentences.
3. "city": the city or town where the photo was taken (English name), or "" if not identifiable.
4. "country": the modern country name in English, or "" if not identifiable.
5. "country_code": the ISO 3166-1 alpha-2 code for that country (e.g. "KR", "US", "FR"), or "" if not identifiable.
6. "is_photo": true if the image is a real photograph, false if it is a poster, painting, drawing, watercolor, map, diagram, or any other non-photographic graphic. Judge by what the image actually shows, not by its title.
Base city/country only on the metadata and what is clearly identifiable; never invent a specific city when only a country or region is known. Do NOT output coordinates.
Reply with ONLY a JSON object: {"caption": "...", "alt_text": "...", "city": "...", "country": "...", "country_code": "...", "is_photo": true}"""


def load_key():
    k = os.environ.get("MAGPIE_API_KEY")
    if k:
        return k
    p = os.path.expanduser("~/.config/muse/auth.json")
    try:
        d = json.load(open(p))
        return d["providers"]["meta"]["api_key"]
    except Exception:  # noqa: BLE001
        return None


def geocode(city, country):
    """Resolve a place name to coordinates via OSM Nominatim (free).
    The model only ever supplies place NAMES; coordinates come from a
    real gazetteer, never from the model. Returns (lat, lng, precision)
    with precision 'city' | 'country' | None."""
    import time
    import urllib.parse
    queries = []
    if city and country:
        queries.append((f"{city}, {country}", "city"))
    if country:
        queries.append((country, "country"))
    for q, precision in queries:
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
            {"q": q, "format": "jsonv2", "limit": 1})
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "SepiaStoriesBot/0.1 (historical photo archive)"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                hits = json.loads(resp.read().decode("utf-8"))
            time.sleep(1.1)  # Nominatim courtesy: at most 1 req/s
            if hits:
                return float(hits[0]["lat"]), float(hits[0]["lon"]), precision
        except Exception as e:  # noqa: BLE001
            print(f"  geocode failed for {q!r}: {e}")
    return None, None, None


def vision_caption(key, img_bytes, cand):
    img = Image.open(io.BytesIO(img_bytes))
    img.thumbnail((1024, 1024))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=82)
    b64 = base64.b64encode(buf.getvalue()).decode()
    meta = (f"Title: {cand.get('title')}\nYear: {cand.get('year')}"
            f"{'-' + str(cand['year_end']) if cand.get('year_end') else ''}\n"
            f"Place: {cand.get('location') or 'unknown'}\n"
            f"Source: {cand.get('source_name')}")
    payload = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT.replace("{source_name}", cand.get("source_name", "")) + "\n\n" + meta},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
        "max_tokens": 400,
    }
    req = urllib.request.Request(GATEWAY, method="POST",
                                 data=json.dumps(payload).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["choices"][0]["message"]["content"].strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    obj = json.loads(text)
    cap = obj["caption"].strip()
    if len(cap) > 280:  # hard guard; model is asked for 240
        cap = cap[:277].rsplit(" ", 1)[0] + "…"
    geo = {k: (obj.get(k) or "").strip()
           for k in ("city", "country", "country_code")}
    # is_photo defaults to True when the model omits it, so legacy items
    # and older model outputs are never blocked by a missing field.
    is_photo = obj.get("is_photo", True)
    return cap, obj.get("alt_text", "").strip(), geo, bool(is_photo)


def main():
    key = load_key()
    if not key:
        print("No gateway key available (MAGPIE_API_KEY / muse auth store).")
        raise SystemExit(1)
    state = load_all()
    done = 0
    judged = 0
    # Judge is_photo for candidates AND published: a published item can
    # still be pending on the other channel, and an unjudged non-photo
    # there (e.g. a watercolor) would be picked later. Only candidates
    # get new captions / geocoding; published items only get the verdict.
    for cand in state["candidates"] + state["published"]:
        # Fully processed: has a caption AND an is_photo verdict.
        if cand.get("caption") and cand.get("is_photo") is not None:
            continue
        url = cand.get("r2_url") or cand.get("image_url")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SepiaStoriesBot/0.1"})
            raw = urllib.request.urlopen(req, timeout=45).read()
            cap, alt, geo, is_photo = vision_caption(key, raw, cand)
            # Backfill: a captioned item only needs the is_photo verdict;
            # never overwrite its existing caption or geocoding.
            if not cand.get("caption"):
                cand["caption"], cand["alt_text"] = cap, alt
                cand.update(geo)
                lat, lng, prec = geocode(geo.get("city"), geo.get("country"))
                cand["lat"], cand["lng"], cand["geo_precision"] = lat, lng, prec
                cand["status"] = "captioned"
                done += 1
                print(f"  captioned [{cand['source']}] {cand['title'][:50]} ({len(cap)} chars)")
            cand["is_photo"] = is_photo
            judged += 1
            if not is_photo:
                print(f"  not a photo: {cand['id']} ({cand['title'][:50]})")
        except Exception as e:  # noqa: BLE001
            print(f"  caption failed for {cand['id']}: {e}")
    save_all(state)
    print(f"Done. Newly captioned: {done}; is_photo judged: {judged}")


if __name__ == "__main__":
    main()
