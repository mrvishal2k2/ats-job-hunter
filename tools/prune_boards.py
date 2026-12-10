#!/usr/bin/env python3
"""Full-sweep dead-board pruning for one or more ATS board lists.

Unlike ``validate_boards.py`` (which samples to *estimate* dead rates), this
tool probes **every** slug in ``ats/<platform>.csv`` and rewrites the file,
removing only boards that are confirmed gone.

Safety rules:
- A board is removed only when the live probe returns HTTP ``404``/``410``
  (or a DNS failure) on **both** attempts.
- ``empty`` boards are kept: a live board with zero openings today is still a
  valid target and may post again.
- ``unverifiable`` results (5xx, timeouts, non-JSON 200s) are kept and
  reported, never deleted.
- Writes a report next to the data so every removal is auditable.

Usage:
    python3 tools/prune_boards.py --platform lever --platform greenhouse
    python3 tools/prune_boards.py --platform lever --dry-run
"""
from __future__ import annotations

import argparse
import csv

import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Semaphore
from typing import Dict, List, Optional, Tuple

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_boards as vb  # noqa: E402

PACK_ROOT = Path(__file__).resolve().parents[1]
ATS_DIR = PACK_ROOT / "ats"
DATA_DIR = PACK_ROOT / "data"

CONFIRMED_DEAD = {"404", "410"}


@dataclass
class Result:
    platform: str
    slug: str
    company_name: str
    status: str
    detail: str
    http_status: Optional[int] = None
    attempts: int = 1


def _is_confirmed_dead(result: vb.ProbeResult) -> bool:
    """Only HTTP 404/410 or a DNS-style connection failure counts as gone."""
    if result.status != "dead":
        return False
    if result.http_status in (404, 410):
        return True
    return "connection_error" in result.detail or "NameResolution" in result.detail


def _probe_with_retry(
    platform: str,
    slug: str,
    company_name: str,
    session_factory,
    attempts: int = 2,
) -> Result:
    probe = vb.PROBES[platform]
    last: Optional[vb.ProbeResult] = None
    for n in range(1, attempts + 1):
        with session_factory() as session:
            try:
                last = probe(session, slug)
            except Exception as exc:  # probe already guards, but stay safe
                last = vb.ProbeResult(platform, slug, "unverifiable", f"error: {type(exc).__name__}")
        if last is not None and not _is_confirmed_dead(last):
            break
        if n < attempts:
            time.sleep(1.5)
    assert last is not None
    return Result(platform, slug, company_name, last.status, last.detail, last.http_status, attempts)


def sweep_platform(
    platform: str,
    workers: int,
    per_host: int,
    attempts: int,
) -> Tuple[List[Result], List[dict]]:
    path = ATS_DIR / f"{platform}.csv"
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    vb.GLOBAL_CONCURRENCY = workers
    vb.PER_HOST_CONCURRENCY = per_host
    vb._global_sem = Semaphore(workers)
    vb._host_sems = {}
    vb._host_lock = Lock()

    results: List[Result] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _probe_with_retry,
                platform,
                row["slug"],
                row.get("company_name") or "",
                requests.Session,
                attempts,
            ): row
            for row in rows
        }
        done = 0
        for future in as_completed(futures):
            results.append(future.result())
            done += 1
            if done % 250 == 0 or done == len(rows):
                print(f"  [{platform}] probed {done}/{len(rows)}", file=sys.stderr, flush=True)
    return results, rows


def _summary_of(results: List[Result]) -> Dict[str, int]:
    c = Counter(r.status for r in results)
    return {
        "probed": len(results),
        "alive": c["alive"],
        "empty": c["empty"],
        "removed": sum(1 for r in results if _is_confirmed_dead(_as_probe(r))),
        "unverifiable": c["unverifiable"],
    }


def _parse_existing_report(path: Path) -> Dict[str, dict]:
    """Read a previous report so sweeping platforms separately keeps all evidence."""
    if not path.exists():
        return {}
    platforms: Dict[str, dict] = {}
    section = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("| Platform | Probed"):
            section = "summary"
            continue
        if line.startswith("| Platform | Slug"):
            section = "removed"
            continue
        if not line.startswith("|") or set(line.strip()) <= set("|-: "):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if section == "summary" and len(cells) == 7:
            name = cells[0]
            try:
                nums = [int(v.replace(",", "")) for v in cells[1:]]
            except ValueError:
                continue
            platforms.setdefault(name, {})["summary"] = dict(
                zip(("probed", "alive", "empty", "removed", "unverifiable", "remaining"), nums)
            )
        elif section == "removed" and len(cells) == 4:
            name = cells[0]
            platforms.setdefault(name, {}).setdefault("removed", []).append(
                (cells[1], cells[2], cells[3])
            )
    return platforms


def write_report(entries: List[Tuple[str, List[Result], Dict[str, int]]], removed_by_platform: Dict[str, int]) -> Path:
    """Write the merged sweep report.

    `entries` carries ``(platform, removed_results, summary)`` where `summary`
    holds the exact counters for that run (probed/alive/empty/removed/
    unverifiable/remaining). Summaries are passed explicitly so a report can be
    rebuilt from a known-good sweep without re-probing.
    """
    DATA_DIR.mkdir(exist_ok=True)
    report = DATA_DIR / "board_sweep_report.md"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    merged = _parse_existing_report(report)
    for platform, results, summary in entries:
        merged[platform] = {
            "summary": summary,
            "removed": [(f"`{r.slug}`", r.company_name or "—", r.detail) for r in results],
        }

    lines = [
        "# Board liveness sweep",
        "",
        f"- Run: **{stamp}**",
        "- Removed only when HTTP `404`/`410` (or DNS failure) was seen on both attempts.",
        "- `empty` (live board, zero openings today) and `unverifiable` results are kept.",
        "- Re-run with `python3 tools/prune_boards.py --platform <key>`; platforms merge into this report.",
        "",
        "| Platform | Probed | Alive | Empty | Removed dead | Unverifiable | Remaining |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for platform in sorted(merged):
        s = merged[platform].get("summary")
        if not s:
            continue
        lines.append(
            f"| {platform} | {s['probed']:,} | {s['alive']:,} | {s['empty']:,} | "
            f"{s['removed']:,} | {s['unverifiable']:,} | {s['remaining']:,} |"
        )
    lines += [
        "",
        "## Removed boards",
        "",
        "| Platform | Slug | Company | Evidence |",
        "|---|---|---|---|",
    ]
    total_removed = 0
    for platform in sorted(merged):
        for slug, company, evidence in merged[platform].get("removed", []):
            lines.append(f"| {platform} | {slug} | {company} | {evidence} |")
            total_removed += 1
    lines += ["", f"Total boards removed: **{total_removed:,}**", ""]
    report.write_text("\n".join(lines), encoding="utf-8")
    return report


def _as_probe(result: Result) -> vb.ProbeResult:
    return vb.ProbeResult(result.platform, result.slug, result.status, result.detail, result.http_status)


def main() -> int:
    parser = argparse.ArgumentParser(description="Full-sweep dead-board pruning for ats/*.csv")
    parser.add_argument("--platform", action="append", required=True, help="platform key (repeatable)")
    parser.add_argument("--workers", type=int, default=12, help="global concurrency (default 12)")
    parser.add_argument("--per-host", type=int, default=4, help="per-host concurrency (default 4)")
    parser.add_argument("--attempts", type=int, default=2, help="probe attempts before removal (default 2)")
    parser.add_argument("--dry-run", action="store_true", help="report only, do not rewrite CSVs")
    args = parser.parse_args()

    unknown = [p for p in args.platform if p not in vb.PROBES]
    if unknown:
        raise SystemExit(f"no live probe for: {', '.join(unknown)}")

    entries = []
    removed_by_platform: Dict[str, int] = {}
    for platform in args.platform:
        print(f"[sweep] {platform}", file=sys.stderr, flush=True)
        results, rows = sweep_platform(platform, args.workers, args.per_host, args.attempts)
        dead = {r.slug for r in results if _is_confirmed_dead(r)}
        removed_by_platform[platform] = len(dead)

        if dead and not args.dry_run:
            kept = [row for row in rows if row["slug"] not in dead]
            path = ATS_DIR / f"{platform}.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\n")
                writer.writeheader()
                writer.writerows(kept)
            after = len(kept)
        else:
            after = len(rows) - len(dead)

        entries.append(
            (
                platform,
                [r for r in results if _is_confirmed_dead(r)],
                {
                    **_summary_of(results),
                    "remaining": after,
                },
            )
        )
        c = Counter(r.status for r in results)
        print(
            f"[{platform}] alive={c['alive']} empty={c['empty']} dead={c['unverifiable']} "
            f"removed={len(dead)} remaining={after}"
            + (" (dry-run)" if args.dry_run else ""),
            file=sys.stderr,
            flush=True,
        )

    report = write_report(entries, removed_by_platform)
    print(f"[report] {report}", file=sys.stderr)
    print(f"[done] removed {sum(removed_by_platform.values())} boards total", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
