"""_store — storage layer for the Sepia archive.

Source of truth: data/items/<id>.json (one file per item, each carrying
a "list" field: "candidates" | "published", and a per-channel
"channels" dict). data/state.json is a GENERATED aggregate mirror
written by save_all for convenience/debugging — never edit it by hand.

All pipeline scripts must go through load_all / save_all / save_item
so the backend can later move (e.g. to Cloudflare D1 when submission
webhooks introduce concurrent writers) without touching business logic.
"""
import glob
import json
import os
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ITEMS_DIR = os.path.join(ROOT, "data", "items")
STATE_PATH = os.path.join(ROOT, "data", "state.json")
LISTS = ("candidates", "published")


def load_all():
    items = []
    for p in sorted(glob.glob(os.path.join(ITEMS_DIR, "*.json"))):
        with open(p) as f:
            items.append(json.load(f))
    state = {lst: [] for lst in LISTS}
    for item in items:
        state.get(item.get("list", "candidates"), state["candidates"]).append(item)
    return state


def save_all(state):
    os.makedirs(ITEMS_DIR, exist_ok=True)
    keep = set()
    for lst in LISTS:
        for item in state.get(lst, []):
            item["list"] = lst
            path = os.path.join(ITEMS_DIR, item["id"] + ".json")
            with open(path, "w") as f:
                json.dump(item, f, ensure_ascii=False, indent=2)
            keep.add(path)
    for p in glob.glob(os.path.join(ITEMS_DIR, "*.json")):
        if p not in keep:
            os.remove(p)
    mirror = {"version": 2,
              "updated_at": datetime.now(timezone.utc).isoformat(),
              "candidates": state.get("candidates", []),
              "published": state.get("published", [])}
    with open(STATE_PATH, "w") as f:
        json.dump(mirror, f, ensure_ascii=False, indent=2)


def save_item(item):
    """Persist a single item (used by publishers) and refresh the mirror."""
    state = load_all()
    lst = item.get("list", "candidates")
    arr = state[lst]
    for idx, old in enumerate(arr):
        if old["id"] == item["id"]:
            arr[idx] = item
            break
    else:
        arr.append(item)
    save_all(state)
