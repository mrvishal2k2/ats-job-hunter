"""Restore any board that a real scraper can still read.

The probe decides what to delete; this pass independently replays every removed
slug through source/fetchers.py (the code users actually run) and puts back
anything that returns a non-None result.
"""
from __future__ import annotations

import csv
import random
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
    base = sys.argv[1] if len(sys.argv) > 1 else "6564a9e"
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 12
    total_restored = 0
    for platform in PLATFORMS:
        removed, old_rows, current = removed_for(platform, base)
        if not removed:
            print(f"{platform:14} no removals vs {base}")
            continue
        with ThreadPoolExecutor(max_workers=workers) as pool:
            verdicts = list(pool.map(lambda r: (r, probe_one(platform, r["slug"])), removed))
        live = [r for r, v in verdicts if v == "live"]
        unknown = [r for r, v in verdicts if v == "unknown"]
        print(
            f"{platform:14} removed={len(removed):5,} still_gone={len(removed)-len(live)-len(unknown):5,} "
            f"RESTORE={len(live):4,} unknown={len(unknown):4,}",
            flush=True,
        )
        if live:
            total_restored += len(live)
            merged = sorted(list(current) + live, key=lambda x: x["slug"])
            fields = list(old_rows[0].keys())
            with (ATS / f"{platform}.csv").open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
                w.writeheader()
                w.writerows(merged)
            with (PACK / "data" / "sweep_restored.csv").open("a", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh, lineterminator="\n")
                for r in live:
                    w.writerow([platform, r["slug"], r.get("company_name", "")])
    print(f"\nTOTAL RESTORED: {total_restored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
