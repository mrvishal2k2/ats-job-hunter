"""Standalone Personio scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python personio_scraper.py <slug>
    python personio_scraper.py <slug> --details --out personio_jobs.jsonl
    python personio_scraper.py --input-csv "$SKILL_DIR/ats/personio.csv" --max-boards 5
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

PLATFORM = "personio"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_personio(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.jobs.personio.de/xml",
        headers=UA,
        timeout=30,
        allow_redirects=False,
    )
    if r.status_code in (301, 302, 303, 307, 308, 404):
        # Many active Personio boards disable /xml while keeping /search.json live.
        rj = session.get(
            f"https://{slug}.jobs.personio.de/search.json",
            headers=UA,
            timeout=30,
            allow_redirects=False,
        )
        if rj.status_code in (301, 302, 303, 307, 308, 404):
            return None
        rj.raise_for_status()
        try:
            items = rj.json()
        except ValueError:
            return None
        if not isinstance(items, list):
            return None
        jobs: list[Job] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            job_id = str(item.get("id") or "")
            raw_offices = item.get("offices") if isinstance(item.get("offices"), list) else []
            if not raw_offices and item.get("office"):
                raw_offices = [item["office"]]
            locations = [
                part.strip()
                for office in raw_offices
                for part in str(office).split(",")
                if part.strip()
            ]
            jobs.append(
                Job(
                    platform="personio",
                    company_slug=slug,
                    company_name=(item.get("subcompany") or "").strip() or None,
                    job_id=job_id,
                    title=(item.get("name") or "").strip(),
                    department=(item.get("department") or item.get("category") or "").strip() or None,
                    locations=locations,
                    is_remote=any("remote" in l.lower() for l in locations),
                    employment_type=(item.get("employment_type") or "").strip() or None,
                    apply_url=f"https://{slug}.jobs.personio.de/job/{job_id}" if job_id else "",
                    posted_at=None,
                    description=_html_to_text(item.get("description")) if item.get("description") else None,
                    scraped_at=_now(),
                )
            )
        return jobs
    r.raise_for_status()
    root = ET.fromstring(r.content)
    jobs = []
    for pos in root.findall("position"):
        def txt(path: str) -> str | None:
            el = pos.find(path)
            return el.text if el is not None and el.text else None

        raw_offices = [txt("office") or ""] + [o.text or "" for o in pos.findall("additionalOffices/office")]
        locations = [
            part.strip()
            for office in raw_offices
            for part in office.split(",")
            if part.strip()
        ]
        # <jobDescriptions> holds <jobDescription><name/><value/></jobDescription>
        # sections; its own .text is just whitespace.
        sections = []
        for jd in pos.findall("jobDescriptions/jobDescription"):
            name = (jd.findtext("name") or "").strip()
            body = _html_to_text(jd.findtext("value"))
            if name or body:
                sections.append("\n".join(part for part in (name, body) if part))
        description = "\n\n".join(sections) or _html_to_text(txt("jobDescriptionCombined"))
        job_id = txt("id") or ""
        jobs.append(
            Job(
                platform="personio",
                company_slug=slug,
                company_name=txt("subcompany"),
                job_id=job_id,
                title=(txt("name") or "").strip(),
                department=txt("department"),
                locations=locations,
                is_remote=any("remote" in l.lower() for l in locations),
                employment_type=txt("employmentType"),
                apply_url=txt("applyUrl") or (f"https://{slug}.jobs.personio.de/job/{job_id}" if job_id else ""),
                posted_at=txt("createdAt"),
                description=description,
                scraped_at=_now(),
            )
        )
    return jobs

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
        description="Scrape public Personio job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Personio board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/personio.csv)",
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
                jobs = fetch_personio(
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
