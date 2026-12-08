"""Standalone Cornerstone OnDemand scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python cornerstone_scraper.py <slug>
    python cornerstone_scraper.py <slug> --details --out cornerstone_jobs.jsonl
    python cornerstone_scraper.py --input-csv "$SKILL_DIR/ats/cornerstone.csv" --max-boards 5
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

PLATFORM = "cornerstone"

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

_US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}

_US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
}

def _location_is_us(loc: str | None) -> bool:
    if not loc:
        return False
    low = loc.lower()
    if "united states" in low or "u.s." in low or re.search(r"\busa\b", low):
        return True
    if any(name in low for name in _US_STATE_NAMES):
        return True
    return any(re.search(rf"\b{code}\b", loc) for code in _US_STATE_CODES)

def _slash_date_to_iso(text: object, day_first: bool = False) -> str | None:
    """Normalize M/D/YYYY, D/M/YYYY and ISO dates to YYYY-MM-DD."""
    if not text:
        return None
    value = str(text).strip()
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", value)
    if m_iso:
        return m_iso.group(1)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", value)
    if not m:
        return None
    first, second, year = (int(part) for part in m.groups())
    if first > 12:
        month, day = second, first
    elif second > 12:
        month, day = first, second
    elif day_first:
        month, day = second, first
    else:
        month, day = first, second
    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return None

def fetch_cornerstone(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    from urllib.parse import urlparse

    site_id = 1
    if slug.startswith("http"):
        parsed = urlparse(slug)
        host = parsed.hostname or ""
        m = re.search(r"/careersite/(\d+)/", parsed.path)
        if m:
            site_id = int(m.group(1))
        slug = host.split(".")[0]
    career_url = f"https://{slug}.csod.com/ux/ats/careersite/{site_id}/home?c={slug}"
    r = session.get(
        career_url,
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    token_m = re.search(r'"token"\s*:\s*"([^"]+)"', r.text)
    if not token_m:
        return []
    token = token_m.group(1)
    host_m = re.search(r"(https?://[a-z0-9-]+\.api\.csod\.com)", r.text)
    api_host = host_m.group(1) if host_m else "https://na.api.csod.com"
    jobs = []
    seen = set()
    page = 1
    while True:
        r2 = session.post(
            f"{api_host}/rec-job-search/external/jobs",
            json={
                "careerSiteId": site_id,
                "careerSitePageId": site_id,
                "pageNumber": page,
                "pageSize": 25,
                "cultureId": 1,
                "cultureName": "en-US",
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": f"https://{slug}.csod.com",
                "User-Agent": "Mozilla/5.0",
            },
            timeout=30,
        )
        if r2.status_code != 200:
            break
        try:
            data = r2.json()
        except ValueError:
            break
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        reqs = payload.get("requisitions") or []
        for q in reqs:
            if not isinstance(q, dict):
                continue
            title = (q.get("displayJobTitle") or q.get("title") or q.get("jobTitle") or "").strip()
            raw_locs = q.get("locations") or []
            loc_str = None
            if isinstance(raw_locs, list) and raw_locs:
                if isinstance(raw_locs[0], dict):
                    loc_str = ", ".join(
                        str(raw_locs[0].get(k)) for k in ("city", "state", "country", "name") if raw_locs[0].get(k)
                    ) or None
                else:
                    loc_str = str(raw_locs[0])
            ats_id = str(q.get("requisitionId") or q.get("id") or "")
            if not ats_id or ats_id in seen:
                continue
            seen.add(ats_id)
            apply_url = f"https://{slug}.csod.com/ux/ats/careersite/{site_id}/job/{ats_id}"
            posted_at = _slash_date_to_iso(
                q.get("postingEffectiveDate"),
                day_first=bool(loc_str) and not _location_is_us(loc_str),
            )
            jobs.append(
                Job(
                    platform="cornerstone",
                    company_slug=slug,
                    company_name=slug,
                    job_id=ats_id,
                    title=title,
                    department=q.get("department") or q.get("jobCategory") or q.get("category"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=False,
                    apply_url=apply_url,
                    posted_at=posted_at,
                    description=_html_to_text(q.get("externalDescription") or q.get("description")),
                    scraped_at=_now(),
                )
            )
        total = payload.get("totalCount")
        if not reqs or (isinstance(total, int) and page * 25 >= total):
            break
        page += 1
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
        description="Scrape public Cornerstone OnDemand job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Cornerstone OnDemand board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/cornerstone.csv)",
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
                jobs = fetch_cornerstone(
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
