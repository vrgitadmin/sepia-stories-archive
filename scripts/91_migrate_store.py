#!/usr/bin/env python3
"""91_migrate_store — one-off migration (2026-12-05, user-approved):
single-file state.json -> one file per item under data/items/, with a
per-channel "channels" dict replacing the flat status/publications:
  channels.<platform> = {status, post_id, url, at, error[, via]}
Platforms: x, bluesky, pinterest, site (site = listed on the archive
site). The legacy "status" string is kept for backward compatibility.
data/state.json remains as a generated mirror via _store.save_all.
"""
import json
import os

from _store import save_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")
PLATFORMS = ("x", "bluesky", "pinterest")


def default_channels(item):
    ch = {p: {"status": "pending", "post_id": None, "url": None,
              "at": None, "error": None} for p in PLATFORMS}
    ch["site"] = {"status": "listed", "url": None}
    for pub in item.pop("publications", None) or []:
        plat = pub.get("platform")
        if plat in ch:
            ch[plat] = {"status": "published", "post_id": None,
                        "url": pub.get("url"), "at": pub.get("at"),
                        "via": pub.get("via"), "error": None}
    return ch


def main():
    state = json.load(open(STATE_PATH))
    n = 0
    for lst in ("candidates", "published"):
        for item in state.get(lst, []):
            if "channels" not in item:
                item["channels"] = default_channels(item)
            item["list"] = lst
            n += 1
    save_all(state)
    print(f"Migrated {n} items "
          f"(candidates={len(state.get('candidates', []))}, "
          f"published={len(state.get('published', []))})")


if __name__ == "__main__":
    main()
