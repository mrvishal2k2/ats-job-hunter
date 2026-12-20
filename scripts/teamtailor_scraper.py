"""Standalone Teamtailor scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python teamtailor_scraper.py <slug>
    python teamtailor_scraper.py <slug> --details --out teamtailor_jobs.jsonl
    python teamtailor_scraper.py --input-csv "$SKILL_DIR/ats/teamtailor.csv" --max-boards 5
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

PLATFORM = "teamtailor"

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

def _rfc822_to_iso(text: str | None) -> str | None:
    if not text:
        return None
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        m = re.search(r"(\d{4})", text)
        return m.group(1) if m else None

def _teamtailor_rss_url(slug: str) -> str:
    raw = (slug or "").strip().rstrip("/")
    if raw.endswith("/jobs.rss"):
        return raw if raw.startswith("http") else f"https://{raw}"
    if raw.startswith("http://") or raw.startswith("https://"):
        return f"{raw}/jobs.rss"
    if "." in raw:
        return f"https://{raw}/jobs.rss"
    return f"https://{raw}.teamtailor.com/jobs.rss"

def fetch_teamtailor(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        _teamtailor_rss_url(slug),
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        return []
    if root.tag.lower() != "rss" and root.find(".//channel") is None:
        return []
    channel = root.find(".//channel") or root
    company = (channel.findtext("title") or "").strip() or None
    tt = "{https://teamtailor.com/locations}"
    jobs = []
    seen = set()
    for item in channel.iter("item"):
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        m = re.search(r"/jobs/(\d+)", link)
        ats_id = m.group(1) if m else (item.findtext("guid") or "").strip()
        if not ats_id or ats_id in seen:
            continue
        seen.add(ats_id)
        title = (item.findtext("title") or "").strip() or "Untitled"
        desc = _html_to_text(item.findtext("description"))
        dept = (item.findtext(f"{tt}department") or "").strip() or None
        # Locations live in <tt:locations><tt:location><tt:name/><tt:city/><tt:country/>.
        locs: list[str] = []
        for loc_el in item.findall(f"{tt}locations/{tt}location"):
            city_country = ", ".join(
                (loc_el.findtext(f"{tt}{k}") or "").strip() for k in ("city", "country") if (loc_el.findtext(f"{tt}{k}") or "").strip()
            )
            name = city_country or (loc_el.findtext(f"{tt}name") or "").strip()
            if name and name not in locs:
                locs.append(name)
        remote_txt = (item.findtext("remoteStatus") or item.findtext(f"{tt}remote") or "").strip().lower()
        is_remote = None
        if remote_txt:
            is_remote = remote_txt in ("true", "yes", "1", "remote") or remote_txt.startswith("full")
        elif desc:
            is_remote = "remote" in desc.lower() and "on-site" not in desc.lower()
        jobs.append(
            Job(
                platform="teamtailor",
                company_slug=slug,
                company_name=company,
                job_id=ats_id,
                title=title,
                department=dept,
                locations=locs,
                is_remote=is_remote,
                apply_url=link,
                posted_at=_rfc822_to_iso(item.findtext("pubDate")),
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
        description="Scrape public Teamtailor job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Teamtailor board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/teamtailor.csv)",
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
                jobs = fetch_teamtailor(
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
