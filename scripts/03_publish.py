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
import os
import sys
from datetime import datetime, timezone

import requests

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
        img_url = item.get("display_url") or item.get("image_url")
        img = requests.get(img_url, timeout=60)
        img.raise_for_status()
        mime = img.headers.get("Content-Type", "image/jpeg").split(";")[0]
        up = requests.post(f"{BSKY_API}/com.atproto.repo.uploadBlob",
                           headers={"Authorization": f"Bearer {jwt}",
                                    "Content-Type": mime},
                           data=img.content, timeout=60)
        up.raise_for_status()
        blob = up.json()["blob"]
        image = {"alt": item.get("alt_text") or "", "image": blob}
        if item.get("width") and item.get("height"):
            image["aspectRatio"] = {"width": item["width"],
                                    "height": item["height"]}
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
          f"{item['caption'][:80]}...")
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
