"""Standalone Lever scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python lever_scraper.py <slug>
    python lever_scraper.py <slug> --details --out lever_jobs.jsonl
    python lever_scraper.py --input-csv "$SKILL_DIR/ats/lever.csv" --max-boards 5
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

PLATFORM = "lever"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _ms_to_iso(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None

def _detail_sleep():
    time.sleep(0.05)

def _lever_description(j: dict) -> str | None:
    parts: list[str] = []
    desc = (j.get("description") or "").strip()
    if desc:
        parts.append(desc)
    for item in j.get("lists") or []:
        if not isinstance(item, dict):
            continue
        heading = (item.get("text") or "").strip()
        content = (item.get("content") or "").strip()
        if heading and content:
            parts.append(f"<h3>{html.escape(heading)}</h3>\n{content}")
        elif content:
            parts.append(content)
        elif heading:
            parts.append(html.escape(heading))
    additional = (j.get("additional") or "").strip()
    if additional:
        parts.append(additional)
    return "\n".join(parts) or None

def _lever_token(slug: str) -> str:
    token = (slug or "").strip().rstrip("/")
    if "lever.co/" in token:
        token = token.split("lever.co/", 1)[1]
        token = token.split("/", 1)[0]
    return token

def _lever_request(session: requests.Session, path: str) -> requests.Response:
    last: requests.Response | None = None
    for base in ("https://api.lever.co", "https://api.eu.lever.co"):
        r = session.get(f"{base}{path}", headers=UA, timeout=30)
        last = r
        if r.status_code != 404:
            return r
    assert last is not None
    return last

def fetch_lever(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    token = _lever_token(slug)
    r = _lever_request(session, f"/v0/postings/{token}?mode=json")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        locs = [l for l in (cats.get("allLocations") or []) if l]
        if not locs and cats.get("location"):
            locs = [cats["location"]]
        workplace = (j.get("workplaceType") or "").lower()
        jobs.append(
            Job(
                platform="lever",
                company_slug=token,
                company_name=None,
                job_id=j.get("id") or "",
                title=(j.get("text") or "").strip(),
                department=cats.get("department"),
                locations=locs,
                is_remote=workplace == "remote"
                or any("remote" in str(l).lower() for l in locs),
                employment_type=cats.get("commitment"),
                apply_url=j.get("hostedUrl") or j.get("applyUrl") or "",
                posted_at=_ms_to_iso(j.get("createdAt")),
                description=_lever_description(j),
                scraped_at=_now(),
            )
        )
    if with_descriptions:
        for job in jobs:
            if not job.description:
                job.description = lever_job_detail(token, job.job_id, session)
                _detail_sleep()
    return jobs

def lever_job_detail(slug: str, posting_id: str, session: requests.Session) -> str | None:
    if not posting_id:
        return None
    token = _lever_token(slug)
    r = _lever_request(session, f"/v0/postings/{token}/{posting_id}?mode=json")
    if r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except ValueError:
        return None
    return _lever_description(data) if isinstance(data, dict) else None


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
        description="Scrape public Lever job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Lever board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/lever.csv)",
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
                jobs = fetch_lever(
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
