"""Standalone Keka scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python keka_scraper.py <slug>
    python keka_scraper.py <slug> --details --out keka_jobs.jsonl
    python keka_scraper.py --input-csv "$SKILL_DIR/ats/keka.csv" --max-boards 5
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

PLATFORM = "keka"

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

KEKA_IDENT_RE = re.compile(
    r"/ats/documents/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})/careerportal/",
    re.IGNORECASE,
)

KEKA_SCRIPT_IDENT_RE = re.compile(
    r"/careers/api/embedjobs/js/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

def fetch_keka(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    host = slug.split(".")[0].lower()
    r = session.get(
        f"https://{host}.keka.com/careers",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    m = KEKA_IDENT_RE.search(r.text) or KEKA_SCRIPT_IDENT_RE.search(r.text)
    if not m:
        return []
    identifier = m.group("id").lower()
    api_root = f"https://{host}.keka.com/careers/api"
    r2 = session.get(
        f"{api_root}/embedjobs/default/active/{identifier}",
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    if r2.status_code != 200:
        return []
    try:
        payload = r2.json()
    except ValueError:
        return []
    if not isinstance(payload, list):
        return []
    r3 = session.get(
        f"{api_root}/organization/default/careerportalinfo",
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    company = None
    try:
        info = r3.json() if r3.status_code == 200 else {}
        company = (info or {}).get("companyName") or (info or {}).get("name")
    except ValueError:
        pass
    jobs = []
    seen = set()
    for j in payload:
        if not isinstance(j, dict):
            continue
        ats_id = str(j.get("id") or j.get("jobNumber") or "")
        title = (j.get("title") or j.get("jobTitle") or j.get("name") or "").strip()
        if not ats_id or not title or ats_id in seen:
            continue
        seen.add(ats_id)
        raw_locs = j.get("jobLocations")
        locations = []
        if isinstance(raw_locs, list):
            for l in raw_locs:
                if isinstance(l, dict):
                    city_country = ", ".join(
                        p for p in (l.get("city"), l.get("countryName")) if p
                    )
                    locations.append(city_country or l.get("name") or l.get("location") or "")
                elif isinstance(l, str):
                    locations.append(l)
        locations = [x for x in locations if x]
        dept = j.get("departmentName") or j.get("departmentIdentifier")
        apply_url = (
            j.get("applyUrl")
            or j.get("url")
            or j.get("careerUrl")
            or f"https://{host}.keka.com/careers/jobdetails/{ats_id}"
        )
        raw_job_type = j.get("jobType")
        if isinstance(raw_job_type, int):
            employment_type = {1: "Part-time", 2: "Full-time"}.get(raw_job_type, str(raw_job_type))
        elif raw_job_type:
            employment_type = str(raw_job_type).strip() or None
        else:
            employment_type = None
        desc = j.get("description") or j.get("jobDescription") or j.get("excerpt")
        jobs.append(
            Job(
                platform="keka",
                company_slug=slug,
                company_name=company or slug,
                job_id=ats_id,
                title=title,
                department=dept,
                locations=locations,
                is_remote=bool(j.get("isRemote")) if isinstance(j.get("isRemote"), bool) else any("remote" in str(x).lower() for x in locations),
                employment_type=employment_type,
                apply_url=apply_url,
                posted_at=j.get("publishedOn"),
                description=_html_to_text(desc),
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
        description="Scrape public Keka job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Keka board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/keka.csv)",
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
                jobs = fetch_keka(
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
