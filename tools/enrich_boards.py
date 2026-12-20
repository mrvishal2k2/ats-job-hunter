#!/usr/bin/env python3
"""Enrich ATS board catalogs with live hiring signals and employer domains.

Polite, resumable per-platform enricher that fetches list feeds (never N+1
detail calls by default) to:
1. Backfill missing ``company_name`` and ``domain`` in ``ats/<platform>.csv``
   (only filling blank fields, never deleting boards).
2. Write/merge ``data/board_signals.csv`` with ``open_jobs``,
   ``hiring_countries`` (inferred from actual open-job locations so US/global
   employers hiring in India are tagged ``IN``), ``has_remote``,
   ``departments``, and ``last_checked``.

Usage:
    python3 tools/enrich_boards.py --platform keka --max-boards 50
    python3 tools/enrich_boards.py --platform greenhouse --refresh-days 7
"""
from __future__ import annotations

import argparse
import csv
import html
import random
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Lock, Semaphore
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))
if str(PACK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "scripts"))

import run_batch  # noqa: E402
from source import signals  # noqa: E402

ATS_DIR = PACK_ROOT / "ats"
DEFAULT_SIGNALS_PATH = PACK_ROOT / "data" / "board_signals.csv"

SIGNAL_FIELDS = [
    "platform",
    "slug",
    "open_jobs",
    "hiring_countries",
    "has_remote",
    "departments",
    "last_checked",
]
ATS_FIELDS = ["platform", "slug", "company_name", "domain"]

_HOST_SEMS: Dict[str, Semaphore] = {}
_HOST_LOCK = Lock()


def _host_sem(host: str, per_host: int) -> Semaphore:
    with _HOST_LOCK:
        sem = _HOST_SEMS.get(host)
        if sem is None:
            sem = Semaphore(per_host)
            _HOST_SEMS[host] = sem
        return sem


def _platform_host(platform: str, slug: str) -> str:
    if slug.startswith("http"):
        return (urlparse(slug).hostname or platform).lower()
    if platform == "workday":
        parts = slug.split(".")
        if len(parts) >= 2:
            return f"{parts[0]}.{parts[1]}.myworkdayjobs.com".lower()
    if platform == "oracle" and "|" in slug:
        return slug.split("|", 1)[0].lower()
    if platform in {
        "applicantpro", "bamboohr", "beisen", "bizneo", "breezy", "careerplug", "catsone", "clearcompany", "cornerstone", "gupy", "hiringthing", "hrmos", "icims", "isolved", "jazzhr", "keka",
        "onlyfy", "onapply", "personio", "pinpoint", "recruitee", "recruiterbox", "softgarden", "successfactors", "talentio", "teamtailor", "ukg", "zohorecruit",
    }:
        return f"{platform}:{slug.lower()}"
    return platform


def load_signals(path: Path) -> Dict[tuple[str, str], dict]:
    if not path.exists():
        return {}
    existing: Dict[tuple[str, str], dict] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            plat = (row.get("platform") or "").strip().lower()
            slug = (row.get("slug") or "").strip()
            if not plat or not slug:
                continue
            existing[(plat, slug)] = {
                "platform": plat,
                "slug": slug,
                "open_jobs": (row.get("open_jobs") or "").strip(),
                "hiring_countries": (row.get("hiring_countries") or "").strip(),
                "has_remote": (row.get("has_remote") or "").strip(),
                "departments": (row.get("departments") or "").strip(),
                "last_checked": (row.get("last_checked") or "").strip(),
            }
    return existing


def write_signals(path: Path, records: Dict[tuple[str, str], dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = [records[k] for k in sorted(records.keys())]
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SIGNAL_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(ordered)
    tmp_path.replace(path)


def summarize_board_jobs(
    platform: str,
    slug: str,
    jobs: list,
    today_iso: str,
) -> tuple[dict, str, str]:
    """Compute a signal row plus best-effort company_name and domain from fetched jobs."""
    all_locs: list[str] = []
    dept_counts: Counter[str] = Counter()
    remote_flag = False
    company_name = ""

    for job in jobs:
        if not company_name:
            cname = (getattr(job, "company_name", None) or "").strip()
            if cname:
                company_name = cname
        locs = getattr(job, "locations", None) or []
        all_locs.extend(locs)
        dept = (getattr(job, "department", None) or "").strip()
        if dept:
            dept_counts[dept] += 1
        title = (getattr(job, "title", None) or "").lower()
        if getattr(job, "is_remote", False) or "remote" in title or any(
            "remote" in loc.lower() for loc in locs
        ):
            remote_flag = True

    countries = signals.infer_countries(all_locs)
    top_depts = [name for name, _ in dept_counts.most_common(12)]
    domain = signals.extract_domain_from_jobs(jobs)

    signal_row = {
        "platform": platform,
        "slug": slug,
        "open_jobs": str(len(jobs)),
        "hiring_countries": "|".join(countries),
        "has_remote": "true" if remote_flag else "false",
        "departments": "|".join(top_depts),
        "last_checked": today_iso,
    }
    return signal_row, company_name, domain


def _is_fresh(existing_row: Optional[dict], refresh_days: int, today: date) -> bool:
    if refresh_days <= 0 or not existing_row:
        return False
    raw = (existing_row.get("last_checked") or "").strip()
    if not raw:
        return False
    try:
        checked_date = date.fromisoformat(raw[:10])
    except ValueError:
        return False
    return (today - checked_date).days < refresh_days


_OG_SITE_NAME_RE_A = re.compile(
    r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
_OG_SITE_NAME_RE_B = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name["\']',
    re.I,
)


def _fetch_bamboohr_company_name(slug: str, session: requests.Session) -> str:
    try:
        r = session.get(
            f"https://{slug}.bamboohr.com/careers",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
            allow_redirects=True,
        )
        if r.status_code != 200:
            return ""
        m = _OG_SITE_NAME_RE_A.search(r.text) or _OG_SITE_NAME_RE_B.search(r.text)
        if not m:
            return ""
        name = html.unescape(m.group(1)).strip()
        return "" if name.lower() == "bamboohr" else name
    except requests.RequestException:
        return ""


def _walk_workday_facets(facets: list, loc_strings: list[str], dept_counts: Counter[str]) -> bool:
    """Walk Workday facet groups (including nested locationMainGroup) for locations, remote, depts."""
    remote_flag = False
    stack = [f for f in (facets or []) if isinstance(f, dict)]
    while stack:
        node = stack.pop(0)
        param = (node.get("facetParameter") or "").strip()
        param_low = param.lower()
        values = node.get("values") or []
        if not isinstance(values, list):
            continue
        if values and isinstance(values[0], dict) and "facetParameter" in values[0]:
            stack.extend(v for v in values if isinstance(v, dict))
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            desc = (item.get("descriptor") or "").strip()
            if not desc:
                continue
            cnt = item.get("count")
            count = int(cnt) if isinstance(cnt, int) else 1
            if param_low in ("locationhierarchy2", "remotetype") or "remote" in param_low:
                if "remote" in desc.lower() and count > 0:
                    remote_flag = True
            elif (
                param_low in ("locationhierarchy1", "locations")
                or "country" in param_low
                or "location" in param_low
            ):
                if count > 0:
                    loc_strings.append(desc)
                    if "remote" in desc.lower():
                        remote_flag = True
            elif param_low in ("jobfamilygroup", "jobfamily"):
                if count > 0:
                    dept_counts[desc] += count
    return remote_flag


def _summarize_workday_page0(
    slug: str, data: dict, today_iso: str
) -> Optional[tuple[dict, str, str]]:
    """Build a Workday signal row from page 0 + facets when sufficient."""
    total = data.get("total")
    page = data.get("jobPostings") or []
    facets = data.get("facets") or []
    if not isinstance(total, int):
        return None

    loc_strings: list[str] = []
    dept_counts: Counter[str] = Counter()
    remote_flag = _walk_workday_facets(facets, loc_strings, dept_counts)

    for jp in page:
        if not isinstance(jp, dict):
            continue
        ltxt = (jp.get("locationsText") or "").strip()
        if ltxt:
            loc_strings.append(ltxt)
            if "remote" in ltxt.lower():
                remote_flag = True

    # If there are more pages than page 0 AND facets gave us no location strings,
    # fall back to full pagination so we don't drop hiring_countries.
    if total > len(page) and not loc_strings:
        return None

    tenant = slug.split(".", 1)[0]
    countries = signals.infer_countries(loc_strings)
    top_depts = [name for name, _ in dept_counts.most_common(12)]
    sig_row = {
        "platform": "workday",
        "slug": slug,
        "open_jobs": str(total),
        "hiring_countries": "|".join(countries),
        "has_remote": "true" if remote_flag else "false",
        "departments": "|".join(top_depts),
        "last_checked": today_iso,
    }
    return sig_row, tenant, ""


def _enrich_workday_fast(
    slug: str, session: requests.Session, today_iso: str
) -> Optional[tuple[Optional[dict], str, str, str]]:
    """Try 1-request Workday enrichment via page 0 + facets; return None to fall back."""
    parts = slug.split(".")
    if len(parts) < 3:
        raise ValueError("workday slug must be tenant.shard.site")
    tenant, shard, site = parts[0], parts[1], ".".join(parts[2:])
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    r = session.post(
        f"{base}/jobs",
        json={"limit": 20, "offset": 0, "searchText": ""},
        headers={"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)", "Content-Type": "application/json"},
        timeout=30,
    )
    if r.status_code in (404, 422):
        return None, "", "", "miss"
    r.raise_for_status()
    data = r.json() or {}
    parsed = _summarize_workday_page0(slug, data, today_iso)
    if parsed is None:
        return None
    sig_row, cname, domain = parsed
    return sig_row, cname, domain, "ok"


def _enrich_one(
    platform: str,
    slug: str,
    per_host: int,
    today_iso: str,
    delay: float = 0.0,
    needs_name: bool = False,
) -> tuple[str, str, Optional[dict], str, str, str]:
    fetcher = run_batch.FETCHERS[platform]
    host_key = _platform_host(platform, slug)
    sem = _host_sem(host_key, per_host)
    last_exc: Optional[Exception] = None
    jobs = None
    for attempt in range(3):
        with sem:
            if delay > 0:
                time.sleep(delay)
            with requests.Session() as session:
                try:
                    if platform == "workday":
                        fast = _enrich_workday_fast(slug, session, today_iso)
                        if fast is not None:
                            sig_row, cname, domain, status = fast
                            return platform, slug, sig_row, cname, domain, status
                    jobs = fetcher(slug, session, fetch_details=False)
                    last_exc = None
                    break
                except requests.HTTPError as exc:
                    last_exc = exc
                    status = exc.response.status_code if exc.response is not None else None
                    if status not in (429, 500, 502, 503, 504) or attempt == 2:
                        break
                except (requests.Timeout, requests.ConnectionError) as exc:
                    last_exc = exc
                    if attempt == 2:
                        break
                except Exception as exc:
                    return platform, slug, None, "", "", f"error:{type(exc).__name__}"
        time.sleep(2.0 * (2**attempt))

    if last_exc is not None:
        return platform, slug, None, "", "", f"error:{type(last_exc).__name__}"
    if jobs is None:
        return platform, slug, None, "", "", "miss"
    sig_row, cname, domain = summarize_board_jobs(platform, slug, jobs, today_iso)
    if platform == "bamboohr" and needs_name and not cname:
        with sem:
            with requests.Session() as session:
                cname = _fetch_bamboohr_company_name(slug, session)
    return platform, slug, sig_row, cname, domain, "ok"


def _flush_ats_backfill(
    csv_path: Path, ats_rows: list[dict], backfill: Dict[str, tuple[str, str]]
) -> tuple[int, int]:
    if not backfill:
        return 0, 0
    names_filled = 0
    domains_filled = 0
    changed = False
    for row in ats_rows:
        slug = (row.get("slug") or "").strip()
        if slug not in backfill:
            continue
        cname, domain = backfill[slug]
        if not (row.get("company_name") or "").strip() and cname:
            row["company_name"] = cname
            names_filled += 1
            changed = True
        if not (row.get("domain") or "").strip() and domain:
            row["domain"] = domain
            domains_filled += 1
            changed = True
    backfill.clear()
    if changed:
        tmp_csv = csv_path.with_suffix(".csv.tmp")
        with tmp_csv.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=ATS_FIELDS, extrasaction="ignore", lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(ats_rows)
        tmp_csv.replace(csv_path)
    return names_filled, domains_filled


def enrich_platform(
    platform: str,
    signals_map: Dict[tuple[str, str], dict],
    max_boards: Optional[int] = None,
    seed: Optional[int] = None,
    workers: int = 6,
    per_host: int = 2,
    refresh_days: int = 0,
    delay: float = 0.0,
    update_ats: bool = True,
    dry_run: bool = False,
    signals_path: Optional[Path] = None,
    checkpoint_every: int = 250,
) -> dict[str, int]:
    csv_path = ATS_DIR / f"{platform}.csv"
    if not csv_path.exists():
        raise SystemExit(f"missing board CSV: {csv_path}")

    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        ats_rows = list(csv.DictReader(handle))

    today = datetime.now(timezone.utc).date()
    today_iso = today.isoformat()

    candidates = [
        row for row in ats_rows
        if (row.get("slug") or "").strip()
        and not _is_fresh(signals_map.get((platform, row["slug"].strip())), refresh_days, today)
    ]
    if max_boards is not None and max_boards >= 0 and len(candidates) > max_boards:
        if seed is not None:
            candidates = random.Random(seed).sample(candidates, max_boards)
        else:
            candidates = candidates[:max_boards]
    elif len(candidates) > 1:
        # Interleave across hosts so multi-site tenants (e.g. 295 Workday sites on one host)
        # do not monopolize the worker pool on consecutive rows.
        by_host: Dict[str, list[dict]] = {}
        for row in candidates:
            hk = _platform_host(platform, row["slug"].strip())
            by_host.setdefault(hk, []).append(row)
        interleaved: list[dict] = []
        idx = 0
        while len(interleaved) < len(candidates):
            progressed = False
            for bucket in by_host.values():
                if idx < len(bucket):
                    interleaved.append(bucket[idx])
                    progressed = True
            if not progressed:
                break
            idx += 1
        candidates = interleaved

    stats = Counter(
        total_rows=len(ats_rows),
        queued=len(candidates),
        skipped_fresh=len(ats_rows) - len(candidates),
        ok=0,
        miss=0,
        error=0,
        names_filled=0,
        domains_filled=0,
    )
    if not candidates:
        return dict(stats)

    backfill: Dict[str, tuple[str, str]] = {}
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [
                pool.submit(
                    _enrich_one,
                    platform,
                    row["slug"].strip(),
                    max(1, per_host),
                    today_iso,
                    delay,
                    update_ats and not (row.get("company_name") or "").strip(),
                )
                for row in candidates
            ]
            for done, fut in enumerate(as_completed(futures), start=1):
                plat, slug, sig_row, cname, domain, status = fut.result()
                if status == "ok" and sig_row is not None:
                    stats["ok"] += 1
                    if not dry_run:
                        signals_map[(plat, slug)] = sig_row
                    if cname or domain:
                        backfill[slug] = (cname, domain)
                elif status == "miss":
                    stats["miss"] += 1
                else:
                    stats["error"] += 1

                if done % 100 == 0 or done == len(candidates):
                    print(
                        f"[{platform}] enriched {done}/{len(candidates)} "
                        f"(ok={stats['ok']}, miss={stats['miss']}, err={stats['error']})",
                        file=sys.stderr,
                        flush=True,
                    )
                if (
                    not dry_run
                    and checkpoint_every > 0
                    and done % checkpoint_every == 0
                    and done < len(candidates)
                ):
                    if signals_path is not None:
                        write_signals(signals_path, signals_map)
                    if update_ats and backfill:
                        nf, df = _flush_ats_backfill(csv_path, ats_rows, backfill)
                        stats["names_filled"] += nf
                        stats["domains_filled"] += df
    finally:
        if not dry_run:
            if signals_path is not None and stats["ok"] > 0:
                write_signals(signals_path, signals_map)
            if update_ats and backfill:
                nf, df = _flush_ats_backfill(csv_path, ats_rows, backfill)
                stats["names_filled"] += nf
                stats["domains_filled"] += df

    return dict(stats)


def main() -> int:
    available = sorted(p.stem for p in ATS_DIR.glob("*.csv"))
    parser = argparse.ArgumentParser(
        description="Enrich ATS board lists with live open-job counts, hiring countries, and employer domains."
    )
    parser.add_argument(
        "--platform",
        action="append",
        default=[],
        help=f"platform key to enrich (repeatable; available: {', '.join(available)})",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="enrich all platforms (sequential per platform; use --refresh-days to resume)",
    )
    parser.add_argument("--max-boards", type=int, help="cap boards probed per platform")
    parser.add_argument("--seed", type=int, help="random seed when sampling with --max-boards")
    parser.add_argument("--workers", type=int, default=6, help="concurrent board workers (default: 6)")
    parser.add_argument("--per-host", type=int, default=2, help="max concurrent requests per host (default: 2)")
    parser.add_argument(
        "--refresh-days",
        type=int,
        default=0,
        help="skip boards checked within N days in board_signals.csv",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="optional sleep seconds inside each per-host request slot (e.g. 0.1)",
    )
    parser.add_argument(
        "--signals-only",
        action="store_true",
        help="write board_signals.csv without backfilling ats/<platform>.csv",
    )
    parser.add_argument(
        "--out-signals",
        default=str(DEFAULT_SIGNALS_PATH),
        help="path to board_signals.csv (default: data/board_signals.csv)",
    )
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=250,
        help="flush board_signals.csv every N completed boards (default: 250; 0 disables)",
    )
    parser.add_argument("--dry-run", action="store_true", help="probe without modifying any files")
    args = parser.parse_args()

    if not args.all and not args.platform:
        parser.error("specify --platform <key> or --all")

    targets = available if args.all else list(dict.fromkeys(p.lower().strip() for p in args.platform))
    unknown = [p for p in targets if p not in run_batch.FETCHERS]
    if unknown:
        raise SystemExit(f"unknown platform(s): {', '.join(unknown)}")

    signals_path = Path(args.out_signals)
    signals_map = load_signals(signals_path)
    total_ats_edits = 0

    for plat in targets:
        stats = enrich_platform(
            plat,
            signals_map,
            max_boards=args.max_boards,
            seed=args.seed,
            workers=args.workers,
            per_host=args.per_host,
            refresh_days=args.refresh_days,
            delay=args.delay,
            update_ats=not args.signals_only,
            dry_run=args.dry_run,
            signals_path=signals_path,
            checkpoint_every=args.checkpoint_every,
        )
        total_ats_edits += stats["names_filled"] + stats["domains_filled"]
        print(
            f"[{plat}] summary: queued={stats['queued']}, ok={stats['ok']}, "
            f"miss={stats['miss']}, err={stats['error']}, "
            f"names_filled={stats['names_filled']}, domains_filled={stats['domains_filled']}",
            file=sys.stderr,
        )
        if not args.dry_run:
            write_signals(signals_path, signals_map)

    if not args.dry_run:
        print(f"[done] wrote {len(signals_map)} board signals to {signals_path}", file=sys.stderr)
        if total_ats_edits > 0:
            print(
                "[note] ats/*.csv updated; run `python3 tools/build_pack.py` to refresh data/all_comp.*",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
