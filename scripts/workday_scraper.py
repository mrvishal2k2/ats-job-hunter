"""Standalone Workday scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python workday_scraper.py <slug>
    python workday_scraper.py <slug> --details --out workday_jobs.jsonl
    python workday_scraper.py --input-csv "$SKILL_DIR/ats/workday.csv" --max-boards 5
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

PLATFORM = "workday"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

WORKDAY_RELATIVE_RE = re.compile(r"Posted\s+(Today|Yesterday|\d+\s+Days?\s+Ago)", re.I)

WORKDAY_MULTI_RE = re.compile(r"^\d+\s+Locations$", re.I)

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _relative_to_iso(text: str | None) -> str | None:
    if not text:
        return None
    # Workday renders older postings as "Posted 30+ Days Ago"; treat the
    # lower-bound bucket as 31 days so age filters still see a real date.
    m_plus = re.search(r"(\d+)\+\s+Days?\s+Ago", text, re.I)
    if m_plus:
        days = int(m_plus.group(1)) + 1
        return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    m = WORKDAY_RELATIVE_RE.search(text)
    if not m:
        return None
    if m.group(1).lower().startswith("today"):
        days = 0
    elif m.group(1).lower().startswith("yesterday"):
        days = 1
    else:
        days = int(re.search(r"\d+", m.group(1)).group())
    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()

def _detail_sleep():
    time.sleep(0.05)

def _workday_location_strings(info: dict) -> list[str]:
    """Expand Workday's `location` + `additionalLocations` payload into strings."""
    raw: list[object] = []
    primary = info.get("location")
    if primary:
        raw.append(primary)
    extra = info.get("additionalLocations")
    if isinstance(extra, list):
        raw.extend(extra)
    req_loc = info.get("jobRequisitionLocation")
    if req_loc and req_loc not in raw:
        raw.append(req_loc)
    locations: list[str] = []
    countries: list[str] = []
    for loc in raw:
        if isinstance(loc, dict):
            country = loc.get("country")
            if isinstance(country, dict):
                country = country.get("descriptor") or country.get("name")
            if not loc.get("city") and not loc.get("name"):
                # `additionalLocations` mixes city objects with country-only
                # objects; keep the country as a fallback instead of emitting
                # the raw dict into the location string.
                descriptor = str(loc.get("descriptor") or country or "").strip()
                if descriptor and descriptor not in countries:
                    countries.append(descriptor)
                continue
            parts = [loc.get("city"), loc.get("state"), country, loc.get("name")]
            joined = ", ".join(str(p).strip() for p in parts if p)
        else:
            joined = str(loc).strip()
        if joined and joined not in locations:
            locations.append(joined)
    return locations or countries

def _workday_detail(session: requests.Session, base: str, external_path: str) -> dict | None:
    try:
        # externalPath already starts with /job/... on every tenant seen so far;
        # older tenants may omit it, so accept both forms.
        path = external_path if external_path.startswith("/job") else f"/job{external_path}"
        r = session.get(f"{base}{path}", headers=UA, timeout=30)
        if r.status_code != 200:
            return None
        info = (r.json() or {}).get("jobPostingInfo", {})
    except (requests.RequestException, ValueError):
        return None
    locations = _workday_location_strings(info)
    description = None
    for key in ("description", "descriptionHtml", "jobDescription"):
        if info.get(key):
            description = info[key]
            break
    start = info.get("startDate")
    if start and len(str(start)) >= 10:
        start = str(start)[:10]
    else:
        start = None
    return {"locations": locations, "description": description, "posted_at": start}

def workday_job_detail_full(
    slug: str, external_path: str, session: requests.Session
) -> tuple[str | None, str | None, list[str]]:
    """Return (description, startDate, expanded locations) for one Workday posting."""
    parts = slug.split(".", 2)
    if len(parts) < 3:
        return None, None, []
    tenant, shard, site = parts
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    detail = _workday_detail(session, base, external_path) or {}
    return detail.get("description"), detail.get("posted_at"), detail.get("locations") or []

def workday_job_detail_with_date(
    slug: str, external_path: str, session: requests.Session
) -> tuple[str | None, str | None]:
    """Return (description, startDate) for one Workday posting."""
    description, start, _locations = workday_job_detail_full(slug, external_path, session)
    return description, start

def workday_job_detail(slug: str, external_path: str, session: requests.Session) -> str | None:
    """Fetch one Workday posting's description (used for candidate hydration)."""
    parts = slug.split(".", 2)
    if len(parts) < 3:
        return None
    tenant, shard, site = parts
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    detail = _workday_detail(session, base, external_path)
    return (detail or {}).get("description")

def fetch_workday(
    slug: str,
    session: requests.Session,
    fetch_details: bool = False,
    with_descriptions: bool = False,
    search_text: str = "",
    applied_facets: dict[str, list[str]] | None = None,
) -> list[Job] | None:
    # slug format: tenant.shard.site, e.g. intel.wd1.External
    parts = slug.split(".")
    if len(parts) < 3:
        raise ValueError("workday slug must be tenant.shard.site (e.g. intel.wd1.External)")
    tenant, shard, site = parts[0], parts[1], ".".join(parts[2:])
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    jobs: list[Job] = []
    captured_total = None
    offset = 0
    limit = 20
    while True:
        payload: dict = {"limit": limit, "offset": offset, "searchText": search_text or ""}
        if applied_facets:
            payload["appliedFacets"] = applied_facets
        r = session.post(
            f"{base}/jobs",
            json=payload,
            headers={**UA, "Content-Type": "application/json"},
            timeout=30,
        )
        if r.status_code in (404, 422):
            return None
        r.raise_for_status()
        data = r.json()
        page = data.get("jobPostings", [])
        if captured_total is None:
            captured_total = data.get("total")
        for jp in page:
            external_path = jp.get("externalPath", "")
            locations_text = jp.get("locationsText", "")
            locations: list[str] = []
            description = None
            if (fetch_details or with_descriptions) and external_path:
                # One detail request per posting: description, and the real
                # cities for "N Locations" postings.
                detail = _workday_detail(session, base, external_path)
                if detail:
                    if WORKDAY_MULTI_RE.match((locations_text or "").strip()):
                        locations = detail["locations"]
                    description = detail["description"]
                _detail_sleep()
            if not locations and locations_text:
                locations = [locations_text]
            jobs.append(
                Job(
                    platform="workday",
                    company_slug=slug,
                    company_name=tenant,
                    job_id=external_path or jp.get("title", ""),
                    title=(jp.get("title") or "").strip(),
                    department=None,
                    locations=locations,
                    is_remote="remote" in (locations_text or "").lower(),
                    employment_type=None,
                    apply_url=f"https://{tenant}.{shard}.myworkdayjobs.com/{site}{external_path}",
                    posted_at=_relative_to_iso(jp.get("postedOn")),
                    description=description,
                    scraped_at=_now(),
                )
            )
        offset += len(page)
        if not page or (captured_total is not None and offset >= captured_total):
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
        description="Scrape public Workday job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Workday board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/workday.csv)",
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
                jobs = fetch_workday(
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
