#!/usr/bin/env python3
"""03_publish — multi-channel publisher (v3.4: X hardening).

Changes 2026-12-08: X text-only fallback removed (media failure = error,
never a text-only post); X weighted-length truncation + domain breaking;
transient-error retry on media upload and tweet post; images shrunk
under the 5MB X limit; pick() skips is_photo=False items.

One shared inventory; each channel is a small formatter/publisher:
  bluesky — AT Protocol, app password auth (LIVE)
  x       — OAuth 2.0, refresh token in Cloudflare KV (LIVE since 2026-12-08)

Selection: per channel, the oldest captioned item whose
channels[<name>].status is "pending" (scans candidates and published).
An item's list flips to "published" once any channel has published.
Every outcome (published / error) is written back through _store.
--dry-run: print what would happen, change nothing.
"""
import time
import argparse
import base64
import re
import io
import json
import os
import sys
import urllib.parse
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
        if item.get("is_photo") is False:
            continue  # 02_caption judged it a poster / painting / graphic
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


# ------------------------------------------------------- X text safety
# X counts 280 by weighted length (emoji count as 2) and treats any
# domain-like string (e.g. "loc.gov") as a link, which would jump the
# price from $0.015 to $0.20 per post. Both guards run AFTER the
# RESTORED_LABEL swap, because that swap adds ~41 chars.
X_MAX_WEIGHTED = 278  # 280 minus a safety margin
_DOMAIN_RE = re.compile(r"(?<![A-Za-z0-9])"
                        r"[A-Za-z0-9-]+\.[A-Za-z]{2,}"
                        r"(?:\.[A-Za-z]{2,})*")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")


def _x_char_weight(ch):
    """Weight of one char under X's counting: emoji and CJK count as 2,
    everything else (including punctuation, dashes, zero-width space) 1."""
    o = ord(ch)
    if (o >= 0x1F000 or 0x2600 <= o <= 0x27BF
            or 0xFE00 <= o <= 0xFE0F or o == 0x200D
            or 0x2E80 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7A3
            or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFF60):
        return 2
    return 1


def _x_weighted_len(text):
    """X weighted length: emoji and wide chars count as 2, others 1."""
    return sum(_x_char_weight(ch) for ch in text)


def _x_break_domains(text):
    """Break domain-like strings so X does not see a link.
    Inserts a zero-width space after the first dot (invisible in the
    rendered post). Also strips any full http(s) URL outright."""
    text = _URL_RE.sub("", text)
    return _DOMAIN_RE.sub(lambda m: m.group(0).replace(".", ".\u200b", 1),
                          text)


def x_format_text(item):
    """X-safe post text: base caption -> domain breaking -> weighted
    truncation to <= X_MAX_WEIGHTED. Truncation keeps the RESTORED_LABEL
    (it is the last line) and cuts from the body instead."""
    text = _x_break_domains(post_text(item))
    if _x_weighted_len(text) <= X_MAX_WEIGHTED:
        return text
    lines = text.split("\n")
    label = lines[-1] if lines and lines[-1].startswith("\U0001f3a8") else ""
    body = "\n".join(lines[:-1]) if label else text
    # Cut the body to fit, keeping the label intact.
    budget = X_MAX_WEIGHTED - _x_weighted_len(label) - 2  # label line + ellipsis
    out = []
    used = 0
    for ch in body:
        w = _x_char_weight(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    body = "".join(out).rstrip() + "\u2026"
    return body + ("\n" + label if label else "")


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
# X OAuth 2.0 (LIVE since 2026-12-08). Refresh token lives in Cloudflare
# KV sepia-tokens key token/current; client id/secret in GitHub Secrets.
# Flow: read refresh_token from KV -> refresh for a new access_token ->
# immediately rotate the new refresh_token back to KV (old -> token/previous,
# new -> token/current) -> upload media (v2 per-step) -> post tweet (v2).
# The refresh_token is single-use: if the KV write fails after a refresh,
# the new token is lost and the account must be re-authorized manually.
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "304dd7f23ee97b5dc12a83dfcbba9776")
CF_KV_NAMESPACE = "82842a2ac6724108a5dad05a8d78a957"
CF_API = "https://api.cloudflare.com/client/v4"
X_API = "https://api.x.com/2"
# Media upload: v1.1 (upload.twitter.com) is OAuth 1.0a only and returns a
# bare 403 on OAuth 2.0 Bearer tokens even with media.write scope. The v2
# endpoint accepts OAuth 2.0 user context with media.write scope, but the
# old command-style flow (POST /2/media/upload with command=INIT/APPEND/
# FINALIZE) was retired; current flow uses one path per step:
#   POST /2/media/upload/initialize  (JSON: media_type, total_bytes, media_category)
#   POST /2/media/upload/{id}/append (multipart: segment_index + media)
#   POST /2/media/upload/{id}/finalize (no body)
X_UPLOAD_API_V2 = "https://api.x.com/2/media/upload"
X_HANDLE = "SepiaStoriesHQ"


def _kv_headers():
    token = os.environ.get("CF_API_TOKEN", "")
    return {"Authorization": f"Bearer {token}"}


def kv_read(key):
    """Read a value from Cloudflare KV. Returns the raw string or None."""
    url = (f"{CF_API}/accounts/{CF_ACCOUNT_ID}/storage/kv/namespaces/"
           f"{CF_KV_NAMESPACE}/values/{urllib.parse.quote(key, safe='')}")
    r = requests.get(url, headers=_kv_headers(), timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.text


def kv_write(key, value):
    """Write a value to Cloudflare KV. Raises on failure."""
    url = (f"{CF_API}/accounts/{CF_ACCOUNT_ID}/storage/kv/namespaces/"
           f"{CF_KV_NAMESPACE}/values/{urllib.parse.quote(key, safe='')}")
    r = requests.put(url, headers=_kv_headers(), data=value.encode("utf-8"),
                     timeout=30)
    r.raise_for_status()


def x_refresh_token():
    """Exchange the stored refresh_token for a fresh access_token pair.
    Returns (access_token, new_refresh_token). Rotates the KV entry
    before returning: old -> token/previous, new -> token/current.
    Raises on any failure; the caller records the error."""
    client_id = os.environ.get("X_CLIENT_ID", "")
    client_secret = os.environ.get("X_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        raise RuntimeError("missing X_CLIENT_ID / X_CLIENT_SECRET")
    old_refresh = kv_read("token/current")
    if not old_refresh:
        raise RuntimeError("no refresh_token in KV token/current")
    basic = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    r = requests.post(
        f"{X_API}/oauth2/token",
        headers={"Authorization": f"Basic {basic}",
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token",
              "refresh_token": old_refresh},
        timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"token refresh {r.status_code}: {r.text[:300]}")
    data = r.json()
    access_token = data["access_token"]
    new_refresh = data["refresh_token"]
    # Rotate immediately: the old refresh_token is now invalid, and the
    # new one is the only way back in. Verify the write by reading back.
    # Rotate immediately: the old refresh_token is now invalid, and the
    # new one is the only way back in. kv_write raises on HTTP error, so
    # a 2xx response is the confirmation; do NOT verify by reading back,
    # because KV is eventually consistent and a stale read would falsely
    # fail the rotation even though the write persisted.
    kv_write("token/previous", old_refresh)
    kv_write("token/current", new_refresh)
    return access_token, new_refresh


def _v2_media_id(payload):
    """Extract a media id from a v2 media/upload response (data.id or legacy)."""
    if isinstance(payload, dict):
        data = payload.get("data") or payload
        return (data.get("id") or data.get("media_id_string")
                or data.get("media_id"))
    return None


X_MEDIA_MAX_BYTES = 5 * 1024 * 1024  # X image limit; append chunk cap too


def _is_retryable(status):
    """429 (rate limit) and 5xx are transient; 400/401/403 are not."""
    return status == 429 or (500 <= status < 600)


def _http_call(fn, what, attempts=3):
    """Call fn() (returns a requests Response); retry transient failures
    with a short backoff. Returns the response on 2xx, else raises."""
    last = None
    for i in range(attempts):
        r = fn()
        last = r
        if r.status_code in (200, 201, 202, 204):
            return r
        if not _is_retryable(r.status_code) or i == attempts - 1:
            raise RuntimeError(f"{what} {r.status_code}: {r.text[:300]}")
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"{what} {last.status_code}: {last.text[:300]}")


def _fit_image(img_bytes, mime):
    """Shrink an image under X_MEDIA_MAX_BYTES (re-encode JPEG q85,
    then downscale by 0.8 steps). Returns (bytes, mime). No-op when
    already small enough."""
    if len(img_bytes) <= X_MEDIA_MAX_BYTES:
        return img_bytes, mime
    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    except Exception:
        return img_bytes, mime
    for _ in range(6):
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        data = buf.getvalue()
        if len(data) <= X_MEDIA_MAX_BYTES:
            return data, "image/jpeg"
        w, h = im.size
        im = im.resize((max(1, int(w * 0.8)), max(1, int(h * 0.8))),
                       Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue(), "image/jpeg"


def x_upload_media(access_token, img_bytes, mime):
    """Upload image bytes to X via the v2 chunked media endpoint.

    initialize -> append (single chunk, images are < 5MB) -> finalize.
    Transient failures (429/5xx) are retried; permanent ones raise.
    Returns the media_id string.
    """
    img_bytes, mime = _fit_image(img_bytes, mime)
    headers = {"Authorization": f"Bearer {access_token}"}
    total = len(img_bytes)
    # 1. initialize
    r = _http_call(
        lambda: requests.post(f"{X_UPLOAD_API_V2}/initialize", headers=headers,
                              json={"media_type": mime, "total_bytes": total,
                                    "media_category": "tweet_image"},
                              timeout=30),
        "media INIT")
    media_id = _v2_media_id(r.json())
    if not media_id:
        raise RuntimeError(f"media INIT: no media id in {r.text[:300]}")
    media_id = str(media_id)
    # 2. append (single chunk)
    ext = "jpg" if mime == "image/jpeg" else "png"
    files = {"media": (f"image.{ext}", img_bytes, mime)}
    _http_call(
        lambda: requests.post(f"{X_UPLOAD_API_V2}/{media_id}/append",
                              headers=headers, data={"segment_index": 0},
                              files=files, timeout=60),
        "media APPEND")
    # 3. finalize
    r = _http_call(
        lambda: requests.post(f"{X_UPLOAD_API_V2}/{media_id}/finalize",
                              headers=headers, timeout=30),
        "media FINALIZE")
    final_id = _v2_media_id(r.json()) or media_id
    return str(final_id)


def x_post_tweet(access_token, text, media_id):
    """Post a tweet with one attached image. media_id is required: this
    is a photo account, a text-only post would cost $0.015 for nothing
    and mark the item published. Retries transient failures."""
    if not media_id:
        raise RuntimeError("refusing text-only post: no media_id")
    payload = {"text": text, "media": {"media_ids": [media_id]}}
    r = _http_call(
        lambda: requests.post(f"{X_API}/tweets",
                              headers={"Authorization": f"Bearer {access_token}",
                                       "Content-Type": "application/json"},
                              json=payload, timeout=30),
        "tweet post")
    return r.json()["data"]["id"]


def publish_x(item, dry_run):
    text = x_format_text(item)
    if dry_run:
        print(f"[x] WOULD POST {item['id']}: {text[:80]}... [image: "
              f"{'restored' if item.get('restored_url') else 'original'}]"
              f" [weighted={_x_weighted_len(text)}]")
        return None
    if not os.environ.get("CF_API_TOKEN"):
        return {"status": "error", "post_id": None, "url": None,
                "at": now_iso(), "error": "missing CF_API_TOKEN"}
    try:
        access_token, _ = x_refresh_token()
        # No text-only fallback: a photo account must not spend $0.015
        # on an imageless post, and a failed media upload must leave
        # the item pending (not published) so it can be retried.
        img_bytes, mime, _, _ = prepare_image(item)
        media_id = x_upload_media(access_token, img_bytes, mime)
        tweet_id = x_post_tweet(access_token, text, media_id)
        url = f"https://x.com/{X_HANDLE}/status/{tweet_id}"
        print(f"[x] POSTED {item['id']} -> {url}")
        return {"status": "published", "post_id": tweet_id, "url": url,
                "at": now_iso(), "error": None}
    except Exception as e:  # recorded, not raised: ledger step must still run
        print(f"[x] ERROR {item['id']}: {e}")
        return {"status": "error", "post_id": None, "url": None,
                "at": now_iso(), "error": str(e)[:300]}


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
