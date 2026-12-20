"""Standalone CareerPlug scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python careerplug_scraper.py <slug>
    python careerplug_scraper.py <slug> --details --out careerplug_jobs.jsonl
    python careerplug_scraper.py --input-csv "$SKILL_DIR/ats/careerplug.csv" --max-boards 5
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

PLATFORM = "careerplug"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_careerplug(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs: list[Job] = []
    seen: set[str] = set()
    for page in range(1, 21):
        url = f"https://{slug}.careerplug.com/jobs" if page == 1 else f"https://{slug}.careerplug.com/jobs?page={page}"
        r = session.get(url, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30, allow_redirects=False)
        if r.status_code in (202, 301, 302, 303, 307, 308, 404):
            loc = (r.headers.get("Location") or "").lower()
            if page == 1 and (r.status_code in (202, 404) or "sign_in" in loc or "app.careerplug.com" in loc):
                return None
            if r.status_code in (301, 302, 303, 307, 308):
                # Follow benign canonical/trailing-slash redirects on the same board
                r = session.get(url, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30, allow_redirects=True)
                if r.status_code in (202, 404) or "sign_in" in (r.url or "").lower() or "app.careerplug.com" in (r.url or "").lower():
                    if page == 1:
                        return None
                    break
            else:
                break
        r.raise_for_status()
        postings: list[dict] = []
        for script in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
            r.text,
            re.IGNORECASE,
        ):
            try:
                payload = json.loads(script.group(1))
            except ValueError:
                continue
            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("@type", "")).lower() == "jobposting":
                    postings.append(item)
                elif str(item.get("@type", "")).lower() == "itemlist":
                    for el in item.get("itemListElement") or []:
                        sub = el.get("item") if isinstance(el, dict) else None
                        if isinstance(sub, dict) and str(sub.get("@type", "")).lower() == "jobposting":
                            postings.append(sub)
        page_new = 0
        for p in postings:
            ident = p.get("identifier")
            job_id = str(ident.get("value") if isinstance(ident, dict) else ident or "").strip()
            title = (p.get("title") or "").strip()
            if not title:
                continue
            dedupe_key = job_id or f"{title}:{page}"
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            org = p.get("hiringOrganization")
            company = (org.get("name") if isinstance(org, dict) else None) or None
            loc_raw = p.get("jobLocation")
            loc_items = loc_raw if isinstance(loc_raw, list) else ([loc_raw] if loc_raw else [])
            locations: list[str] = []
            for loc in loc_items:
                if not isinstance(loc, dict):
                    continue
                addr = loc.get("address") if isinstance(loc.get("address"), dict) else {}
                parts = [
                    str(addr.get(k)).strip()
                    for k in ("addressLocality", "addressRegion", "addressCountry")
                    if addr.get(k) and str(addr.get(k)).strip()
                ]
                if parts:
                    locations.append(", ".join(parts))
            emp_raw = p.get("employmentType")
            emp_type = ", ".join(str(x) for x in emp_raw) if isinstance(emp_raw, list) else (str(emp_raw) if emp_raw else None)
            is_remote = (
                str(p.get("jobLocationType") or "").upper() == "TELECOMMUTE"
                or "remote" in title.lower()
                or any("remote" in l.lower() for l in locations)
            )
            desc = (p.get("description") or None) if (fetch_details or with_descriptions) else None
            jobs.append(
                Job(
                    platform="careerplug",
                    company_slug=slug,
                    company_name=company.strip() if isinstance(company, str) and company.strip() else None,
                    job_id=job_id,
                    title=title,
                    department=(p.get("industry") or None),
                    locations=locations,
                    is_remote=is_remote,
                    employment_type=emp_type,
                    apply_url=f"https://{slug}.careerplug.com/jobs/{job_id}" if job_id else f"https://{slug}.careerplug.com/jobs",
                    posted_at=p.get("datePosted"),
                    description=desc,
                    scraped_at=_now(),
                )
            )
            page_new += 1
        if page_new == 0:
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
        description="Scrape public CareerPlug job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more CareerPlug board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/careerplug.csv)",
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
                jobs = fetch_careerplug(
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
