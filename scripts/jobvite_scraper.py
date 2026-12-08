"""Standalone Jobvite scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python jobvite_scraper.py <slug>
    python jobvite_scraper.py <slug> --details --out jobvite_jobs.jsonl
    python jobvite_scraper.py --input-csv "$SKILL_DIR/ats/jobvite.csv" --max-boards 5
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

PLATFORM = "jobvite"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_jobvite(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    from bs4 import BeautifulSoup

    base = f"https://jobs.jobvite.com/{slug}"
    jobs = []
    seen = set()
    page = 0
    while True:
        r = session.get(
            f"{base}/search?p={page}",
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            if page == 0:
                return None
            break
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        container = soup.select_one(".jv-job-list")
        if container is None:
            break
        page_new = 0
        for a in container.select('a[href*="/job/"]'):
            href = a.get("href") or ""
            m = re.search(r"/job/([A-Za-z0-9]+)", href)
            if not m:
                continue
            job_id = m.group(1)
            if job_id in seen:
                continue
            seen.add(job_id)
            title = a.get_text(" ", strip=True)
            if not title:
                title = (a.get("title") or a.get("aria-label") or "").strip()
            if not title:
                continue
            card = (
                a.find_parent("tr")
                or a.find_parent(class_=re.compile("jv-job-card|job-card|jv-listing"))
                or a.parent
            )
            loc_str = None
            if card is not None:
                loc_cell = card.select_one(
                    ".jv-job-list-location, [class*='jv-job-list-location'], [class*='job-location']"
                )
                if loc_cell is not None:
                    loc_str = re.sub(r"\s+", " ", loc_cell.get_text(" ", strip=True)).strip() or None
            if not loc_str:
                card_text = card.get_text(" ", strip=True) if card else ""
                loc_m = re.search(
                    r"\b([A-Z][A-Za-z.'-]+(?:[-\s][A-Z][A-Za-z.'-]+)*,\s*"
                    r"(?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEHINOPST]|"
                    r"N[CDEHJMVY]|O[HKR]|P[ARW]|RI|S[CD]|T[NX]|UT|V[AIT]|W[AIVY]|"
                    r"Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|"
                    r"Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|"
                    r"Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
                    r"Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|"
                    r"New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|"
                    r"Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|"
                    r"Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming))\b",
                    card_text,
                )
                loc_str = loc_m.group(1) if loc_m else None
            jobs.append(
                Job(
                    platform="jobvite",
                    company_slug=slug,
                    company_name=slug,
                    job_id=job_id,
                    title=title,
                    department=None,
                    locations=[loc_str] if loc_str else [],
                    is_remote=None,
                    apply_url=href if href.startswith("http") else f"https://jobs.jobvite.com{href}",
                    posted_at=None,
                    description=None,
                    scraped_at=_now(),
                )
            )
            page_new += 1
        if page_new == 0:
            break
        showing = soup.select_one(".jv-pagination, .pagination, [class*='pagination']")
        total_m = re.search(r"of\s+([\d,]+)", showing.get_text(" ", strip=True)) if showing else None
        if total_m:
            total = int(total_m.group(1).replace(",", ""))
            if len(jobs) >= total:
                break
        page += 1
        if page > 200:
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
        description="Scrape public Jobvite job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Jobvite board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/jobvite.csv)",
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
                jobs = fetch_jobvite(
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
