#!/usr/bin/env python3
"""02b_restore — AI restore + colorize via the Magpie image group.

Runs after 02_caption in collect/all mode. For each captioned item that
has no restored_url yet, calls the gateway image group (group/image:
Hunyuan primary, muse2api/gpt-image-1 fallback) at
POST /v1/images/edits, downloads the result from the temporary COS URL,
uploads it to R2 restored/<id>.jpg, and writes restored_url back.

Rules (from the 2026-12-08 group/image test):
- Output size matches the source aspect ratio (portrait 1024x1536,
  landscape 1536x1024, square 1024x1024); a square size would crop a
  portrait/landscape source.
- Gateway connections occasionally drop: retry up to 3 times.
- The COS result URL is temporary: download immediately, never store it.
- Items with is_photo=False are skipped (posters / paintings).
- At most MAX_RESTORE items per run (default 5) so a collect run stays
  bounded; the rest wait for the next run.
Key from MAGPIE_API_KEY env, else the local muse auth store (same as
02_caption). R2 credentials from R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY.
The key is never printed or written anywhere.
"""
import hashlib
import hmac
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _store import load_all, save_all  # noqa: E402

GATEWAY_IMG = "https://api.199.dpdns.org/v1/images/edits"
MODEL = "group/image"
MAX_RESTORE = int(os.environ.get("MAX_RESTORE", "5"))
RESTORE_PROMPT = (
    "Restore and colorize this old historical photograph. Remove scratches, "
    "dust, stains and emulsion damage, sharpen blurred details, and add "
    "natural realistic colors. Keep the people, objects, composition and "
    "pose exactly as they are; do not add, remove or move anything, do not "
    "change faces. The result must still read as the same photograph, only "
    "cleaned and in color."
)

# ---------- gateway key (same source as 02_caption) ----------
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

# ---------- R2 upload via the S3-compatible API (SigV4 PUT).
# Copied from 01_fetch.py; keep the two in sync when the signing changes.
CF_ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "304dd7f23ee97b5dc12a83dfcbba9776")
R2_BUCKET = "sepia-archive"
R2_PUBLIC_BASE = os.environ.get(
    "R2_PUBLIC_BASE", "https://pub-2aec0995e9a3480ba042e5cff074e260.r2.dev")
R2_ENDPOINT_HOST = f"{CF_ACCOUNT}.r2.cloudflarestorage.com"


def _sigv4_authorization(method, path, headers, payload_hash, access_key,
                         secret_key, amz_date, region="auto", service="s3"):
    canon = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    names = sorted(canon)
    signed = ";".join(names)
    creq = "\n".join([method, path, "",
                      "".join(f"{n}:{canon[n]}\n" for n in names),
                      signed, payload_hash])
    day = amz_date[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                     hashlib.sha256(creq.encode("utf-8")).hexdigest()])
    k = ("AWS4" + secret_key).encode("utf-8")
    for part in (day, region, service, "aws4_request"):
        k = hmac.new(k, part.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode("utf-8"), hashlib.sha256).hexdigest()
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed}, Signature={sig}")


def r2_upload(key, data, content_type="image/jpeg"):
    access_key = os.environ.get("R2_ACCESS_KEY_ID")
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")
    if not access_key or not secret_key:
        print("  R2 upload failed: R2 credentials not set", file=sys.stderr)
        return None
    try:
        path = f"/{R2_BUCKET}/{urllib.parse.quote(key, safe='/~')}"
        payload_hash = hashlib.sha256(data).hexdigest()
        amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = {"Host": R2_ENDPOINT_HOST, "Content-Type": content_type,
                   "x-amz-content-sha256": payload_hash,
                   "x-amz-date": amz_date}
        headers["Authorization"] = _sigv4_authorization(
            "PUT", path, headers, payload_hash, access_key, secret_key,
            amz_date)
        req = urllib.request.Request(f"https://{R2_ENDPOINT_HOST}{path}",
                                     method="PUT", data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            status = resp.status
        if 200 <= status < 300:
            return f"{R2_PUBLIC_BASE}/{key}"
        print(f"  R2 upload failed for {key}: HTTP {status}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  R2 upload failed for {key}: {e}", file=sys.stderr)
    return None


# ---------- image edit via the gateway ----------
def _output_size(w, h):
    """Pick a gateway size matching the source aspect ratio."""
    if h > w * 1.15:
        return "1024x1536"
    if w > h * 1.15:
        return "1536x1024"
    return "1024x1024"


def _edit_once(key, img_bytes, size):
    """One /v1/images/edits call. Returns the result image bytes."""
    boundary = "----sepia" + uuid.uuid4().hex
    fields = {"model": MODEL, "prompt": RESTORE_PROMPT,
              "size": size, "n": "1"}
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
        f"filename=\"orig.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode()
        + img_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        GATEWAY_IMG, data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=240) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    url = data["data"][0].get("url")
    if not url:
        raise RuntimeError(f"no result url in {json.dumps(data)[:300]}")
    # The COS URL is temporary: download immediately.
    with urllib.request.urlopen(url, timeout=60) as resp:
        raw = resp.read()
    # Verify it is a real image before uploading to R2.
    with Image.open(io.BytesIO(raw)) as im:
        im.verify()
    return raw


def restore_image(key, img_bytes, size, attempts=3):
    last = None
    for i in range(attempts):
        try:
            return _edit_once(key, img_bytes, size)
        except Exception as e:  # noqa: BLE001 - retry transient failures
            last = e
            print(f"  restore attempt {i + 1}/{attempts} failed: {e}")
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"restore failed after {attempts} attempts: {last}")


def main():
    key = load_key()
    if not key:
        print("No gateway key available (MAGPIE_API_KEY / muse auth store).")
        raise SystemExit(1)
    state = load_all()
    pool = state["candidates"] + state["published"]
    done = 0
    for item in pool:
        if done >= MAX_RESTORE:
            break
        if item.get("restored_url"):
            continue
        if item.get("is_photo") is False:
            continue
        if not item.get("caption"):
            continue  # restore only captioned items; 02 runs first
        url = item.get("r2_url") or item.get("image_url")
        if not url:
            continue
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "SepiaStoriesBot/0.1"})
            raw = urllib.request.urlopen(req, timeout=60).read()
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
            size = _output_size(w, h)
            out = restore_image(key, raw, size)
            # Normalize to JPEG for a stable R2 key and size.
            with Image.open(io.BytesIO(out)) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=90)
                out = buf.getvalue()
            restored_url = r2_upload(f"restored/{item['id']}.jpg", out)
            if not restored_url:
                print(f"  restore failed for {item['id']}: R2 upload failed")
                continue
            item["restored_url"] = restored_url
            done += 1
            print(f"  restored {item['id']} ({w}x{h} -> {size})")
        except Exception as e:  # noqa: BLE001
            print(f"  restore failed for {item['id']}: {e}")
    save_all(state)
    print(f"Done. Newly restored: {done}")


if __name__ == "__main__":
    main()
