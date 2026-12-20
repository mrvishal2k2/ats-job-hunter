"""Standalone ClearCompany scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python clearcompany_scraper.py <slug>
    python clearcompany_scraper.py <slug> --details --out clearcompany_jobs.jsonl
    python clearcompany_scraper.py --input-csv "$SKILL_DIR/ats/clearcompany.csv" --max-boards 5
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

PLATFORM = "clearcompany"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _html_to_text(html_text: str | None) -> str | None:
    if not html_text:
        return None
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html_text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [ln.strip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return text[:100_000] if text else None

CLEARCOMPANY_SITE_ID_RE = re.compile(r'data-site-id=["\']([0-9a-f-]{20,})["\']', re.I)

def fetch_clearcompany(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    clean_slug = slug.strip().strip("/")
    r = session.get(
        f"https://apply.clearcompany.com/{clean_slug}",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    sm = CLEARCOMPANY_SITE_ID_RE.search(r.text)
    if not sm:
        return None
    site_id = sm.group(1)
    want_desc = fetch_details or with_descriptions
    jobs: list[Job] = []
    seen: set[str] = set()
    page = 0
    while page < 50:
        rj = session.get(
            f"https://careers-api.clearcompany.com/v1/{site_id}",
            params={"pageIndex": page},
            headers={**UA, "Accept": "application/json"},
            timeout=30,
        )
        if rj.status_code == 404:
            if page == 0:
                return None
            break
        rj.raise_for_status()
        try:
            data = rj.json()
        except ValueError:
            if page == 0:
                return None
            break
        results = data.get("results") or []
        if not results:
            break
        for j in results:
            if not isinstance(j, dict):
                continue
            job_id = str(j.get("id") or "").strip()
            title = (j.get("positionTitle") or "").strip()
            if not job_id or not title or job_id in seen:
                continue
            seen.add(job_id)
            locations: list[str] = []
            for loc in j.get("locations") or []:
                if not isinstance(loc, dict):
                    continue
                parts = [
                    str(loc.get(k)).strip()
                    for k in ("city", "subdivision", "country")
                    if loc.get(k) and str(loc.get(k)).strip()
                ]
                if parts:
                    locations.append(", ".join(parts))
            if not locations and j.get("location"):
                locations.append(str(j["location"]).strip())
            desc = _html_to_text(j.get("description")) if (want_desc and j.get("description")) else None
            jobs.append(
                Job(
                    platform="clearcompany",
                    company_slug=clean_slug,
                    company_name=None,
                    job_id=job_id,
                    title=title,
                    department=(j.get("departmentName") or "").strip() or None,
                    locations=locations,
                    is_remote="remote" in title.lower() or any("remote" in l.lower() for l in locations),
                    employment_type=None,
                    apply_url=(j.get("applyLink") or "").strip() or f"https://apply.clearcompany.com/{clean_slug}",
                    posted_at=None,
                    description=desc,
                    scraped_at=_now(),
                )
            )
        total = data.get("totalCount")
        page += 1
        if not isinstance(total, int) or len(jobs) >= total:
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
        description="Scrape public ClearCompany job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more ClearCompany board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/clearcompany.csv)",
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
                jobs = fetch_clearcompany(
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
