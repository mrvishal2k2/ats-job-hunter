# Contributing to ATS Job Hunter

Thank you for helping improve `ats-job-hunter`!

## Architecture & Source of Truth

Most files in this repository are **generated** from vendored sources so the standalone scripts and markdown docs never drift out of sync:

- `source/fetchers.py` — canonical implementations of all `fetch_<platform>` scrapers
- `source/schema.py` — canonical `Job` dataclass
- `ats/<platform>.csv` — per-ATS board lists (`platform,slug,company_name,domain`)
- `tools/build_pack.py` — holds `PLATFORMS` metadata and generates `SKILL.md`, `manifest.json`, `skills/*_scraper.md`, `scripts/*_scraper.py`, and `data/all_comp.*`

**Do not hand-edit generated files** (`SKILL.md`, `manifest.json`, `skills/*_scraper.md`, `scripts/<platform>_scraper.py`, or `data/all_comp.*`). Edit `source/fetchers.py`, `ats/*.csv`, or `tools/build_pack.py`, then regenerate:

```bash
python3 tools/build_pack.py --docs-only   # regenerate SKILL.md, manifest.json, skills/, scripts/
python3 tools/build_pack.py               # full rebuild including data/all_comp.{csv,jsonl}
```

## Adding or Updating an ATS Scraper

1. Implement or update `fetch_<platform>(slug, session, fetch_details=False, with_descriptions=False)` in `source/fetchers.py`.
2. Add or update the platform entry in `PLATFORMS` (and `SAMPLES` / `EXTRA_FUNCTIONS` if applicable) inside `tools/build_pack.py`.
3. Add the matching `ats/<platform>.csv` board list (columns: `platform,slug,company_name,domain`) and wire the platform into `FETCHERS` in `scripts/run_batch.py`.
4. Regenerate with `python3 tools/build_pack.py` and run syntax/smoke checks:
   ```bash
   python3 -m py_compile source/*.py tools/*.py scripts/*.py
   python3 scripts/<platform>_scraper.py <sample_slug> --max-jobs 3
   ```

## Board Validation & Scraping Rules

- Use `tools/validate_boards.py` to run offline structural checks and sampled live probes before submitting board list additions.
- Use `tools/prune_boards.py --platform <key>` for a full-sweep dead-board cleanup. It is deliberately conservative:
  - a board is removed only when a **real HTTP response** says it is gone (timeouts, DNS failures, 5xx, 408 and 429 never remove anything);
  - every candidate removal is re-probed **3 more times** before the CSV is written;
  - platforms whose probe cannot tell a fake slug from a real board are **skipped entirely** (see the report's "Platforms intentionally NOT cleaned" section);
  - per-board evidence is written to `data/board_sweep_report.md`.
- After a sweep, run `python3 tools/verify_removals.py --base <git-ref>`: it replays every removed slug through the **real scrapers** in `source/fetchers.py` and restores anything still readable. This caught 35 live Ashby boards and 84 live iCIMS boards that the probes had wrongly flagged.
- Re-run `python3 tools/build_pack.py` afterwards so `manifest.json`, `README.md`, `SKILL.md`, and `data/all_comp.*` pick up the new counts.
- Only query **public, unauthenticated employer career-site feeds**. Never add logins, credential stuffing, CAPTCHA bypasses, or private/aggregator scraping.
- Keep batch runs sequential and preserve polite 50 ms sleeps between detail requests.

## License

By contributing, you agree that your contributions will be licensed under the [Apache License, Version 2.0](LICENSE).
