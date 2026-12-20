"""Standalone Join.com scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python join_scraper.py <slug>
    python join_scraper.py <slug> --details --out join_jobs.jsonl
    python join_scraper.py --input-csv "$SKILL_DIR/ats/join.csv" --max-boards 5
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

PLATFORM = "join"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _detail_sleep():
    time.sleep(0.05)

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

JOIN_PAGE_DATA_RE = re.compile(
    r'<script type="application/json" id="island-page-data">(?P<data>.*?)</script>',
    re.DOTALL,
)

def _join_page_data(html_text: str) -> dict | None:
    match = JOIN_PAGE_DATA_RE.search(html_text)
    if not match:
        return None
    try:
        payload = json.loads(match.group("data"))
    except ValueError:
        return None
    page = payload.get("pageData") or {}
    return page if isinstance(page, dict) else None

def _join_location(item: dict) -> str | None:
    city = item.get("city")
    if isinstance(city, dict):
        parts = [city.get("cityName"), city.get("countryName")]
        value = ", ".join(str(part) for part in parts if part)
        if value:
            return value
    location = item.get("location")
    if isinstance(location, dict):
        return location.get("name") or location.get("cityName")
    if isinstance(location, str) and location:
        return location
    return None

def _join_detail(slug: str, id_param: str, session: requests.Session) -> tuple[str | None, str | None]:
    r = session.get(
        f"https://join.com/companies/{slug}/jobs/{id_param}",
        headers=UA,
        timeout=30,
    )
    if r.status_code != 200:
        return None, None
    desc: str | None = None
    posted_at: str | None = None
    for posting in _jsonld_job_postings(r.text):
        if desc is None and posting.get("description"):
            desc = _html_to_text(posting.get("description"))
        if posted_at is None and posting.get("datePosted"):
            posted_at = str(posting.get("datePosted")).strip() or None
        if desc is not None and posted_at is not None:
            break
    return desc, posted_at

def _join_description(slug: str, id_param: str, session: requests.Session) -> str | None:
    desc, _posted_at = _join_detail(slug, id_param, session)
    return desc

def fetch_join(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs: list[Job] = []
    seen: set[str] = set()
    company_name = slug
    page = 1
    while True:
        # Join.com renders its job list server-side into an embedded JSON island
        # and paginates the company page with ?page=N. The old public JSON API is
        # gone (404), so parse the island instead of calling /api/... .
        r = session.get(
            f"https://join.com/companies/{slug}",
            params={"page": page} if page > 1 else None,
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            return None if page == 1 else jobs
        r.raise_for_status()
        data = _join_page_data(r.text)
        if not data:
            break
        company = data.get("company") or {}
        domain = (company.get("domain") or "").lower()
        if domain and domain != slug.lower():
            return [] if page == 1 else jobs
        company_name = company.get("name") or company_name
        jobs_data = data.get("jobs") or {}
        items = jobs_data.get("items") or []
        pagination = jobs_data.get("pagination") or {}
        for item in items:
            ats_id = str(item.get("id") or "")
            if not ats_id or ats_id in seen:
                continue
            seen.add(ats_id)
            id_param = item.get("idParam") or ats_id
            category = item.get("category") or {}
            occupation = item.get("occupationField") or {}
            department = category.get("name") if isinstance(category, dict) else None
            if not department and isinstance(occupation, dict):
                department = occupation.get("name")
            employment_type = item.get("employmentType")
            if isinstance(employment_type, dict):
                employment_type = employment_type.get("name")
            workplace = (item.get("workplaceType") or "").upper()
            remote_type = item.get("remoteType")
            if isinstance(remote_type, bool):
                is_remote = remote_type or workplace == "REMOTE"
            elif workplace:
                is_remote = workplace == "REMOTE"
            else:
                is_remote = None
            location = _join_location(item)
            jobs.append(
                Job(
                    platform="join",
                    company_slug=slug,
                    company_name=company_name,
                    job_id=ats_id,
                    title=(item.get("title") or "").strip(),
                    department=department,
                    locations=[location] if location else [],
                    is_remote=is_remote,
                    employment_type=employment_type,
                    apply_url=f"https://join.com/companies/{slug}/jobs/{id_param}",
                    posted_at=item.get("createdAt") or item.get("publishedAt"),
                    description=None,
                    scraped_at=_now(),
                )
            )
        page_count = pagination.get("pageCount") or 1
        if not items or page >= page_count:
            break
        page += 1
    if with_descriptions or fetch_details:
        for job in jobs:
            if not job.apply_url:
                continue
            job.description = _join_description(slug, job.apply_url.rsplit("/", 1)[-1], session)
            _detail_sleep()
    return jobs

def _jsonld_job_postings(html_text: str) -> list[dict]:
    import json as json_mod

    postings = []
    for script in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
        html_text,
        re.IGNORECASE,
    ):
        try:
            payload = json_mod.loads(script.group(1))
        except ValueError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict) and item.get("@type") in ("JobPosting", "jobPosting"):
                postings.append(item)
            elif isinstance(item, dict):
                graph = item.get("@graph")
                if isinstance(graph, list):
                    postings.extend(g for g in graph if isinstance(g, dict) and str(g.get("@type", "")).lower() == "jobposting")
    return postings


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
        description="Scrape public Join.com job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Join.com board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/join.csv)",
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
                jobs = fetch_join(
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
