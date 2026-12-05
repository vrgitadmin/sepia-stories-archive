#!/usr/bin/env python3
"""02_caption — generate English captions + alt text via the Magpie gateway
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")
GATEWAY = "https://api.199.dpdns.org/v1/chat/completions"
MODEL = "group/analysis"
PROMPT = """You caption photos for "Sepia Stories", an archive of verified historical photos.
Given the photo and its metadata (title, year, place, source), write:
1. "caption": an engaging English caption, MAX 240 characters total, that includes the year, the place (if known), and one concrete detail or mini-story visible in the photo. End with a new line: "Source: {source_name}" — keep the whole caption (including that line) within 240 characters.
2. "alt_text": a factual description of the image for accessibility, one or two sentences.
Reply with ONLY a JSON object: {"caption": "...", "alt_text": "..."}"""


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
    return cap, obj.get("alt_text", "").strip()


def main():
    key = load_key()
    if not key:
        print("No gateway key available (MAGPIE_API_KEY / muse auth store).")
        raise SystemExit(1)
    state = json.load(open(STATE_PATH))
    done = 0
    for cand in state["candidates"]:
        if cand.get("caption"):
            continue
        url = cand.get("r2_url") or cand.get("image_url")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SepiaStoriesBot/0.1"})
            raw = urllib.request.urlopen(req, timeout=45).read()
            cap, alt = vision_caption(key, raw, cand)
            cand["caption"], cand["alt_text"] = cap, alt
            cand["status"] = "captioned"
            done += 1
            print(f"  captioned [{cand['source']}] {cand['title'][:50]} ({len(cap)} chars)")
        except Exception as e:  # noqa: BLE001
            print(f"  caption failed for {cand['id']}: {e}")
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    print(f"Done. Newly captioned: {done}")


if __name__ == "__main__":
    main()
