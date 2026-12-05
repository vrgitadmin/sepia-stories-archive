# Sepia Stories — Archive & Publishing Pipeline

Verified historical photos with exact years and real stories — Streets · Everyday Life · Vanishing Trades · Journeys · Family Album.

This repository holds the publishing pipeline (GitHub Actions), the daily ledger, and the public archive site for **Sepia Stories** (@SepiaStoriesHQ). Original full-resolution photos live in a Cloudflare R2 bucket (`sepia-archive`); this repo stores only text: metadata, captions, and ledgers.

- `scripts/` — 01_fetch → 02_caption → 03_publish → 04_ledger
- `data/state.json` — candidate pool and pipeline state
- `ledger/` — daily JSON ledgers (`latest.json` + per-date snapshots)
- `site/` — static archive/museum site source (GitHub Pages)
