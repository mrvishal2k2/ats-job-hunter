"""Standalone Pinpoint scraper.

Extracted from the vendored ``source/fetchers.py`` so this skill pack works
without importing the repository package. The normalized output matches the
``Job`` dataclass in ``source/schema.py``.

Examples:
    python pinpoint_scraper.py <slug>
    python pinpoint_scraper.py <slug> --details --out pinpoint_jobs.jsonl
    python pinpoint_scraper.py --input-csv "$SKILL_DIR/ats/pinpoint.csv" --max-boards 5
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

PLATFORM = "pinpoint"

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

def _pinpoint_location(raw_loc: object) -> str | None:
    if isinstance(raw_loc, str):
        parts = [p.strip() for p in raw_loc.split(",") if p.strip()]
    elif isinstance(raw_loc, dict):
        parts = []
        for k in ("city", "state", "province", "country", "name"):
            val = raw_loc.get(k)
            if not val:
                continue
            for piece in str(val).split(","):
                piece = piece.strip()
                if piece:
                    parts.append(piece)
    else:
        return None
    deduped: list[str] = []
    seen_parts: set[str] = set()
    for part in parts:
        key = part.lower()
        if key not in seen_parts:
            seen_parts.add(key)
            deduped.append(part)
    return ", ".join(deduped) or None

def _pinpoint_description(j: dict) -> str | None:
    sections: list[str] = []
    wt_label = (j.get("workplace_type_text") or j.get("workplace_type") or "").strip()
    if wt_label:
        sections.append(f"Work mode: {wt_label}")
    if j.get("compensation_visible") and j.get("compensation"):
        comp = _html_to_text(str(j.get("compensation")))
        if comp:
            sections.append(f"Compensation: {comp}")
    for key, header_key, fallback_header in (
        ("description", None, None),
        ("key_responsibilities", "key_responsibilities_header", "Key Responsibilities"),
        ("skills_knowledge_expertise", "skills_knowledge_expertise_header", "Skills, Knowledge and Expertise"),
        ("benefits", "benefits_header", "Benefits"),
    ):
        raw = j.get(key)
        text = _html_to_text(raw) if raw else None
        if not text:
            continue
        header = ((j.get(header_key) or fallback_header) if header_key else None)
        if header:
            sections.append(f"{str(header).strip()}\n{text}")
        else:
            sections.append(text)
    return "\n\n".join(sections) or None

def fetch_pinpoint(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.pinpointhq.com/postings.json",
        headers=UA,
        timeout=30,
        allow_redirects=False,
    )
    if r.status_code in (301, 302, 303, 307, 308, 404):
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    items = data.get("data") or [] if isinstance(data, dict) else []
    jobs = []
    seen = set()
    for j in items:
        job_meta = j.get("job") if isinstance(j.get("job"), dict) else {}
        dept = job_meta.get("department")
        if isinstance(dept, dict):
            dept = dept.get("name")
        loc_str = _pinpoint_location(j.get("location"))
        ats_id = str(j.get("id") or "")
        if not ats_id or ats_id in seen:
            continue
        seen.add(ats_id)
        wt = str(j.get("workplace_type") or "").lower()
        jobs.append(
            Job(
                platform="pinpoint",
                company_slug=slug,
                company_name=slug,
                job_id=ats_id,
                title=(j.get("title") or "").strip(),
                department=dept,
                locations=[loc_str] if loc_str else [],
                is_remote="remote" in wt or "remote" in str(j.get("employment_type") or "").lower(),
                employment_type=j.get("employment_type"),
                apply_url=j.get("url") or "",
                posted_at=j.get("first_published_at") or j.get("published_at"),
                description=_pinpoint_description(j),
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
        description="Scrape public Pinpoint job boards into normalized JSONL/CSV."
    )
    parser.add_argument("slugs", nargs="*", help="one or more Pinpoint board slugs")
    parser.add_argument(
        "--input-csv",
        help="read slugs from a CSV instead of positional arguments (for example ../ats/pinpoint.csv)",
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
                jobs = fetch_pinpoint(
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
