"""Standalone UKG Pro (UltiPro) scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python ukg_scraper.py <slug>
    python ukg_scraper.py <slug> --details --out ukg_jobs.jsonl
    python ukg_scraper.py --input-csv "$SKILL_DIR/ats/ukg.csv" --max-boards 5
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

PLATFORM = "ukg"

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

def fetch_ukg(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    base = slug.rstrip("/")
    if not base.startswith("http"):
        base = f"https://{base}"
    jobs: list[Job] = []
    seen: set[str] = set()
    skip = 0
    page_size = 50
    while skip < 2000:
        r = session.post(
            f"{base}/JobBoardView/LoadSearchResults",
            json={"opportunitySearch": {"Top": page_size, "Skip": skip}},
            headers={**UA, "Content-Type": "application/json", "Accept": "application/json"},
            timeout=30,
        )
        if r.status_code == 404:
            if skip == 0:
                return None
            break
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            if skip == 0:
                return None
            break
        opps = data.get("opportunities") or []
        if not opps:
            break
        for j in opps:
            if not isinstance(j, dict):
                continue
            job_id = str(j.get("Id") or "").strip()
            title = (j.get("Title") or "").strip()
            if not job_id or not title or job_id in seen:
                continue
            seen.add(job_id)
            locations: list[str] = []
            for loc in j.get("Locations") or []:
                if not isinstance(loc, dict):
                    continue
                addr = loc.get("Address") if isinstance(loc.get("Address"), dict) else {}
                st = addr.get("State") if isinstance(addr.get("State"), dict) else {}
                co = addr.get("Country") if isinstance(addr.get("Country"), dict) else {}
                parts = [
                    str(x).strip()
                    for x in (addr.get("City"), st.get("Code") or st.get("Name"), co.get("Code") or co.get("Name"))
                    if x and str(x).strip()
                ]
                loc_str = ", ".join(parts) or (loc.get("LocalizedName") or "").strip()
                if loc_str:
                    locations.append(loc_str)
            jlt = str(j.get("JobLocationType") or "").lower()
            is_remote = "remote" in jlt or "remote" in title.lower() or any("remote" in l.lower() for l in locations)
            emp_type = "Full-time" if j.get("FullTime") is True else ("Part-time" if j.get("FullTime") is False else None)
            jobs.append(
                Job(
                    platform="ukg",
                    company_slug=slug,
                    company_name=None,
                    job_id=job_id,
                    title=title,
                    department=(j.get("JobCategoryName") or "").strip() or None,
                    locations=locations,
                    is_remote=is_remote,
                    employment_type=emp_type,
                    apply_url=f"{base}/OpportunityDetail?opportunityId={job_id}",
                    posted_at=j.get("PostedDate"),
                    description=_html_to_text(j.get("BriefDescription")) if j.get("BriefDescription") else None,
                    scraped_at=_now(),
                )
            )
        total = data.get("totalCount")
        skip += len(opps)
        if len(opps) < page_size or (isinstance(total, int) and skip >= total):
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
        description="Scrape public UKG Pro (UltiPro) job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more UKG Pro (UltiPro) board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/ukg.csv)",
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
                jobs = fetch_ukg(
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
