"""Standalone ApplicantPro scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python applicantpro_scraper.py <slug>
    python applicantpro_scraper.py <slug> --details --out applicantpro_jobs.jsonl
    python applicantpro_scraper.py --input-csv "$SKILL_DIR/ats/applicantpro.csv" --max-boards 5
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

PLATFORM = "applicantpro"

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

ISOLVED_DOMAIN_ID_RE = re.compile(r"/images/\d+/(\d+)/")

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

def _fetch_isolved_family(
    platform: str,
    host_suffix: str,
    slug: str,
    session: requests.Session,
    fetch_details: bool = False,
    with_descriptions: bool = False,
) -> list[Job] | None:
    token = slug.strip().strip("/")
    if token.startswith("http"):
        token = (token.split("//", 1)[-1].split("/", 1)[0].split(".", 1)[0])
    base = f"https://{token}.{host_suffix}"
    r = session.get(f"{base}/jobs/", headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30, allow_redirects=True)
    if r.status_code == 404 or "notset.php" in (r.url or "").lower() or "typed the url for this website incorrectly" in (r.text or "").lower():
        return None
    r.raise_for_status()
    ids = ISOLVED_DOMAIN_ID_RE.findall(r.text)
    if not ids:
        return None
    rj = session.get(
        f"{base}/core/jobs/{ids[0]}",
        params={"getParams": "{}"},
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    if rj.status_code == 404:
        return None
    rj.raise_for_status()
    try:
        payload = rj.json()
    except ValueError:
        return None
    raw_jobs = ((payload.get("data") or {}).get("jobs") or []) if isinstance(payload, dict) else []
    want_desc = fetch_details or with_descriptions
    jobs: list[Job] = []
    seen: set[str] = set()
    company = None
    title_m = re.search(r"<title>\s*Job Listings\s*-\s*([^<]+?)\s*Jobs\s*</title>", r.text, re.I)
    if title_m:
        company = html.unescape(title_m.group(1)).strip() or None
    for j in raw_jobs:
        if not isinstance(j, dict):
            continue
        job_id = str(j.get("id") or "").strip()
        title = (j.get("title") or "").strip()
        if not job_id or not title or job_id in seen:
            continue
        seen.add(job_id)
        loc = (j.get("jobLocation") or "").strip()
        if not loc:
            loc = ", ".join(p for p in ((j.get("city") or "").strip(), (j.get("abbreviation") or j.get("stateName") or "").strip(), (j.get("iso3") or "").strip()) if p)
        locations = [loc] if loc else []
        apply_url = (j.get("jobUrl") or "").strip() or f"{base}/jobs/{job_id}"
        desc = None
        if want_desc:
            try:
                detail = session.get(apply_url, headers={**UA, "User-Agent": "Mozilla/5.0"}, timeout=30)
                if detail.status_code == 200:
                    desc = _json_ld_job_description(detail.text)
            except requests.RequestException:
                desc = None
            _detail_sleep()
        workplace = str(j.get("workplaceType") or "").lower()
        jobs.append(
            Job(
                platform=platform,
                company_slug=token,
                company_name=company,
                job_id=job_id,
                title=title,
                department=(j.get("jobCategory") or j.get("customCategory") or "").strip() or None,
                locations=locations,
                is_remote="remote" in workplace or "remote" in title.lower() or any("remote" in l.lower() for l in locations),
                employment_type=(j.get("employmentType") or "").strip() or None,
                apply_url=apply_url,
                posted_at=_normalize_date_iso(j.get("startDateRef")),
                description=desc,
                scraped_at=_now(),
            )
        )
    return jobs

def fetch_applicantpro(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    return _fetch_isolved_family("applicantpro", "applicantpro.com", slug, session, fetch_details, with_descriptions)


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
        description="Scrape public ApplicantPro job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more ApplicantPro board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/applicantpro.csv)",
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
                jobs = fetch_applicantpro(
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
