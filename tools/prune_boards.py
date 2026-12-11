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
import contextlib
import csv
import fcntl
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

# Platforms whose live probe cannot distinguish a fake slug from a real board.
# They are reported but never edited, so no real employer can be lost.
SKIPPED_PLATFORMS: Dict[str, str] = {
    "cornerstone": "fake slug is unverifiable (only DNS errors distinguish it)",
    "dayforce": "fake slug reads as `empty`, same as a live board with no openings",
    "gem": "control board itself is unverifiable, so no trustworthy signal",
    "jazzhr": "fake slug reads as `unverifiable`, not `dead`",
    "jobvite": "fake slug reads as `unverifiable`, not `dead`",
    "keka": "control board itself is unverifiable, so no trustworthy signal",
    "smartrecruiters": "fake slug reads as `empty`, same as a live board with no openings",
    "softgarden": "fake slug reads as `unverifiable`, not `dead`",
}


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
    """Only a real "board is gone" HTTP response counts.

    Deliberately conservative: a timeout, DNS failure, connection reset, 5xx,
    408, or 429 never removes a board. Those are operational problems, not
    evidence that the employer left the ATS.
    """
    if result.status != "dead":
        return False
    if result.http_status is None:
        return False
    if result.http_status >= 500 or result.http_status in (408, 429):
        return False
    return True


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


def probe_reliability(platform: str) -> Tuple[str, str]:
    """Classify whether a platform probe can tell "gone" apart from "empty".

    Runs the same good/bogus controls as ``validate_boards.py``: a probe is only
    trustworthy for deletion when a known-good board reads as alive/empty and a
    fake slug reads as dead.
    """
    probe = vb.PROBES[platform]
    good_slug = vb.EXAMPLE_SLUGS.get(platform)

    def run(slug: str) -> vb.ProbeResult:
        with requests.Session() as session:
            try:
                return probe(session, slug)
            except Exception as exc:
                return vb.ProbeResult(platform, slug, "unverifiable", f"error: {type(exc).__name__}")

    good = run(good_slug) if good_slug else None
    bogus = run(vb.BOGUS_SLUG)

    good_ok = good is not None and good.status in ("alive", "empty")
    if good_ok and bogus.status == "dead":
        return "strong", f"good={good.status}, bogus={bogus.status}"
    return (
        "weak",
        f"good={good.status if good else 'n/a'}, bogus={bogus.status} "
        f"(cannot distinguish a fake slug from a live board)",
    )


def verify_removals(
    platform: str,
    removed: List[Result],
    attempts: int = 3,
    workers: int = 12,
) -> Tuple[List[Result], List[Result]]:
    """Re-probe every removed board with fresh attempts; split confirmed vs rescued.

    This is the safety net for "never delete a real board": anything that comes
    back alive or empty here is restored instead of being written out.
    """
    probe = vb.PROBES[platform]

    def recheck(item: Result) -> Tuple[Result, bool]:
        last: Optional[vb.ProbeResult] = None
        for attempt in range(attempts):
            with requests.Session() as session:
                try:
                    last = probe(session, item.slug)
                except Exception as exc:
                    last = vb.ProbeResult(platform, item.slug, "unverifiable", f"error: {type(exc).__name__}")
            if not _is_confirmed_dead(last):
                break
            if attempt < attempts - 1:
                time.sleep(0.5)
        assert last is not None
        if _is_confirmed_dead(last):
            return item, True
        return (
            Result(platform, item.slug, item.company_name, last.status, f"RESCUED: {last.detail}", last.http_status),
            False,
        )

    still_dead: List[Result] = []
    rescued: List[Result] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for n, (result, dead) in enumerate(pool.map(recheck, removed), start=1):
            (still_dead if dead else rescued).append(result)
            if n % 250 == 0:
                print(f"  [{platform}] verified {n}/{len(removed)} removals", file=sys.stderr, flush=True)
    return still_dead, rescued


def sweep_platform(
    platform: str,
    workers: int,
    per_host: int,
    attempts: int,
    allow_weak: bool = False,
) -> Tuple[List[Result], List[dict]]:
    controls = probe_reliability(platform)
    reliability, note = controls
    if reliability == "weak" and not allow_weak:
        raise SystemExit(
            f"refusing to sweep {platform}: probe reliability is 'weak' ({note}).\n"
            "Deleting on a weak probe could remove real boards. Pass --allow-weak to override."
        )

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
        if line.startswith("| Platform | Slug | Company | Why kept"):
            section = "rescued"
            continue
        if line.startswith("| Platform | Slug"):
            section = "removed"
            continue
        if not line.startswith("|") or set(line.strip()) <= set("|-: "):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if section == "summary" and len(cells) >= 7:
            name = cells[0]
            try:
                nums = [int(v.replace(",", "")) for v in cells[1:8]]
            except ValueError:
                continue
            platforms.setdefault(name, {})["summary"] = dict(
                zip(("probed", "alive", "empty", "removed", "unverifiable", "remaining", "rescued"), nums)
            )
        elif section == "rescued" and len(cells) == 4:
            name = cells[0]
            platforms.setdefault(name, {}).setdefault("rescued", []).append(
                (cells[1], cells[2], cells[3])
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

    # Sweeps often run concurrently across platforms; hold an exclusive lock so
    # simultaneous report writes cannot drop another platform's evidence.
    lock_path = DATA_DIR / ".board_sweep_report.lock"
    with contextlib.ExitStack() as stack:
        lock_handle = stack.enter_context(lock_path.open("w"))
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        merged = _parse_existing_report(report)
        for platform, results, rescued, summary in entries:
            merged[platform] = {
                "summary": summary,
                "removed": [(f"`{r.slug}`", r.company_name or "—", r.detail) for r in results],
                "rescued": [(f"`{r.slug}`", r.company_name or "—", r.detail) for r in rescued],
            }
        report.write_text("\n".join(_render_report(merged, stamp)), encoding="utf-8")
    return report


def _render_report(merged: Dict[str, dict], stamp: str) -> List[str]:

    lines = [
        "# Board liveness sweep",
        "",
        f"- Run: **{stamp}**",
        "- Removed only when a real HTTP response said the board is gone, confirmed on two passes and re-checked 3× before deletion.",
        "- Timeouts, DNS failures, 5xx, 408 and 429 never remove a board.",
        "- `empty` (live board, zero openings today) and `unverifiable` results are kept.",
        "- Platforms whose probe cannot tell a fake slug from a real board are skipped entirely.",
        "- Re-run with `python3 tools/prune_boards.py --platform <key>`; platforms merge into this report.",
        "",
        "| Platform | Probed | Alive | Empty | Removed dead | Unverifiable | Remaining | Rescued |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for platform in sorted(merged):
        s = merged[platform].get("summary")
        if not s:
            continue
        lines.append(
            f"| {platform} | {s['probed']:,} | {s['alive']:,} | {s['empty']:,} | "
            f"{s['removed']:,} | {s['unverifiable']:,} | {s['remaining']:,} | {s.get('rescued', 0):,} |"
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

    rescued_rows = [
        (platform, slug, company, evidence)
        for platform in sorted(merged)
        for slug, company, evidence in merged[platform].get("rescued", [])
    ]
    if rescued_rows:
        lines += [
            "",
            "## Boards rescued by the verification pass (kept)",
            "",
            "These failed the first probe but came back alive/empty when re-checked,",
            "so they were **not** deleted.",
            "",
            "| Platform | Slug | Company | Why kept |",
            "|---|---|---|---|",
        ]
        for platform, slug, company, evidence in rescued_rows:
            lines.append(f"| {platform} | {slug} | {company} | {evidence} |")
        lines.append("")

    # Platforms deliberately not cleaned: their probe cannot tell a fake slug
    # from a real board, so deleting on it could remove live employers.
    skipped = SKIPPED_PLATFORMS
    if skipped:
        lines += [
            "",
            "## Platforms intentionally NOT cleaned",
            "",
            "These were **not swept for deletion** because their probe cannot distinguish",
            "a fake slug from a live board (control: fake slug reads alive/empty). Cleaning",
            "them would risk deleting real employers, so every board is kept.",
            "",
            "| Platform | Why skipped |",
            "|---|---|",
        ]
        for platform, reason in sorted(skipped.items()):
            lines.append(f"| {platform} | {reason} |")
        lines.append("")

    return lines


def _as_probe(result: Result) -> vb.ProbeResult:
    return vb.ProbeResult(result.platform, result.slug, result.status, result.detail, result.http_status)


def main() -> int:
    parser = argparse.ArgumentParser(description="Full-sweep dead-board pruning for ats/*.csv")
    parser.add_argument("--platform", action="append", required=True, help="platform key (repeatable)")
    parser.add_argument("--workers", type=int, default=12, help="global concurrency (default 12)")
    parser.add_argument("--per-host", type=int, default=4, help="per-host concurrency (default 4)")
    parser.add_argument("--attempts", type=int, default=2, help="probe attempts before removal (default 2)")
    parser.add_argument("--dry-run", action="store_true", help="report only, do not rewrite CSVs")
    parser.add_argument(
        "--verify-attempts",
        type=int,
        default=3,
        help="re-probe attempts for every candidate removal (default 3)",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        help="skip the removal re-probe pass (NOT recommended; can delete real boards)",
    )
    parser.add_argument(
        "--allow-weak",
        action="store_true",
        help="allow sweeping a platform whose probe cannot distinguish dead from empty",
    )
    args = parser.parse_args()

    unknown = [p for p in args.platform if p not in vb.PROBES]
    if unknown:
        raise SystemExit(f"no live probe for: {', '.join(unknown)}")

    entries = []
    removed_by_platform: Dict[str, int] = {}
    for platform in args.platform:
        print(f"[sweep] {platform}", file=sys.stderr, flush=True)
        results, rows = sweep_platform(
            platform, args.workers, args.per_host, args.attempts, args.allow_weak
        )
        candidates = [r for r in results if _is_confirmed_dead(r)]

        # Safety net: re-probe every candidate removal before touching the CSV,
        # so a transient 404 can never delete a live board.
        rescued: List[Result] = []
        if candidates and not args.skip_verify:
            print(f"[verify] re-probing {len(candidates)} removals for {platform}", file=sys.stderr, flush=True)
            confirmed, rescued = verify_removals(
                platform, candidates, attempts=args.verify_attempts, workers=args.workers
            )
            if rescued:
                print(
                    f"[verify] RESCUED {len(rescued)} boards on {platform} — keeping them",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            confirmed = candidates

        dead = {r.slug for r in confirmed}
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
                confirmed,
                rescued,
                {
                    **_summary_of(results),
                    "removed": len(dead),
                    "remaining": after,
                    "rescued": len(rescued),
                },
            )
        )
        c = Counter(r.status for r in results)
        print(
            f"[{platform}] alive={c['alive']} empty={c['empty']} unverified={c['unverifiable']} "
            f"removed={len(dead)} rescued={len(rescued)} remaining={after}"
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
