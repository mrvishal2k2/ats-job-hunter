"""Standalone Bizneo scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python bizneo_scraper.py <slug>
    python bizneo_scraper.py <slug> --details --out bizneo_jobs.jsonl
    python bizneo_scraper.py --input-csv "$SKILL_DIR/ats/bizneo.csv" --max-boards 5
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

PLATFORM = "bizneo"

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

JSON_LD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>', re.I)

def _json_ld_job_description(page_html: str) -> str | None:
    for m in JSON_LD_RE.finditer(page_html or ""):
        try:
            payload = json.loads(m.group(1))
        except ValueError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict) and str(item.get("@type", "")).lower() == "jobposting" and item.get("description"):
                return _html_to_text(str(item.get("description")))
    return None

BIZNEO_CARD_RE = re.compile(
    r'href="([^"]+/jobs/([^"/?#]+))"[^>]*>[\s\S]*?<div class="title">([\s\S]*?)</div>'
    r'[\s\S]*?<div class="details">([\s\S]*?)</div>',
    re.I,
)

def _bizneo_jobs_url(slug: str) -> str:
    raw = (slug or "").strip().rstrip("/")
    if not raw.startswith("http"):
        raw = f"https://{raw}"
    if not raw.endswith("/jobs"):
        raw = f"{raw}/jobs"
    return raw

def fetch_bizneo(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    url = _bizneo_jobs_url(slug)
    r = session.get(url, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30, allow_redirects=True)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    want_desc = fetch_details or with_descriptions
    jobs: list[Job] = []
    seen: set[str] = set()
    company = None
    tm = re.search(r"<title>([^<]+)</title>", r.text, re.I)
    if tm:
        company = html.unescape(tm.group(1)).strip() or None
    for m in BIZNEO_CARD_RE.finditer(r.text):
        href, job_id, title_html, details_html = m.group(1), m.group(2), m.group(3), m.group(4)
        title = html.unescape(re.sub(r"<[^>]+>", " ", title_html or "")).strip()
        if not job_id or not title or job_id in seen:
            continue
        seen.add(job_id)
        # Skip Bizneo's <span class="aggregation">Career site externo</span> badge
        # so the real city stays in locations[0].
        spans = [
            html.unescape(re.sub(r"<[^>]+>", " ", body)).strip()
            for attrs, body in re.findall(r"<span([^>]*)>([\s\S]*?)</span>", details_html or "", re.I)
            if "aggregation" not in (attrs or "").lower()
        ]
        spans = [s for s in spans if s]
        loc = spans[0] if spans else ""
        workplace = spans[1] if len(spans) > 1 else ""
        locations = [loc] if loc else []
        desc = None
        if want_desc:
            try:
                detail = session.get(href, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30)
                if detail.status_code == 200:
                    desc = _json_ld_job_description(detail.text)
            except requests.RequestException:
                desc = None
            _detail_sleep()
        wp_low = workplace.lower()
        is_hybrid = "hybrid" in wp_low or "híbrido" in wp_low or "hibrido" in wp_low
        jobs.append(
            Job(
                platform="bizneo",
                company_slug=url,
                company_name=company,
                job_id=job_id,
                title=title,
                department=None,
                locations=locations,
                is_remote=(
                    "remote" in title.lower()
                    or (("remote" in wp_low or "remoto" in wp_low) and not is_hybrid)
                    or any("remote" in l.lower() for l in locations)
                ),
                employment_type=None,
                apply_url=href,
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
        description="Scrape public Bizneo job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Bizneo board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/bizneo.csv)",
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
                jobs = fetch_bizneo(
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
