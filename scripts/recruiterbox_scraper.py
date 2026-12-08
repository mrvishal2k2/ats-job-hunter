"""Standalone Recruiterbox / Trakstar Hire scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python recruiterbox_scraper.py <slug>
    python recruiterbox_scraper.py <slug> --details --out recruiterbox_jobs.jsonl
    python recruiterbox_scraper.py --input-csv "$SKILL_DIR/ats/recruiterbox.csv" --max-boards 5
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

PLATFORM = "recruiterbox"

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

def fetch_recruiterbox(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs = []
    offset = 0
    company = None
    while True:
        r = session.get(
            "https://jsapi.recruiterbox.com/v1/openings",
            params={"client_name": slug, "offset": offset, "limit": 100},
            headers=UA,
            timeout=30,
        )
        if r.status_code in (400, 404):
            return None
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            break
        objects = data.get("objects") or []
        for j in objects:
            company = (j.get("client_name") or "").strip() or company or slug
            raw_loc = j.get("location")
            loc_str = None
            if isinstance(raw_loc, dict):
                loc_str = ", ".join(
                    str(raw_loc.get(k)) for k in ("city", "state", "country") if raw_loc.get(k)
                ) or (raw_loc.get("name") if raw_loc.get("name") else None)
            elif isinstance(raw_loc, str):
                loc_str = raw_loc
            jobs.append(
                Job(
                    platform="recruiterbox",
                    company_slug=slug,
                    company_name=company,
                    job_id=str(j.get("id") or ""),
                    title=(j.get("title") or "").strip(),
                    department=j.get("department") or j.get("team"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=bool(j.get("allows_remote")) if isinstance(j.get("allows_remote"), bool) else None,
                    employment_type=j.get("position_type"),
                    apply_url=j.get("hosted_url") or j.get("url") or "",
                    posted_at=j.get("created_on") or j.get("updated_on"),
                    description=_html_to_text(j.get("description")),
                    scraped_at=_now(),
                )
            )
        total = (data.get("meta") or {}).get("total")
        offset += len(objects)
        if not objects or (isinstance(total, int) and offset >= total):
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
        description="Scrape public Recruiterbox / Trakstar Hire job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Recruiterbox / Trakstar Hire board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/recruiterbox.csv)",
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
                jobs = fetch_recruiterbox(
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
