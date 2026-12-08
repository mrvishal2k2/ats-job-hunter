"""Standalone Rippling scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python rippling_scraper.py <slug>
    python rippling_scraper.py <slug> --details --out rippling_jobs.jsonl
    python rippling_scraper.py --input-csv "$SKILL_DIR/ats/rippling.csv" --max-boards 5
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

PLATFORM = "rippling"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_rippling(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    if isinstance(data, dict):
        if data.get("error_code"):
            return []
        items = data.get("items") or data.get("jobs") or []
    else:
        items = data if isinstance(data, list) else []
    jobs = []
    for j in items:
        title = (j.get("name") or j.get("title") or "").strip()
        loc = j.get("location") or j.get("workLocation")
        if isinstance(loc, dict):
            loc = loc.get("name") or loc.get("label") or loc.get("city")
        dept = j.get("department")
        if isinstance(dept, dict):
            dept = dept.get("label") or dept.get("name") or dept.get("id")
        remote_locs = [
            l for l in (j.get("locations") or [])
            if isinstance(l, dict) and l.get("isRemote")
        ]
        apply_url = j.get("url") or j.get("hostedUrl") or ""
        jobs.append(
            Job(
                platform="rippling",
                company_slug=slug,
                company_name=None,
                job_id=str(j.get("uuid") or j.get("id") or ""),
                title=title,
                department=dept,
                locations=[loc] if loc else [],
                is_remote=bool(remote_locs) or (isinstance(loc, str) and "remote" in loc.lower()),
                apply_url=apply_url,
                posted_at=j.get("postedAt") or j.get("createdAt") or j.get("publishDate"),
                description=None,
                scraped_at=_now(),
            )
        )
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
        description="Scrape public Rippling job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Rippling board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/rippling.csv)",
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
                jobs = fetch_rippling(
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
