"""Standalone Manatal scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python manatal_scraper.py <slug>
    python manatal_scraper.py <slug> --details --out manatal_jobs.jsonl
    python manatal_scraper.py --input-csv "$SKILL_DIR/ats/manatal.csv" --max-boards 5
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

PLATFORM = "manatal"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _detail_sleep():
    time.sleep(0.05)

def fetch_manatal(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs: list[Job] = []
    seen: set[str] = set()
    for page in range(1, 51):
        if page > 1:
            _detail_sleep()
        url = f"https://www.careers-page.com/api/v1.0/c/{slug}/jobs/"
        r = None
        for attempt in range(2):
            r = session.get(
                url,
                params={"page": page, "page_size": 50},
                headers={**UA, "Accept": "application/json"},
                timeout=30,
            )
            if r.status_code in (403, 429) and attempt == 0:
                time.sleep(0.5)
                continue
            break
        assert r is not None
        if r.status_code == 404:
            if page == 1:
                return None
            break
        if r.status_code in (403, 429) and page > 1:
            print(
                f"[warn] manatal:{slug}: HTTP {r.status_code} on page {page}; returning {len(jobs)} partial jobs",
                file=sys.stderr,
            )
            break
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            if page == 1:
                return None
            break
        results = data.get("results") or []
        if not results:
            break
        for j in results:
            if not isinstance(j, dict):
                continue
            jhash = str(j.get("hash") or "").strip()
            job_id = str(j.get("id") or jhash).strip()
            title = (j.get("position_name") or "").strip()
            if not job_id or not title or job_id in seen:
                continue
            seen.add(job_id)
            loc_str = (j.get("location_display") or "").strip()
            if not loc_str:
                parts = [str(j.get(k)).strip() for k in ("city", "state", "country") if j.get(k) and str(j.get(k)).strip()]
                loc_str = ", ".join(parts)
            locations = [loc_str] if loc_str else []
            jobs.append(
                Job(
                    platform="manatal",
                    company_slug=slug,
                    company_name=None,
                    job_id=job_id,
                    title=title,
                    department=None,
                    locations=locations,
                    is_remote="remote" in title.lower() or any("remote" in l.lower() for l in locations),
                    employment_type=None,
                    apply_url=f"https://www.careers-page.com/{slug}/job/{jhash}" if jhash else f"https://www.careers-page.com/{slug}",
                    posted_at=None,
                    description=j.get("description") if (fetch_details or with_descriptions) else None,
                    scraped_at=_now(),
                )
            )
        if not data.get("next"):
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
        description="Scrape public Manatal job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Manatal board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/manatal.csv)",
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
                jobs = fetch_manatal(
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
