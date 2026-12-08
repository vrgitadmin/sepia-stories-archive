#!/usr/bin/env python3
"""01_fetch — collect public-domain historical photo candidates.

Hardening 2026-12-08: plural-aware title filter, undated items rejected,
fetched_at written, dedup covers published, r2_url backfill on each run.

Sources: Library of Congress JSON API + Wikimedia Commons API.
Hard filters: long edge < 1000px rejected; non-photo title keywords rejected;
Commons fuzzy dates (circa / between) parsed into year ranges.
Originals are uploaded to the Cloudflare R2 bucket `sepia-archive`
(if CF credentials are available); only R2 URLs + metadata go into state.json.
Originals NEVER enter git.
"""
import hashlib
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat

from _store import load_all, save_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")
TARGET_TOTAL = 30
NON_PHOTO_WORDS = ["map", "document", "letter", "manuscript", "diagram",
                   "blueprint", "chart", "drawing", "painting", "poster",
                   "cartoon", "certificate", "newspaper", "page", "text",
                   "oil on canvas", "watercolor", "watercolour", "engraving",
                   "lithograph", "etching", "fresco", "tempera"]
UA = {"User-Agent": "SepiaStoriesBot/0.1 (historical photo archive)"}


def http_get(url, timeout=30, max_bytes=None, deadline_s=None):
    import time
    req = urllib.request.Request(url, headers=UA)
    start = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if max_bytes is None:
            return resp.read()
        chunks, got = [], 0
        while True:
            if deadline_s and time.time() - start > deadline_s:
                raise TimeoutError(f"download deadline {deadline_s}s exceeded")
            chunk = resp.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
            if got > max_bytes:
                raise ValueError(f"download exceeds {max_bytes} bytes")
        return b"".join(chunks)


def get_json(url, retries=3):
    import time
    last = None
    for i in range(retries):
        try:
            return json.loads(http_get(url, timeout=30).decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise last


def slugify(text, fallback):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:48] or fallback)


def parse_year_range(text):
    """Parse 'circa 1910', 'between 1900 and 1910', '1909' -> (start, end|None)."""
    if not text:
        return None, None
    years = [int(y) for y in re.findall(r"\b(1[6789]\d\d|20[0-2]\d)\b", str(text))]
    if not years:
        return None, None
    if len(years) >= 2:
        return min(years), max(years)
    return years[0], None


def title_is_photo(title):
    # Allow plural forms: "Posters." must match "poster".
    t = (title or "").lower()
    return not any(re.search(rf"\b{w}s?\b", t) for w in NON_PHOTO_WORDS)


# ---------- Cloudflare R2 upload via the S3-compatible API (SigV4 PUT).
# Needs R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY in the environment.
# Returns public URL or None. ----------
CF_ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "304dd7f23ee97b5dc12a83dfcbba9776")
R2_BUCKET = "sepia-archive"
R2_PUBLIC_BASE = os.environ.get(
    "R2_PUBLIC_BASE", "https://pub-2aec0995e9a3480ba042e5cff074e260.r2.dev")
R2_ENDPOINT_HOST = f"{CF_ACCOUNT}.r2.cloudflarestorage.com"


def _sigv4_authorization(method, path, headers, payload_hash, access_key,
                         secret_key, amz_date, region="auto", service="s3"):
    """AWS Signature V4 Authorization value for a request without a query
    string. `headers` holds every header to sign (including host and
    x-amz-date); `path` must already be URI-encoded."""
    import hmac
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
        print(f"  R2 upload failed for {key}: R2_ACCESS_KEY_ID / "
              "R2_SECRET_ACCESS_KEY not set", file=sys.stderr)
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
        detail = ""
        if hasattr(e, "read"):  # HTTPError: include R2's XML error body
            try:
                detail = " " + e.read()[:300].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
        print(f"  R2 upload failed for {key}: {e}{detail}", file=sys.stderr)
    return None


def make_webp(img, width, quality):
    """Resize a copy of the PIL image to `width` px wide and return WebP bytes."""
    im = img.convert("RGB")
    if im.width > width:
        im = im.resize((width, max(1, round(im.height * width / im.width))),
                       Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=quality)
    return buf.getvalue()


def enhance_image(img):
    """Non-generative restoration (user-approved 2026-12-05): descreen +
    denoise for near-grayscale scans, levels stretch, conservative 2x
    upscale, unsharp. No content is invented; color images keep their
    colors (levels are stretched on the luminance channel only)."""
    img = img.convert("RGB")
    gray = img.convert("L").convert("RGB")
    mean_diff = sum(ImageStat.Stat(ImageChops.difference(img, gray)).mean) / 3
    if mean_diff < 6:  # near-grayscale: full halftone treatment
        g = img.convert("L")
        g = g.filter(ImageFilter.MedianFilter(3))
        g = g.filter(ImageFilter.GaussianBlur(1.1))
        g = ImageOps.autocontrast(g, cutoff=1)
        out = g.convert("RGB")
    else:  # color: stretch luminance only
        ycbcr = img.convert("YCbCr")
        y, cb, cr = ycbcr.split()
        y = ImageOps.autocontrast(y, cutoff=1)
        out = Image.merge("YCbCr", (y, cb, cr)).convert("RGB")
    out = out.resize((out.width * 2, out.height * 2), Image.LANCZOS)
    return out.filter(ImageFilter.UnsharpMask(radius=2.2, percent=68,
                                              threshold=2))


def process_candidate(cand, seen_ids):
    """Download image, verify size with PIL, upload to R2, return state entry."""
    if cand["id"] in seen_ids or not title_is_photo(cand["title"]):
        return None
    if not cand.get("year"):
        # Undated items used to bypass the pre-1950 filter entirely.
        # "Verified photos with exact years" needs a year; skip them.
        print(f"  skip {cand['id']}: no year", file=sys.stderr)
        return None
    if cand["year"] > 1950:
        print(f"  skip {cand['id']}: not historical (year {cand['year']})",
              file=sys.stderr)
        return None
    try:
        raw = http_get(cand["image_url"], timeout=20, max_bytes=12_000_000,
                       deadline_s=40)
        img = Image.open(io.BytesIO(raw))
        w, h = img.size
    except Exception as e:  # noqa: BLE001
        print(f"  skip {cand['id']}: download/inspect failed: {e}", file=sys.stderr)
        return None
    if max(w, h) < 1000:
        print(f"  skip {cand['id']}: too small {w}x{h}", file=sys.stderr)
        return None
    # Prefer the full original over the preview thumb when it is a plain
    # JPEG at least as large (the untouched original stays linked in
    # image_url_original / source_url for provenance).
    orig_url = cand.get("image_url_original")
    if (orig_url and orig_url != cand["image_url"]
            and orig_url.lower().split("?")[0].endswith((".jpg", ".jpeg"))):
        try:
            img_o = Image.open(io.BytesIO(http_get(
                orig_url, timeout=20, max_bytes=12_000_000, deadline_s=40)))
            if max(img_o.size) >= max(w, h):
                img, w, h = img_o, img_o.size[0], img_o.size[1]
        except Exception:  # noqa: BLE001 - fall back to the preview silently
            pass
    if max(img.size) > 3000:  # keep stored originals bounded
        img.thumbnail((3000, 3000), Image.LANCZOS)
    w, h = img.size
    year = cand.get("year")
    key = f"{year or 'unknown'}/{slugify(cand['title'], cand['id'])}.jpg"
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=90)
    raw = buf.getvalue()
    r2_url = r2_upload(key, raw)
    # Foundation for the future map/search site: WebP thumbnail (400px,
    # for grids) + display image (1024px, for detail pages), stored
    # alongside the original in R2. Never backfill these later at scale.
    base = key.rsplit(".", 1)[0]
    thumb_url = display_url = None
    try:
        thumb_url = r2_upload(f"thumb/{base}.webp",
                              make_webp(img, 400, 80), "image/webp")
        display_url = r2_upload(f"disp/{base}.webp",
                                make_webp(img, 1024, 82), "image/webp")
    except Exception as e:  # noqa: BLE001
        print(f"  webp variants failed for {key}: {e}", file=sys.stderr)
    entry = dict(cand)
    entry.update({"width": w, "height": h, "r2_key": key, "r2_url": r2_url,
                  "thumb_url": thumb_url, "display_url": display_url,
                  "status": "candidate", "caption": None, "alt_text": None,
                  "fetched_at": datetime.now(timezone.utc).isoformat()})
    return entry


def fetch_loc(want):
    out = []
    for page in range(1, 6):
        url = ("https://www.loc.gov/photos/?fo=json&c=50"
               f"&sp={page}&at=results,pagination")
        try:
            data = get_json(url)
        except Exception as e:  # noqa: BLE001
            print(f"LOC page {page} failed: {e}", file=sys.stderr)
            break
        for r in data.get("results", []):
            if r.get("access_restricted"):
                continue
            item_url = r.get("url") or r.get("id")
            img = r.get("image_url")
            if isinstance(img, list):  # LOC sometimes returns a list of sizes
                img = img[-1] if img else None
            if isinstance(img, str) and img.startswith("["):
                parts = re.findall(r"https?://[^\s'\]\"]+", img)
                img = parts[-1] if parts else None
            if not img or not item_url:
                continue
            year, year_end = parse_year_range(r.get("date") or "")
            locs = r.get("location") or []
            out.append({
                "id": "loc-" + hashlib.sha1(item_url.encode()).hexdigest()[:10],
                "source": "loc",
                "title": (r.get("title") or "Untitled").strip(),
                "year": year, "year_end": year_end,
                "location": ", ".join(locs) if isinstance(locs, list) else str(locs),
                "source_name": "Library of Congress, Prints & Photographs Division",
                "license": "Public domain",
                "source_url": item_url,
                "image_url": img,
            })
            if len(out) >= want * 2:
                return out
    return out


def fetch_commons(want):
    out = []
    queries = [
        "street scene photograph -painting -drawing -poster -map",
        "city street photograph 1905 -painting -drawing",
        "market photograph 1910 -painting -drawing",
        "harbor photograph 1900 -painting -drawing",
    ]
    for q in queries:
        params = {
            "action": "query", "format": "json",
            "generator": "search", "gsrnamespace": 6, "gsrlimit": 50,
            "gsrsearch": q + " filetype:bitmap",
            "prop": "imageinfo", "iiprop": "url|size|extmetadata",
            "iiurlwidth": 1600,
        }
        url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
        try:
            data = get_json(url)
        except Exception as e:  # noqa: BLE001
            print(f"Commons search failed: {e}", file=sys.stderr)
            continue
        pages = (data.get("query") or {}).get("pages") or {}
        for p in pages.values():
            ii = (p.get("imageinfo") or [{}])[0]
            if not ii.get("url"):
                continue
            meta = ii.get("extmetadata") or {}
            lic = (meta.get("LicenseShortName") or {}).get("value", "")
            if not any(k in lic for k in ("Public domain", "CC0", "CC BY")):
                continue
            date_raw = (meta.get("DateTimeOriginal") or {}).get("value", "")
            year, year_end = parse_year_range(re.sub(r"<[^>]+>", " ", date_raw))
            title = re.sub(r"^File:", "", p.get("title", "")).rsplit(".", 1)[0]
            out.append({
                "id": "commons-" + hashlib.sha1(ii["url"].encode()).hexdigest()[:10],
                "source": "commons",
                "title": title.replace("_", " "),
                "year": year, "year_end": year_end,
                "location": "",
                "source_name": "Wikimedia Commons",
                "license": lic,
                "source_url": ii.get("descriptionurl", ""),
                # download the 1600px thumb (fast, still >=1000px long edge);
                # the full original stays linked as image_url_original
                "image_url": ii.get("thumburl") or ii["url"],
                "image_url_original": ii["url"],
            })
        if len(out) >= want * 2:
            break
    return out


def backfill_r2_url(item):
    """Re-upload a candidate whose first upload failed (r2_url is None).
    Downloads image_url again, uploads the original + WebP variants with
    the same key layout as process_candidate, and fills the URLs in place.
    Returns True on success."""
    try:
        raw = http_get(item["image_url"], timeout=20, max_bytes=12_000_000,
                       deadline_s=40)
        img = Image.open(io.BytesIO(raw))
        if max(img.size) > 3000:
            img.thumbnail((3000, 3000), Image.LANCZOS)
        year = item.get("year")
        key = f"{year or 'unknown'}/{slugify(item['title'], item['id'])}.jpg"
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=90)
        r2_url = r2_upload(key, buf.getvalue())
        if not r2_url:
            return False
        base = key.rsplit(".", 1)[0]
        item.update({"width": img.size[0], "height": img.size[1],
                     "r2_key": key, "r2_url": r2_url,
                     "thumb_url": r2_upload(f"thumb/{base}.webp",
                                            make_webp(img, 400, 80),
                                            "image/webp"),
                     "display_url": r2_upload(f"disp/{base}.webp",
                                              make_webp(img, 1024, 82),
                                              "image/webp")})
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  backfill failed for {item['id']}: {e}", file=sys.stderr)
        return False


def main():
    state = load_all()
    # Backfill first: items whose first upload failed never got a retry.
    for item in state["candidates"]:
        if not item.get("r2_url"):
            if backfill_r2_url(item):
                print(f"  backfilled r2 for {item['id']}")
    # Dedup must cover published too: once any channel publishes, mark()
    # moves the item to published, and a candidates-only set would re-fetch
    # it as a brand-new item on the next collect.
    seen = {c["id"] for c in state["candidates"] + state["published"]}
    need = TARGET_TOTAL - len(state["candidates"])
    if need <= 0:
        print(f"Already have {len(state['candidates'])} candidates; nothing to do.")
        return
    pool = fetch_loc(need) + fetch_commons(need)
    added = 0
    for cand in pool:
        if len(state["candidates"]) >= TARGET_TOTAL:
            break
        entry = process_candidate(cand, seen)
        if entry:
            state["candidates"].append(entry)
            seen.add(entry["id"])
            added += 1
            print(f"  + [{entry['source']}] {entry['title'][:60]} "
                  f"({entry['width']}x{entry['height']}, {entry.get('year')}) "
                  f"r2={'ok' if entry['r2_url'] else 'FAILED'}")
    save_all(state)
    print(f"Done. Added {added}; total candidates = {len(state['candidates'])}")


if __name__ == "__main__":
    main()
