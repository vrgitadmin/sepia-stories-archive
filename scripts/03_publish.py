#!/usr/bin/env python3
"""03_publish — multi-channel publisher (v3.3: channels architecture).

One shared inventory; each channel is a small formatter/publisher:
  bluesky — AT Protocol, app password auth (LIVE)
  x       — OAuth 2.0, refresh token in Cloudflare KV (Day 3; until the
            token exists this channel stays in would-post mode)

Selection: per channel, the oldest captioned item whose
channels[<name>].status is "pending" (scans candidates and published).
An item's list flips to "published" once any channel has published.
Every outcome (published / error) is written back through _store.
--dry-run: print what would happen, change nothing.
"""
import argparse
import io
import os
import sys
from datetime import datetime, timezone

import requests
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _store import load_all, save_all  # noqa: E402

BSKY_API = "https://bsky.social/xrpc"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def pick(state, channel):
    pool = state["candidates"] + state["published"]
    pool.sort(key=lambda c: c.get("fetched_at") or "")
    for item in pool:
        if not item.get("caption"):
            continue
        ch = (item.get("channels") or {}).get(channel) or {}
        if ch.get("status", "pending") == "pending":
            return item
    return None


def mark(state, item, channel, result):
    item.setdefault("channels", {})[channel] = result
    if result.get("status") == "published" and item in state["candidates"]:
        state["candidates"].remove(item)
        item["list"] = "published"
        state["published"].append(item)
        item["status"] = "published"
    save_all(state)


# ------------------------------------------------------- image preparation
def enhance_image(img):
    """Non-generative restoration (same chain as 01_fetch): descreen +
    denoise for near-grayscale scans, levels stretch, conservative 2x
    upscale, unsharp. Color images keep their colors (luminance only).
    Nothing is invented — clarity only."""
    img = img.convert("RGB")
    gray = img.convert("L").convert("RGB")
    mean_diff = sum(ImageStat.Stat(ImageChops.difference(img, gray)).mean) / 3
    if mean_diff < 6:
        g = img.convert("L")
        g = g.filter(ImageFilter.MedianFilter(3))
        g = g.filter(ImageFilter.GaussianBlur(1.1))
        g = ImageOps.autocontrast(g, cutoff=1)
        out = g.convert("RGB")
    else:
        ycbcr = img.convert("YCbCr")
        y, cb, cr = ycbcr.split()
        y = ImageOps.autocontrast(y, cutoff=1)
        out = Image.merge("YCbCr", (y, cb, cr)).convert("RGB")
    out = out.resize((out.width * 2, out.height * 2), Image.LANCZOS)
    return out.filter(ImageFilter.UnsharpMask(radius=2.2, percent=68,
                                              threshold=2))


def prepare_image(item):
    """Return (bytes, mime, width, height) for posting. Items fetched
    before the enhancement chain landed (no `enhanced` flag) are enhanced
    here, at publish time, from the largest source available — so every
    posted image is the clear, simply-restored version. Any failure
    falls back to the stored display image; a post never blocks on it."""
    if item.get("enhanced"):
        url = item.get("display_url") or item.get("image_url")
        r = requests.get(url, timeout=60)
        r.raise_for_status()
        return (r.content,
                r.headers.get("Content-Type", "image/jpeg").split(";")[0],
                item.get("width"), item.get("height"))
    sources = []
    orig = item.get("image_url_original") or ""
    if orig.lower().split("?")[0].endswith((".jpg", ".jpeg")):
        sources.append(orig)
    sources += [item.get("image_url"), item.get("display_url")]
    last = None
    for url in [u for u in sources if u]:
        try:
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content))
            if max(img.size) > 3000:
                img.thumbnail((3000, 3000), Image.LANCZOS)
            img = enhance_image(img)
            while True:  # stay under the ~1MB blob limit
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=88)
                data = buf.getvalue()
                if len(data) <= 950_000 or img.width <= 1400:
                    break
                img = img.resize((int(img.width * 0.85),
                                  int(img.height * 0.85)), Image.LANCZOS)
            return data, "image/jpeg", img.width, img.height
        except Exception as e:  # noqa: BLE001 - try the next source
            last = e
    raise RuntimeError(f"prepare_image failed for {item['id']}: {last}")


# ---------------------------------------------------------------- bluesky
def publish_bluesky(item, dry_run):
    handle = os.environ.get("BLUESKY_HANDLE", "")
    password = os.environ.get("BLUESKY_APP_PASSWORD", "")
    text = item["caption"]
    if dry_run:
        print(f"[bluesky] WOULD POST {item['id']}: {text[:80]}...")
        return None
    if not handle or not password:
        return {"status": "error", "post_id": None, "url": None,
                "at": now_iso(), "error": "missing BLUESKY_HANDLE/APP_PASSWORD"}
    try:
        s = requests.post(f"{BSKY_API}/com.atproto.server.createSession",
                          json={"identifier": handle, "password": password},
                          timeout=30)
        s.raise_for_status()
        sess = s.json()
        jwt, did = sess["accessJwt"], sess["did"]
        img_bytes, mime, iw, ih = prepare_image(item)
        up = requests.post(f"{BSKY_API}/com.atproto.repo.uploadBlob",
                           headers={"Authorization": f"Bearer {jwt}",
                                    "Content-Type": mime},
                           data=img_bytes, timeout=60)
        up.raise_for_status()
        blob = up.json()["blob"]
        image = {"alt": item.get("alt_text") or "", "image": blob}
        if iw and ih:
            image["aspectRatio"] = {"width": iw, "height": ih}
        rec = {"$type": "app.bsky.feed.post", "text": text,
               "embed": {"$type": "app.bsky.embed.images", "images": [image]},
               "langs": ["en"], "createdAt": now_iso()}
        r = requests.post(f"{BSKY_API}/com.atproto.repo.createRecord",
                          headers={"Authorization": f"Bearer {jwt}"},
                          json={"repo": did,
                                "collection": "app.bsky.feed.post",
                                "record": rec}, timeout=30)
        r.raise_for_status()
        uri = r.json()["uri"]
        rkey = uri.rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{handle}/post/{rkey}"
        print(f"[bluesky] POSTED {item['id']} -> {url}")
        return {"status": "published", "post_id": rkey, "url": url,
                "at": now_iso(), "error": None}
    except Exception as e:  # recorded, not raised: ledger step must still run
        print(f"[bluesky] ERROR {item['id']}: {e}")
        return {"status": "error", "post_id": None, "url": None,
                "at": now_iso(), "error": str(e)[:300]}


# ---------------------------------------------------------------- x
def publish_x(item, dry_run):
    # OAuth 2.0 lands on Day 3 (refresh token in Cloudflare KV). Until
    # then this channel only reports what it would post.
    print(f"[x] WOULD POST (awaiting Day 3 OAuth) {item['id']}: "
          f"{item['caption'][:80]}... [image: "
          f"{'enhanced' if item.get('enhanced') else 'enhanced at post time'}]")
    return None


CHANNELS = (("bluesky", publish_bluesky), ("x", publish_x))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    state = load_all()
    for name, fn in CHANNELS:
        item = pick(state, name)
        if not item:
            print(f"[{name}] nothing pending")
            continue
        result = fn(item, args.dry_run)
        if result is not None:
            mark(state, item, name, result)
    print("Publish pass done.")


if __name__ == "__main__":
    main()
