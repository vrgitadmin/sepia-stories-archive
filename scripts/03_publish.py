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
from PIL import Image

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
RESTORED_LABEL = ("🎨 AI-restored & colorized — colors & fine detail "
                  "are interpretive.")


def post_text(item):
    """Caption for posting. Restored versions swap the Source line for
    the restoration disclosure (keeps the post within length caps; the
    source stays in the ledger and on the archive site)."""
    text = item["caption"]
    if item.get("restored_url"):
        lines = [l for l in text.split("\n") if not l.startswith("Source:")]
        text = "\n".join(lines) + "\n" + RESTORED_LABEL
    return text


def prepare_image(item):
    """Return (bytes, mime, width, height): the AI-restored version when
    one exists (user decision 2026-12-06: posted images are the restored,
    clearly-readable ones), else the stored display/original image."""
    url = (item.get("restored_url") or item.get("display_url")
           or item.get("image_url"))
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    w, h = item.get("width"), item.get("height")
    if item.get("restored_url"):
        try:
            with Image.open(io.BytesIO(r.content)) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            pass
    return (r.content,
            r.headers.get("Content-Type", "image/jpeg").split(";")[0], w, h)


# ---------------------------------------------------------------- bluesky
def publish_bluesky(item, dry_run):
    handle = os.environ.get("BLUESKY_HANDLE", "")
    password = os.environ.get("BLUESKY_APP_PASSWORD", "")
    text = post_text(item)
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
          f"{post_text(item)[:80]}... [image: "
          f"{'restored' if item.get('restored_url') else 'original'}]")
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
