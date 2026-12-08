"""Standalone HERP scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python herp_scraper.py <slug>
    python herp_scraper.py <slug> --details --out herp_jobs.jsonl
    python herp_scraper.py --input-csv "$SKILL_DIR/ats/herp.csv" --max-boards 5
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

PLATFORM = "herp"

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()

def fetch_herp(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://herp.careers/v1/{slug}",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(r.text, "html.parser")
    if soup.select_one(".requisition-list") is None:
        return []
    meta = soup.select_one('meta[property="og:site_name"]')
    company = (meta.get("content") or "").strip() if meta else None
    jobs = []
    seen = set()
    for card in soup.select(".requisition-list-card"):
        anchor = card.select_one(".requisition-list-card__header-anchor[href]")
        if not anchor:
            continue
        m = re.fullmatch(rf"/v1/{re.escape(slug)}/([^/?#]+)", anchor.get("href") or "")
        if not m:
            continue
        job_id = m.group(1)
        if job_id in seen:
            continue
        seen.add(job_id)
        h2 = card.select_one("h2")
        title = h2.get_text(" ", strip=True) if h2 else ""
        if not title:
            continue
        tags = [n.get_text(" ", strip=True) for n in card.select(".career-page-group-name-tag__text") if n.get_text(strip=True)]
        summary = card.select_one(".requisition-list-card__text")
        desc = summary.get_text("\n", strip=True) if summary else None
        if not tags and desc:
            loc_m = re.search(r"(?:勤務地|勤務場所|所在地)\s*[:：]\s*([^\n■]{2,40})", desc)
            if loc_m:
                tags = [loc_m.group(1).strip()]
        remote_text = " ".join([title, *(tags or []), (desc or "")[:2000]])
        is_remote = any(marker in remote_text.lower() for marker in ("remote", "リモート", "在宅"))
        jobs.append(
            Job(
                platform="herp",
                company_slug=slug,
                company_name=company or slug,
                job_id=job_id,
                title=title,
                department=None,
                locations=tags or [],
                is_remote=is_remote,
                apply_url=f"https://herp.careers/v1/{slug}/{job_id}",
                posted_at=None,
                description=desc,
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
        description="Scrape public HERP job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more HERP board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/herp.csv)",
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
                jobs = fetch_herp(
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
