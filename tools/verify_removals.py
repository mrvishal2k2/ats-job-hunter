"""Restore any board that a real scraper can still read.

The probes in ``validate_boards.py`` decide what to delete; this pass
independently replays every removed slug through ``source/fetchers.py`` (the
code users actually run) and puts back anything that still returns data.

This is the last line of defence against a probe bug deleting a live employer.
It has caught real false positives twice, so run it after every prune.

Only meaningful for platforms whose fetcher returns ``None`` for a dead board.
Fetchers that answer ``[]`` for an unknown board (e.g. smartrecruiters, gem,
keka) cannot act as an oracle; verify those with the platform's own public
page signal instead.

Usage:
    python3 tools/verify_removals.py --base <git-ref> [--platform ashby ...]
    python3 tools/verify_removals.py --base <git-ref> --log data/restored_boards.csv
"""
from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK))

import requests  # noqa: E402
from source import fetchers as f  # noqa: E402

ATS = PACK / "ats"
FETCH = {k[6:]: getattr(f, k) for k in dir(f) if k.startswith("fetch_")}
LOCAL = threading.local()

# Platforms where the fetcher returns None for a board that no longer exists.
PLATFORMS = [
    "ashby", "bamboohr", "breezy", "greenhouse", "herp", "icims", "join",
    "lever", "personio", "pinpoint", "recruitee", "recruiterbox", "rippling",
    "teamtailor", "workable", "workday",
]


def session() -> requests.Session:
    if not hasattr(LOCAL, "s"):
        s = requests.Session()
        s.headers.update(f.UA)
        LOCAL.s = s
    return LOCAL.s


def probe_one(platform: str, slug: str) -> str:
    """Return 'live' if the scraper still reads data, else 'gone'."""
    for attempt in range(3):
        try:
            result = FETCH[platform](slug, session())
            return "live" if result is not None else "gone"
        except Exception:
            if attempt == 2:
                return "unknown"
            time.sleep(0.4)
    return "unknown"


def removed_for(platform: str, base: str):
    old = list(
        csv.DictReader(
            subprocess.run(
                ["git", "show", f"{base}:ats/{platform}.csv"],
                capture_output=True, text=True, cwd=PACK,
            ).stdout.splitlines()
        )
    )
    current_rows = list(csv.DictReader((ATS / f"{platform}.csv").open(encoding="utf-8")))
    current = {r["slug"] for r in current_rows}
    return [r for r in old if r["slug"] not in current], old, current_rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay board removals through the real scrapers.")
    parser.add_argument("--base", required=True, help="git ref the removals are measured against")
    parser.add_argument("--workers", type=int, default=12, help="concurrency (default 12)")
    parser.add_argument("--platform", action="append", default=[], help="limit to platform(s)")
    parser.add_argument("--log", help="append restored boards to this CSV")
    args = parser.parse_args()

    platforms = args.platform or PLATFORMS
    unknown = [p for p in platforms if p not in FETCH]
    if unknown:
        raise SystemExit(f"no fetcher for: {', '.join(unknown)}")

    logged_header = False
    if args.log:
        path = Path(args.log)
        logged_header = path.exists() and path.stat().st_size > 0

    total_restored = 0
    for platform in platforms:
        removed, old_rows, current = removed_for(platform, args.base)
        if not removed:
            print(f"{platform:14} no removals vs {args.base}")
            continue
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            verdicts = list(pool.map(lambda r: (r, probe_one(platform, r["slug"])), removed))
        live = [r for r, v in verdicts if v == "live"]
        unknown_count = sum(1 for _r, v in verdicts if v == "unknown")
        print(
            f"{platform:14} removed={len(removed):5,} "
            f"still_gone={len(removed) - len(live) - unknown_count:5,} "
            f"RESTORE={len(live):4,} unknown={unknown_count:4,}",
            flush=True,
        )
        if live:
            total_restored += len(live)
            merged = sorted(list(current) + live, key=lambda x: x["slug"])
            fields = list(old_rows[0].keys())
            with (ATS / f"{platform}.csv").open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
                writer.writeheader()
                writer.writerows(merged)
            if args.log:
                with Path(args.log).open("a", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh, lineterminator="\n")
                    if not logged_header:
                        writer.writerow(["platform", "slug", "company_name", "restored_against"])
                        logged_header = True
                    for row in live:
                        writer.writerow([platform, row["slug"], row.get("company_name", ""), args.base])
    print(f"\nTOTAL RESTORED: {total_restored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
