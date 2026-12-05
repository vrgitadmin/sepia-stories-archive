#!/usr/bin/env python3
"""03_publish — publishing step (SKELETON, Day 1).

Publishing is DISABLED in this phase: --dry-run prints the planned posts and
exits 0. Real posting (Bluesky Day 2, X after the OAuth gate opens) plugs in
behind the ENABLE_POSTING env flag, which must stay unset for now.
"""
import argparse
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "state.json")
SLOTS_PER_RUN = 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="print planned posts without sending anything")
    args = ap.parse_args()
    state = json.load(open(STATE_PATH))
    ready = [c for c in state["candidates"] if c.get("status") == "captioned"]
    if not args.dry_run and os.environ.get("ENABLE_POSTING") != "1":
        print("Posting is disabled (Day 1 skeleton). Use --dry-run. Nothing sent.")
        return
    plan = ready[:SLOTS_PER_RUN]
    if not plan:
        print("[dry-run] no captioned candidates ready to post.")
        return
    for c in plan:
        print(f"[dry-run] would post [{c['source']}] {c.get('year')} — {c['title'][:60]}")
        print(f"          image: {c.get('r2_url')}")
        print(f"          caption: {c.get('caption')}")
        print(f"          alt: {c.get('alt_text')}")
    print(f"[dry-run] {len(plan)} post(s) planned; nothing was published.")


if __name__ == "__main__":
    main()
