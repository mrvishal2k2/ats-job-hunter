"""Standalone ADP Workforce Now scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python adp_scraper.py <slug>
    python adp_scraper.py <slug> --details --out adp_jobs.jsonl
    python adp_scraper.py --input-csv "$SKILL_DIR/ats/adp.csv" --max-boards 5
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

@dataclass
class Job:
    platform: str
    company_slug: str
    company_name: str | None
    job_id: str
    title: str
    department: str | None = None
    locations: list[str] = field(default_factory=list)
    is_remote: bool | None = False
    employment_type: str | None = None
    apply_url: str = ""
    posted_at: str | None = None
    description: str | None = None
    scraped_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

JOB_FIELDS = [
    "platform",
    "company_slug",
    "company_name",
    "job_id",
    "title",
    "department",
    "locations",
    "is_remote",
    "employment_type",
    "apply_url",
    "posted_at",
    "description",
    "scraped_at",
]

PLATFORM = "adp"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_adp(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    if "/" not in slug:
        raise ValueError("adp slug must be cid/ccId")
    cid, cc_id = slug.split("/", 1)
    jobs: list[Job] = []
    seen: set[str] = set()
    skip = 0
    page_size = 20
    empty_pages = 0
    while skip < 1000:
        url = (
            "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/"
            f"staffing/v1/job-requisitions?cid={cid}&ccId={cc_id}&lang=en_US"
            f"&$top={page_size}&$skip={skip}"
        )
        r = session.get(url, headers={**UA, "Accept": "application/json"}, timeout=30)
        if r.status_code in (400, 404):
            if skip == 0:
                return None
            break
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            if skip == 0:
                return None
            break
        total = ((data.get("meta") or {}).get("totalNumber"))
        reqs = data.get("jobRequisitions") or []
        if not reqs:
            empty_pages += 1
            if not isinstance(total, int) or skip + page_size >= total or empty_pages >= 2:
                break
            skip += page_size
            continue
        empty_pages = 0
        for j in reqs:
            if not isinstance(j, dict):
                continue
            item_id = str(j.get("itemID") or j.get("clientRequisitionID") or "").strip()
            title = (j.get("requisitionTitle") or "").strip()
            if not item_id or not title or item_id in seen:
                continue
            seen.add(item_id)
            locations: list[str] = []
            for loc in j.get("requisitionLocations") or []:
                if not isinstance(loc, dict):
                    continue
                nc = loc.get("nameCode") if isinstance(loc.get("nameCode"), dict) else {}
                short = (nc.get("shortName") or "").strip()
                if short:
                    locations.append(short)
                else:
                    addr = loc.get("address") if isinstance(loc.get("address"), dict) else {}
                    csub = addr.get("countrySubdivisionLevel1") if isinstance(addr.get("countrySubdivisionLevel1"), dict) else {}
                    parts = [
                        str(x).strip()
                        for x in (addr.get("cityName"), csub.get("codeValue"), addr.get("countryCode"))
                        if x and str(x).strip()
                    ]
                    if parts:
                        locations.append(", ".join(parts))
            wl = j.get("workLevelCode") if isinstance(j.get("workLevelCode"), dict) else {}
            jobs.append(
                Job(
                    platform="adp",
                    company_slug=slug,
                    company_name=None,
                    job_id=item_id,
                    title=title,
                    department=None,
                    locations=locations,
                    is_remote="remote" in title.lower() or any("remote" in l.lower() for l in locations),
                    employment_type=(wl.get("shortName") or "").strip() or None,
                    apply_url=(
                        "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
                        f"?cid={cid}&ccId={cc_id}&jobId={j.get('clientRequisitionID') or item_id}&lang=en_US"
                    ),
                    posted_at=j.get("postDate"),
                    description=None,
                    scraped_at=_now(),
                )
            )
        # ADP may suppress individual rows inside a $top=20 slice (returning 19
        # visible items with meta.totalNumber=89); advance by page_size so we
        # neither abort on page 1 nor re-fetch overlapping rows.
        skip += page_size
        if isinstance(total, int):
            if skip >= total:
                break
        elif len(reqs) < page_size:
            break
    return jobs


def _make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(UA)
    return session


def _read_slugs(path: str, column: str) -> list[str]:
    slugs: list[str] = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            slug = (row.get(column) or "").strip()
            if slug:
                slugs.append(slug)
    return slugs


def _flatten_row(job: Job) -> dict:
    row = job.to_dict()
    row["locations"] = " | ".join(row.get("locations") or [])
    return row


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scrape public ADP Workforce Now job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more ADP Workforce Now board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/adp.csv)",
    )
    parser.add_argument("--column", default="slug", help="CSV column containing the slug (default: slug)")
    parser.add_argument("--out", default="-", help="output path; use - for stdout (default: -)")
    parser.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    parser.add_argument(
        "--details",
        action="store_true",
        help="hydrate descriptions and/or resolve multi-location postings where the platform supports it",
    )
    parser.add_argument("--max-boards", type=int, help="stop after N boards")
    parser.add_argument(
        "--max-jobs",
        type=int,
        help="cap jobs written per board (0 = unlimited; the board fetch still completes; use a small board for a quick test)",
    )
    args = parser.parse_args()

    slugs = list(args.slugs)
    if args.input_csv:
        slugs.extend(_read_slugs(args.input_csv, args.column))
    slugs = list(dict.fromkeys(slug.strip() for slug in slugs if slug.strip()))
    if not slugs:
        parser.error("provide at least one slug or --input-csv")
    if args.max_boards:
        slugs = slugs[: args.max_boards]

    session = _make_session()
    if args.out == "-":
        out = sys.stdout
    else:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out = out_path.open("w", encoding="utf-8", newline="")
    writer = None
    if args.format == "csv":
        writer = csv.DictWriter(out, fieldnames=JOB_FIELDS, lineterminator="\n")
        writer.writeheader()

    boards_ok = 0
    boards_failed = 0
    total_jobs = 0
    try:
        for index, slug in enumerate(slugs, 1):
            print(f"[{index}/{len(slugs)}] {slug}", file=sys.stderr, flush=True)
            try:
                jobs = fetch_adp(
                    slug,
                    session,
                    fetch_details=args.details,
                    with_descriptions=args.details,
                )
            except Exception as exc:  # network/parse failures should not kill a batch
                boards_failed += 1
                print(f"[error] {slug}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                continue
            if jobs is None:
                boards_failed += 1
                print(f"[miss] {slug}: board not found", file=sys.stderr, flush=True)
                continue
            if args.max_jobs:
                jobs = jobs[: args.max_jobs]
            for job in jobs:
                if writer is not None:
                    writer.writerow(_flatten_row(job))
                else:
                    out.write(json.dumps(job.to_dict(), ensure_ascii=False) + "\n")
            total_jobs += len(jobs)
            boards_ok += 1
            print(f"[ok] {slug}: {len(jobs)} jobs (total {total_jobs})", file=sys.stderr, flush=True)
    finally:
        if out is not sys.stdout:
            out.close()

    print(
        f"[done] boards={boards_ok} ok, {boards_failed} failed/missing, jobs={total_jobs}",
        file=sys.stderr,
    )
    return 0 if boards_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
