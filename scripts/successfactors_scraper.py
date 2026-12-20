"""Standalone SuccessFactors scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python successfactors_scraper.py <slug>
    python successfactors_scraper.py <slug> --details --out successfactors_jobs.jsonl
    python successfactors_scraper.py --input-csv "$SKILL_DIR/ats/successfactors.csv" --max-boards 5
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

PLATFORM = "successfactors"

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

SF_GOOGLE_NS = "{http://base.google.com/ns/1.0}"

SF_TITLE_LOC_RE = re.compile(r"^(?P<title>.+?)\s+\((?P<loc>[^()]*)\)\s*$")

def _successfactors_host(slug: str) -> str:
    raw = (slug or "").strip().rstrip("/")
    raw = re.sub(r"^https?://", "", raw, flags=re.I)
    host = raw.split("/", 1)[0].lower()
    if host and "." not in host:
        host = f"{host}.jobs2web.com"
    return host

def fetch_successfactors(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    host = _successfactors_host(slug)
    if not host:
        return None
    r = session.get(f"https://{host}/rss.xml", headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30, allow_redirects=True)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    if "<rss" not in (r.text or "")[:400].lower():
        return None
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        return None
    channel = root.find("channel")
    if channel is None:
        return None
    ch_title = (channel.findtext("title") or "").strip()
    ch_title = re.sub(r"^(?:Careers|Jobs)\s+(?:at|with)\s+", "", ch_title, flags=re.I).strip()
    ch_title = re.sub(r"\s+(?:Jobs|Careers)$", "", ch_title, flags=re.I).strip()
    company = (channel.findtext(f"{SF_GOOGLE_NS}employer") or ch_title).strip() or None
    want_desc = fetch_details or with_descriptions
    jobs: list[Job] = []
    seen: set[str] = set()
    for item in channel.findall("item"):
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        job_id = (item.findtext("guid") or item.findtext(f"{SF_GOOGLE_NS}id") or "").strip()
        if not job_id and link:
            job_id = link.rstrip("/").rsplit("/", 1)[-1]
        if not raw_title or not job_id or job_id in seen:
            continue
        seen.add(job_id)
        loc = (item.findtext(f"{SF_GOOGLE_NS}location") or "").strip()
        title = raw_title
        if loc and raw_title.endswith(f"({loc})"):
            title = raw_title[: -(len(loc) + 2)].strip()
        elif not loc:
            m = SF_TITLE_LOC_RE.match(raw_title)
            if m:
                title = m.group("title").strip()
                loc = m.group("loc").strip()
        locations = [loc] if loc else []
        employer = (item.findtext(f"{SF_GOOGLE_NS}employer") or "").strip()
        desc = None
        if want_desc:
            raw_desc = item.findtext("description") or ""
            desc = _html_to_text(html.unescape(raw_desc)) if raw_desc else None
        jobs.append(
            Job(
                platform="successfactors",
                company_slug=host,
                company_name=employer or company,
                job_id=job_id,
                title=title,
                department=(item.findtext(f"{SF_GOOGLE_NS}job_function") or "").strip() or None,
                locations=locations,
                is_remote="remote" in title.lower() or any("remote" in l.lower() for l in locations),
                employment_type=None,
                apply_url=link or f"https://{host}/job/{job_id}",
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
        description="Scrape public SuccessFactors job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more SuccessFactors board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/successfactors.csv)",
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
                jobs = fetch_successfactors(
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
