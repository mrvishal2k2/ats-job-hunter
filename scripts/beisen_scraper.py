"""Standalone Beisen scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python beisen_scraper.py <slug>
    python beisen_scraper.py <slug> --details --out beisen_jobs.jsonl
    python beisen_scraper.py --input-csv "$SKILL_DIR/ats/beisen.csv" --max-boards 5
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

PLATFORM = "beisen"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _normalize_date_iso(raw: object) -> str | None:
    if not raw:
        return None
    val = str(raw).strip()
    if not val:
        return None
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", val)
    if m_iso:
        return m_iso.group(1)
    m_dmy = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", val)
    if m_dmy:
        day, month, year = (int(x) for x in m_dmy.groups())
        try:
            return datetime(year, month, day).date().isoformat()
        except ValueError:
            return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(val, fmt).date().isoformat()
        except ValueError:
            continue
    return val

def fetch_beisen(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    token = slug.strip().strip("/")
    if token.startswith("http"):
        token = token.split("//", 1)[-1].split("/", 1)[0].split(".", 1)[0]
    url = f"https://{token}.zhiye.com/api/Jobad/GetJobAdPageList"
    jobs: list[Job] = []
    seen: set[str] = set()
    page = 0
    total = None
    want_desc = fetch_details or with_descriptions
    while page < 120:
        r = session.post(
            url,
            json={"pageIndex": page, "pageSize": 100},
            headers={**UA, "Accept": "application/json", "Content-Type": "application/json"},
            timeout=30,
        )
        if r.status_code == 404:
            return None if page == 0 else jobs
        if r.status_code != 200 or "json" not in (r.headers.get("content-type") or "").lower():
            return None if page == 0 else jobs
        try:
            data = r.json()
        except ValueError:
            return None if page == 0 else jobs
        if not isinstance(data, dict):
            return None if page == 0 else jobs
        if isinstance(data.get("Count"), int):
            total = data["Count"]
        rows = data.get("Data") or []
        if not rows:
            if page == 0 and not jobs:
                return jobs
            break
        for j in rows:
            if not isinstance(j, dict):
                continue
            job_id = str(j.get("JobAdId") or j.get("Id") or "").strip()
            title = (j.get("JobAdName") or "").strip()
            if not job_id or not title or job_id in seen:
                continue
            seen.add(job_id)
            locs = [str(x).strip() for x in (j.get("LocNames") or []) if str(x).strip()]
            if not locs and j.get("DetailAddress"):
                locs = [str(j.get("DetailAddress")).strip()]
            desc = None
            if want_desc:
                parts = [str(j.get(k) or "").strip() for k in ("Duty", "Require") if j.get(k)]
                desc = "\n\n".join(parts) or None
            posted = (j.get("PostDate") or "").strip() or None
            if posted and posted.startswith("0001-"):
                posted = None
            jobs.append(
                Job(
                    platform="beisen",
                    company_slug=token,
                    company_name=None,
                    job_id=job_id,
                    title=title,
                    department=(j.get("Category") or j.get("ClassificationOne") or None),
                    locations=locs,
                    is_remote=any("remote" in str(l).lower() or "远程" in str(l) for l in locs) or "远程" in title,
                    employment_type=(j.get("Kind") or None),
                    apply_url=f"https://{token}.zhiye.com/social/detail?jobAdId={job_id}",
                    posted_at=_normalize_date_iso(posted),
                    description=desc,
                    scraped_at=_now(),
                )
            )
        page += 1
        if isinstance(total, int) and len(seen) >= total:
            break
        if len(rows) < 100:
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
        description="Scrape public Beisen job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Beisen board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/beisen.csv)",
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
                jobs = fetch_beisen(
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
