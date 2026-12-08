"""Standalone iCIMS scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python icims_scraper.py <slug>
    python icims_scraper.py <slug> --details --out icims_jobs.jsonl
    python icims_scraper.py --input-csv "$SKILL_DIR/ats/icims.csv" --max-boards 5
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

PLATFORM = "icims"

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

ICIMS_CARD_RE = re.compile(
    r'<li[^>]+class="[^"]*iCIMS_JobCardItem[^"]*"[^>]*>(?P<body>.*?)</li>',
    re.DOTALL | re.IGNORECASE,
)

ICIMS_ANCHOR_RE = re.compile(
    r'<a[^>]+href="(?P<href>https?://[^"]*?/jobs/(?P<id>\d+)/[^"]*?/job[^"]*)"[^>]*'
    r'class="[^"]*iCIMS_Anchor[^"]*"[^>]*>(?P<inner>.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)

ICIMS_TITLE_RE = re.compile(r"<h3[^>]*>(?P<title>.*?)</h3>", re.DOTALL | re.IGNORECASE)

ICIMS_LOCATION_RE = re.compile(
    r'<span[^>]+class="[^"]*sr-only[^"]*field-label[^"]*"[^>]*>\s*Job Locations\s*</span>'
    r"\s*<span[^>]*>\s*(?P<loc>[^<]*?)\s*</span>",
    re.DOTALL | re.IGNORECASE,
)

ICIMS_DATE_RE = re.compile(
    r'<span[^>]+title="(?P<date>\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)"',
    re.IGNORECASE,
)

ICIMS_HEADER_RE = re.compile(
    r"<dt[^>]*>(?P<label_html>.*?)</dt>\s*<dd[^>]*>\s*<span[^>]*>(?P<value>.*?)</span>",
    re.DOTALL | re.IGNORECASE,
)

ICIMS_DESC_RE = re.compile(
    r'<div[^>]+class="[^"]*col-xs-12[^"]*description[^"]*"[^>]*>(?P<desc>.*?)</div>',
    re.DOTALL | re.IGNORECASE,
)

ICIMS_TAG_RE = re.compile(r"<[^>]+>")

def _icims_strip(html_text: str) -> str:
    return html.unescape(ICIMS_TAG_RE.sub(" ", html_text)).strip()

def _icims_header_value(card_body: str, label: str) -> str | None:
    needle = label.lower()
    for tag in ICIMS_HEADER_RE.finditer(card_body):
        if _icims_strip(tag.group("label_html")).lower() == needle:
            return _icims_strip(tag.group("value")) or None
    return None

def fetch_icims(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    # Host rules: full URL -> used as is; a host label already containing
    # "careers-" (including `careers-`, `uscareers-` and regional variants like
    # `pilot-careers-acme`) is the host itself; any other slug gets "careers-"
    # prepended.
    from urllib.parse import urlparse

    if slug.startswith("http"):
        base = slug.rstrip("/")
        host = urlparse(base).hostname or ""
    elif slug.startswith(("careers-", "uscareers-")) or "-careers-" in slug:
        base = f"https://{slug}.icims.com"
        host = f"{slug}.icims.com"
    else:
        base = f"https://careers-{slug}.icims.com"
        host = f"careers-{slug}.icims.com"
    company = host[:-len(".icims.com")] if host.endswith(".icims.com") else host
    for prefix in ("careers-", "uscareers-"):
        if company.startswith(prefix):
            company = company[len(prefix):]
            break
    company = company.split(".", 1)[0]
    jobs = []
    seen = set()
    for page in range(200):
        r = session.get(
            f"{base}/jobs/search",
            params={"ss": "1", "pr": page, "in_iframe": "1"},
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            if page == 0:
                return None
            break
        r.raise_for_status()
        page_new = 0
        for card in ICIMS_CARD_RE.finditer(r.text):
            body = card.group("body")
            anchor = ICIMS_ANCHOR_RE.search(body)
            if not anchor:
                continue
            ats_id = anchor.group("id")
            if ats_id in seen:
                continue
            seen.add(ats_id)
            tm = ICIMS_TITLE_RE.search(anchor.group("inner"))
            if not tm:
                continue
            title = _icims_strip(tm.group("title"))
            if not title:
                continue
            loc_m = ICIMS_LOCATION_RE.search(body)
            loc_str = _icims_strip(loc_m.group("loc")) if loc_m else None
            if not loc_str:
                parts = {}
                for tag in ICIMS_HEADER_RE.finditer(body):
                    label = _icims_strip(tag.group("label_html")).lower()
                    value = _icims_strip(tag.group("value"))
                    if not value:
                        continue
                    if "city" in label:
                        parts["city"] = value
                    elif "state" in label or "province" in label:
                        parts["state"] = value
                    elif "country" in label:
                        parts["country"] = value
                if parts:
                    loc_str = ", ".join(parts.get(k) for k in ("city", "state", "country") if parts.get(k))
            date_m = ICIMS_DATE_RE.search(body)
            posted_at = None
            if date_m:
                try:
                    posted_at = datetime.strptime(
                        date_m.group("date").strip(), "%m/%d/%Y %I:%M %p"
                    ).date().isoformat()
                except ValueError:
                    pass
            desc_m = ICIMS_DESC_RE.search(body)
            jobs.append(
                Job(
                    platform="icims",
                    company_slug=slug,
                    company_name=company,
                    job_id=ats_id,
                    title=title,
                    department=_icims_header_value(body, "Category"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=bool(loc_str and "remote" in loc_str.lower()),
                    apply_url=html.unescape(anchor.group("href")),
                    posted_at=posted_at,
                    description=_html_to_text(desc_m.group("desc")) if desc_m else None,
                    scraped_at=_now(),
                )
            )
            page_new += 1
        if page_new == 0:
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
        description="Scrape public iCIMS job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more iCIMS board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/icims.csv)",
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
                jobs = fetch_icims(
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
