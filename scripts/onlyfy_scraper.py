"""Standalone Onlyfy scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python onlyfy_scraper.py <slug>
    python onlyfy_scraper.py <slug> --details --out onlyfy_jobs.jsonl
    python onlyfy_scraper.py --input-csv "$SKILL_DIR/ats/onlyfy.csv" --max-boards 5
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

PLATFORM = "onlyfy"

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

def _normalize_date_iso(raw: object) -> str | None:
    if not raw:
        return None
    val = str(raw).strip()
    if not val:
        return None
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", val)
    if m_iso:
        return m_iso.group(1)
    m_dmy = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", val)
    if m_dmy:
        day, month, year = (int(x) for x in m_dmy.groups())
        try:
            return datetime(year, month, day).date().isoformat()
        except ValueError:
            return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(val, fmt).date().isoformat()
        except ValueError:
            continue
    return val

ONLYFY_JOB_RE = re.compile(
    r'href=["\'](/?(?:en/)?job/([a-z0-9]+))["\'][\s\S]*?'
    r'data-testid="job-title"[^>]*>([\s\S]*?)</h3>'
    r'(?:[\s\S]*?data-testid="job-more-info"[^>]*>([\s\S]*?)</div>)?',
    re.I,
)

def fetch_onlyfy(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    token = slug.strip().strip("/")
    if token.startswith("http"):
        token = token.split("//", 1)[-1].split("/", 1)[0].split(".", 1)[0]
    r = session.get(
        f"https://{token}.onlyfy.jobs/en",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
        allow_redirects=True,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    if "onlyfy.jobs" not in (r.url or "").lower():
        return None
    want_desc = fetch_details or with_descriptions
    jobs: list[Job] = []
    seen: set[str] = set()
    company = None
    tm = re.search(r"<title>([^<]+)</title>", r.text, re.I)
    if tm:
        company = html.unescape(tm.group(1)).strip() or None
    for m in ONLYFY_JOB_RE.finditer(r.text):
        path, job_id, title_html, info_html = m.group(1), m.group(2), m.group(3), m.group(4)
        title = html.unescape(re.sub(r"<[^>]+>", " ", title_html or "")).strip()
        if not job_id or not title or job_id in seen:
            continue
        seen.add(job_id)
        info = html.unescape(re.sub(r"<[^>]+>", " ", info_html or "")).strip()
        parts = [p.strip() for p in info.split("|")] if info else []
        loc = parts[0] if parts else ""
        emp = parts[1] if len(parts) > 1 else None
        posted = parts[2] if len(parts) > 2 else None
        locations = [loc] if loc else []
        apply_url = f"https://{token}.onlyfy.jobs{path if path.startswith('/') else '/' + path}"
        desc = None
        if want_desc:
            try:
                detail = session.get(apply_url, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30)
                if detail.status_code == 200:
                    desc = _json_ld_job_description(detail.text)
            except requests.RequestException:
                desc = None
            _detail_sleep()
        jobs.append(
            Job(
                platform="onlyfy",
                company_slug=token,
                company_name=company,
                job_id=job_id,
                title=title,
                department=None,
                locations=locations,
                is_remote="remote" in title.lower() or any("remote" in l.lower() for l in locations),
                employment_type=emp,
                apply_url=apply_url,
                posted_at=_normalize_date_iso(posted),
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
        description="Scrape public Onlyfy job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Onlyfy board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/onlyfy.csv)",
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
                jobs = fetch_onlyfy(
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
