#!/usr/bin/env python3
"""Two-pass multi-ATS batch scraper, local pre-filter, and seen-job ledger.

Fetches fast list feeds sequentially across mixed ATS targets, applies
deterministic filters (title, location/remote, posted date, seen-job dedupe),
and optionally hydrates full descriptions ONLY for surviving matches.

Examples:
    python3 scripts/run_batch.py --target greenhouse:stripe --target ashby:openai --include-title engineer
    python3 scripts/run_batch.py --targets .job_hunt/targets.csv --max-age-days 30 --hydrate-details --out .job_hunt/jobs.jsonl
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))

import requests  # noqa: E402

from source import fetchers  # noqa: E402
from source.schema import Job  # noqa: E402
from source.signals import DESCRIPTION_PLATFORMS  # noqa: E402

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

FETCHERS = {
    "adp": fetchers.fetch_adp,
    "ashby": fetchers.fetch_ashby,
    "bamboohr": fetchers.fetch_bamboohr,
    "beisen": fetchers.fetch_beisen,
    "bizneo": fetchers.fetch_bizneo,
    "breezy": fetchers.fetch_breezy,
    "careerplug": fetchers.fetch_careerplug,
    "catsone": fetchers.fetch_catsone,
    "clearcompany": fetchers.fetch_clearcompany,
    "cornerstone": fetchers.fetch_cornerstone,
    "dayforce": fetchers.fetch_dayforce,
    "gem": fetchers.fetch_gem,
    "greenhouse": fetchers.fetch_greenhouse,
    "gupy": fetchers.fetch_gupy,
    "herp": fetchers.fetch_herp,
    "hireology": fetchers.fetch_hireology,
    "hiringthing": fetchers.fetch_hiringthing,
    "hrmos": fetchers.fetch_hrmos,
    "icims": fetchers.fetch_icims,
    "isolved": fetchers.fetch_isolved,
    "applicantpro": fetchers.fetch_applicantpro,
    "jazzhr": fetchers.fetch_jazzhr,
    "jobvite": fetchers.fetch_jobvite,
    "join": fetchers.fetch_join,
    "keka": fetchers.fetch_keka,
    "lever": fetchers.fetch_lever,
    "manatal": fetchers.fetch_manatal,
    "onlyfy": fetchers.fetch_onlyfy,
    "onapply": fetchers.fetch_onapply,
    "oracle": fetchers.fetch_oracle,
    "paycom": fetchers.fetch_paycom,
    "paylocity": fetchers.fetch_paylocity,
    "personio": fetchers.fetch_personio,
    "pinpoint": fetchers.fetch_pinpoint,
    "recruitee": fetchers.fetch_recruitee,
    "recruiterbox": fetchers.fetch_recruiterbox,
    "rippling": fetchers.fetch_rippling,
    "smartrecruiters": fetchers.fetch_smartrecruiters,
    "softgarden": fetchers.fetch_softgarden,
    "successfactors": fetchers.fetch_successfactors,
    "talentio": fetchers.fetch_talentio,
    "teamtailor": fetchers.fetch_teamtailor,
    "ukg": fetchers.fetch_ukg,
    "workable": fetchers.fetch_workable,
    "workday": fetchers.fetch_workday,
    "zohorecruit": fetchers.fetch_zohorecruit,
}


def _split_comma_patterns(raw: str) -> list[str]:
    """Split on unescaped commas outside (...), [...], and {...}."""
    parts: list[str] = []
    buf: list[str] = []
    paren = 0
    bracket = 0
    brace = 0
    escaped = False
    for ch in raw:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == "[" and bracket == 0:
            bracket = 1
        elif ch == "]" and bracket == 1:
            bracket = 0
        elif bracket == 0:
            if ch == "(":
                paren += 1
            elif ch == ")" and paren > 0:
                paren -= 1
            elif ch == "{":
                brace += 1
            elif ch == "}" and brace > 0:
                brace -= 1
            elif ch == "," and paren == 0 and brace == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _parse_patterns(raw_items: list[str]) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    for item in raw_items:
        for part in _split_comma_patterns(item):
            cleaned = part.strip()
            if not cleaned:
                continue
            try:
                patterns.append(re.compile(cleaned, re.I))
            except re.error as exc:
                print(
                    f"[warn] invalid regex {cleaned!r} ({exc}); falling back to literal match",
                    file=sys.stderr,
                )
                patterns.append(re.compile(re.escape(cleaned), re.I))
    return patterns


def _load_target_names(targets_path: str | None) -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    if not targets_path:
        return names
    path = Path(targets_path)
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.lstrip()
    is_jsonl = path.suffix.lower() == ".jsonl" or stripped.startswith("{")
    if is_jsonl:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            plat = (row.get("platform") or "").strip().lower()
            slug = (row.get("slug") or row.get("company_slug") or "").strip()
            cname = (row.get("company_name") or "").strip()
            if plat and slug and cname:
                names[(plat, slug)] = cname
    else:
        for row in csv.DictReader(text.splitlines()):
            plat = (row.get("platform") or "").strip().lower()
            slug = (row.get("slug") or row.get("company_slug") or "").strip()
            cname = (row.get("company_name") or "").strip()
            if plat and slug and cname:
                names[(plat, slug)] = cname
    return names


def _dedupe_locations(locations: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for loc in locations:
        cleaned = str(loc or "").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _parse_targets(targets_path: str | None, inline_targets: list[str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in inline_targets:
        if ":" not in raw:
            raise SystemExit(f"invalid --target {raw!r}; expected <platform>:<slug>")
        plat, slug = raw.split(":", 1)
        plat, slug = plat.strip().lower(), slug.strip()
        if plat not in FETCHERS:
            raise SystemExit(f"unknown platform {plat!r} in --target {raw!r}")
        if slug:
            pairs.append((plat, slug))

    if targets_path:
        path = Path(targets_path)
        text = path.read_text(encoding="utf-8-sig")
        stripped = text.lstrip()
        is_jsonl = path.suffix.lower() == ".jsonl" or stripped.startswith("{")
        if is_jsonl:
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                plat = (row.get("platform") or "").strip().lower()
                slug = (row.get("slug") or row.get("company_slug") or "").strip()
                if plat not in FETCHERS:
                    raise SystemExit(f"unknown platform {plat!r} in {targets_path}")
                if slug:
                    pairs.append((plat, slug))
        else:
            reader = csv.DictReader(text.splitlines())
            for row in reader:
                plat = (row.get("platform") or "").strip().lower()
                slug = (row.get("slug") or row.get("company_slug") or "").strip()
                if not plat or not slug:
                    continue
                if plat not in FETCHERS:
                    raise SystemExit(f"unknown platform {plat!r} in {targets_path}")
                pairs.append((plat, slug))

    return list(dict.fromkeys(pairs))


def _load_seen(seen_path: Path | None) -> set[tuple[str, str, str]]:
    seen: set[tuple[str, str, str]] = set()
    if not seen_path or not seen_path.exists():
        return seen
    with seen_path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            plat = rec.get("platform")
            cslug = rec.get("company_slug")
            jid = rec.get("job_id")
            if plat and cslug is not None and jid is not None:
                seen.add((str(plat), str(cslug), str(jid)))
    return seen


def _append_seen(seen_path: Path, jobs: list[Job]) -> None:
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    with seen_path.open("a", encoding="utf-8", newline="\n") as handle:
        for job in jobs:
            handle.write(
                json.dumps(
                    {
                        "platform": job.platform,
                        "company_slug": job.company_slug,
                        "job_id": job.job_id,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


def _parse_posted_date(posted_at: str | None) -> date | None:
    if not posted_at:
        return None
    val = posted_at.strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", val)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m_us = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", val)
    if m_us:
        first, second, year = (int(part) for part in m_us.groups())
        if first > 12:
            month, day = second, first
        elif second > 12:
            month, day = first, second
        else:
            month, day = first, second
        try:
            return date(year, month, day)
        except ValueError:
            return None
    m_dmy = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", val)
    if m_dmy:
        day, month, year = (int(part) for part in m_dmy.groups())
        try:
            return date(year, month, day)
        except ValueError:
            return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(val, fmt).date()
        except ValueError:
            continue
    return None


HTML_TAG_RE = re.compile(
    r"</?(?:p|div|br|ul|ol|li|h[1-6]|span|a|strong|em|b|i|section|article|table|tr|td|th|style|script)\b[^>]*>",
    re.I,
)


def _clean_description(desc: str | None) -> str | None:
    """Convert HTML job descriptions to compact plain text without mangling plain text."""
    if not desc:
        return None
    text = fetchers._html_to_text(desc) if HTML_TAG_RE.search(desc) else desc
    if not text:
        return None
    text = text.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return cleaned or None


def _passes_age_filter(
    posted_at: str | None,
    max_age_days: int | None,
    drop_undated: bool,
    today_utc: date,
) -> bool:
    if max_age_days is None:
        return True
    posted_date = _parse_posted_date(posted_at)
    if posted_date is None:
        return not drop_undated
    return (today_utc - posted_date).days <= max_age_days


def _is_remote_job(job: Job) -> bool:
    if job.is_remote:
        return True
    if "remote" in job.title.lower():
        return True
    return any("remote" in loc.lower() for loc in job.locations)


def _matches_any(patterns: list[re.Pattern[str]], texts: list[str]) -> bool:
    return any(p.search(txt) for txt in texts for p in patterns)


def _has_unknown_locations(job: Job) -> bool:
    """True when a feed only exposes a placeholder such as '3 Locations'."""
    return any(fetchers.WORKDAY_MULTI_RE.match((loc or "").strip()) for loc in job.locations)


def _passes_location_filters(
    job: Job,
    location_pats: list[re.Pattern[str]],
    exclude_location: list[re.Pattern[str]],
    include_remote: bool,
) -> bool:
    """Location matching that understands multi-location and split-location feeds.

    - Patterns are matched against each location element *and* the joined
      location string, so `austin.*tx` matches `['Austin', 'TX', 'United States']`
      and `remote.*india` matches `['Remote', 'India']`.
    - `--exclude-location` never inspects the job title.
    - With an include filter, a multi-office posting stays when at least one
      include-matching office is not excluded (e.g. Europe kept, US dropped).
    """
    locations = [loc for loc in job.locations if loc]
    joined = ", ".join(locations)
    remote = _is_remote_job(job)

    if location_pats:
        include_hit = _matches_any(location_pats, [*locations, joined])
        if not include_hit and not (include_remote and remote):
            return False

    if not exclude_location or not locations:
        return True

    if location_pats:
        include_elements = [
            loc for loc in locations if _matches_any(location_pats, [loc])
        ]
        if include_elements:
            if all(_matches_any(exclude_location, [loc]) for loc in include_elements):
                return False
            return True
        # Include matched only the joined representation (or via --include-remote).
        return not _matches_any(exclude_location, [joined])

    return not _matches_any(exclude_location, [joined])


def _passes_filters(
    job: Job,
    include_title: list[re.Pattern[str]],
    exclude_title: list[re.Pattern[str]],
    location_pats: list[re.Pattern[str]],
    exclude_location: list[re.Pattern[str]],
    include_remote: bool,
    remote_only: bool,
    max_age_days: int | None,
    drop_undated: bool,
    today_utc: date,
    allow_unknown_location: bool = False,
) -> bool:
    title = job.title or ""
    if include_title and not any(p.search(title) for p in include_title):
        return False
    if exclude_title and any(p.search(title) for p in exclude_title):
        return False

    remote = _is_remote_job(job)
    if remote_only and not remote:
        return False

    if location_pats and not _passes_location_filters(
        job, location_pats, exclude_location, include_remote
    ):
        if not (allow_unknown_location and _has_unknown_locations(job)):
            return False
    elif exclude_location and not _passes_location_filters(
        job, [], exclude_location, include_remote
    ):
        return False

    return _passes_age_filter(job.posted_at, max_age_days, drop_undated, today_utc)


def _hydrate_job(
    job: Job,
    target_slug: str,
    session: requests.Session,
) -> bool:
    """Populate description (and Workday startDate if missing). Return True if a request was made."""
    plat = job.platform
    if plat == "greenhouse":
        job.description = fetchers.greenhouse_job_detail(target_slug, job.job_id, session)
        return True
    if plat == "lever":
        job.description = fetchers.lever_job_detail(target_slug, job.job_id, session)
        return True
    if plat == "smartrecruiters":
        job.description = fetchers.smartrecruiters_job_detail(target_slug, job.job_id, session)
        return True
    if plat == "workday":
        desc, start_date, locations = fetchers.workday_job_detail_full(
            target_slug, job.job_id, session
        )
        job.description = desc
        if locations:
            job.locations = locations
        if not job.posted_at and start_date:
            job.posted_at = start_date
        return True
    if plat == "bamboohr":
        desc, posted_at = fetchers.bamboohr_job_detail(target_slug, job.job_id, session)
        job.description = desc
        if not job.posted_at and posted_at:
            job.posted_at = posted_at
        return True
    if plat == "join" and job.apply_url:
        id_param = job.apply_url.rstrip("/").rsplit("/", 1)[-1]
        desc, posted_at = fetchers._join_detail(target_slug, id_param, session)
        job.description = desc
        if not job.posted_at and posted_at:
            job.posted_at = posted_at
        return True
    return False


def _flatten_row(job: Job) -> dict:
    row = job.to_dict()
    row["locations"] = " | ".join(row.get("locations") or [])
    return row


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run a sequential two-pass multi-ATS job scrape with local filtering."
    )
    parser.add_argument("--targets", help="CSV or JSONL file containing platform and slug columns")
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        help="inline target as <platform>:<slug> (repeatable)",
    )
    parser.add_argument("--max-boards", type=int, help="cap total boards scraped")
    parser.add_argument("--max-jobs-per-board", type=int, help="cap jobs kept per board after fetch")
    parser.add_argument(
        "--include-title",
        action="append",
        default=[],
        help="keep jobs whose title matches any pattern (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--exclude-title",
        action="append",
        default=[],
        help="drop jobs whose title matches any pattern (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--location",
        action="append",
        default=[],
        help="keep jobs matching any location pattern (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--exclude-location",
        action="append",
        default=[],
        help="drop jobs whose locations match any pattern, even when remote (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--include-remote",
        dest="include_remote",
        action="store_true",
        default=False,
        help="allow remote jobs from any region to pass --location filtering (default: disabled)",
    )
    parser.add_argument(
        "--no-include-remote",
        dest="include_remote",
        action="store_false",
        help="require --location match even for remote jobs (default)",
    )
    parser.add_argument("--remote-only", action="store_true", help="keep only remote jobs")
    parser.add_argument("--max-age-days", type=int, help="keep postings published within N days")
    parser.add_argument(
        "--drop-undated",
        action="store_true",
        help="drop jobs with null posted_at when --max-age-days is set",
    )
    parser.add_argument(
        "--include-desc",
        action="append",
        default=[],
        help="keep jobs whose title/description matches any pattern after hydration (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--exclude-desc",
        action="append",
        default=[],
        help="drop jobs whose title/description matches any pattern after hydration (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--keep-missing-desc",
        action="store_true",
        help="when --include-desc is set, retain jobs whose description is null (for manual verification) instead of dropping them",
    )
    parser.add_argument(
        "--workday-search",
        default="",
        help="optional searchText passed to Workday boards (speeds up large enterprise tenants)",
    )
    parser.add_argument(
        "--workday-country",
        action="append",
        default=[],
        help="optional country name(s) (e.g. India, 'United States') resolved via Workday facets before paginating (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--plain-text",
        dest="plain_text",
        action="store_true",
        default=True,
        help="strip HTML markup from descriptions to compact plain text (default: enabled)",
    )
    parser.add_argument(
        "--raw-html",
        dest="plain_text",
        action="store_false",
        help="preserve raw HTML in descriptions instead of converting to plain text",
    )
    parser.add_argument("--seen-file", help="JSONL ledger of previously seen (platform, company_slug, job_id)")
    parser.add_argument(
        "--update-seen",
        action="store_true",
        help="append newly emitted jobs to --seen-file",
    )
    parser.add_argument(
        "--hydrate-details",
        action="store_true",
        help="Pass 2: hydrate descriptions on surviving jobs missing description",
    )
    parser.add_argument(
        "--max-hydrate",
        type=int,
        default=50,
        help="max detail requests in Pass 2 (default: 50)",
    )
    parser.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    parser.add_argument("--out", default="-", help="output path; use - for stdout (default: -)")
    args = parser.parse_args()

    targets = _parse_targets(args.targets, args.target)
    if not targets:
        parser.error("provide --targets and/or at least one --target <platform>:<slug>")
    if args.max_boards and args.max_boards > 0:
        targets = targets[: args.max_boards]
    target_names = _load_target_names(args.targets)

    include_title = _parse_patterns(args.include_title)
    exclude_title = _parse_patterns(args.exclude_title)
    location_pats = _parse_patterns(args.location)
    exclude_location = _parse_patterns(args.exclude_location)
    include_desc = _parse_patterns(args.include_desc)
    exclude_desc = _parse_patterns(args.exclude_desc)
    workday_countries = [
        part.strip()
        for raw in args.workday_country
        for part in _split_comma_patterns(raw)
        if part.strip()
    ]
    seen_path = Path(args.seen_file) if args.seen_file else None
    seen_keys = _load_seen(seen_path)
    today_utc = datetime.now(timezone.utc).date()

    session = requests.Session()
    session.headers.update(fetchers.UA)

    boards_ok = 0
    boards_failed = 0
    raw_fetched = 0
    dedup_seen: set[tuple[str, str, str]] = set()
    surviving: list[tuple[Job, str]] = []

    for index, (platform, target_slug) in enumerate(targets, 1):
        print(f"[{index}/{len(targets)}] {platform}:{target_slug}", file=sys.stderr, flush=True)
        fetcher = FETCHERS[platform]
        # Greenhouse's ?content=false response drops departments and offices,
        # which hides multi-office/remote locations. When location or description
        # filtering needs that metadata, request content=true (one list request)
        # instead of N+1 detail calls.
        # Manatal, CareerPlug, and Paylocity also expose descriptions in the
        # same list response (zero extra requests).
        if platform == "greenhouse":
            want_content = bool(
                location_pats or exclude_location or include_desc or exclude_desc
            )
        elif platform in (
            "manatal",
            "careerplug",
            "paylocity",
            "zohorecruit",
            "hiringthing",
            "oracle",
            "clearcompany",
            "hrmos",
            "paycom",
            "successfactors",
            "beisen",
        ):
            want_content = bool(
                args.hydrate_details or include_desc or exclude_desc
            )
        else:
            want_content = False
        try:
            if platform == "workday" and (args.workday_search or workday_countries):
                applied_facets = None
                if workday_countries:
                    facets, facet_cnt = fetchers.workday_location_country_facets(
                        target_slug, workday_countries, session
                    )
                    if facets:
                        applied_facets = facets
                        print(
                            f"[info] workday:{target_slug}: facet filter {list(facets.keys())[0]} "
                            f"({sum(len(v) for v in facets.values())} ids, est_total={facet_cnt})",
                            file=sys.stderr,
                            flush=True,
                        )
                jobs = fetcher(
                    target_slug,
                    session,
                    fetch_details=False,
                    with_descriptions=want_content,
                    search_text=args.workday_search,
                    applied_facets=applied_facets,
                )
                if jobs is None and applied_facets:
                    # Fall back cleanly if the tenant rejects the applied facet.
                    jobs = fetcher(
                        target_slug,
                        session,
                        fetch_details=False,
                        with_descriptions=want_content,
                        search_text=args.workday_search,
                    )
            else:
                jobs = fetcher(
                    target_slug,
                    session,
                    fetch_details=False,
                    with_descriptions=want_content,
                )
        except Exception as exc:
            boards_failed += 1
            print(f"[error] {platform}:{target_slug}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            continue
        if jobs is None:
            boards_failed += 1
            print(f"[miss] {platform}:{target_slug}: board not found", file=sys.stderr, flush=True)
            continue

        boards_ok += 1
        raw_fetched += len(jobs)
        if platform == "workday" and len(jobs) >= 2000:
            print(
                f"[warn] {platform}:{target_slug}: fetched {len(jobs)} jobs (Workday 2,000-offset cap reached; results may be truncated)",
                file=sys.stderr,
                flush=True,
            )
        elif platform == "teamtailor" and len(jobs) == 100:
            print(
                f"[warn] {platform}:{target_slug}: fetched 100 jobs (Teamtailor RSS feed cap reached; results may be truncated)",
                file=sys.stderr,
                flush=True,
            )

        fallback_name = target_names.get((platform, target_slug), "")
        board_kept = 0
        for job in jobs:
            if job.title and "\xa0" in job.title:
                job.title = job.title.replace("\xa0", " ")
            if not (job.company_name or "").strip() and fallback_name:
                job.company_name = fallback_name
            if job.locations:
                job.locations = _dedupe_locations(job.locations)
            key = (job.platform, job.company_slug, job.job_id)
            if key in dedup_seen or key in seen_keys:
                continue
            allow_unknown = bool(
                args.hydrate_details
                and platform == "workday"
                and _has_unknown_locations(job)
            )
            if _passes_filters(
                job,
                include_title=include_title,
                exclude_title=exclude_title,
                location_pats=location_pats,
                exclude_location=exclude_location,
                include_remote=args.include_remote,
                remote_only=args.remote_only,
                max_age_days=args.max_age_days,
                drop_undated=args.drop_undated,
                today_utc=today_utc,
                allow_unknown_location=allow_unknown,
            ):
                if (
                    args.max_jobs_per_board
                    and args.max_jobs_per_board > 0
                    and board_kept >= args.max_jobs_per_board
                ):
                    break
                # Mark dedupe only after a row survives filters. Workable emits
                # one row per office with the same job_id, so an early NY row
                # must not consume the key before a Chicago row is evaluated.
                dedup_seen.add(key)
                surviving.append((job, target_slug))
                board_kept += 1

        print(
            f"[ok] {platform}:{target_slug}: fetched={len(jobs)}, pass1_kept={board_kept}",
            file=sys.stderr,
            flush=True,
        )

    hydrated = 0
    if args.hydrate_details and args.max_hydrate > 0:
        # Resolve Workday "N Locations" placeholders first so the strict
        # post-hydration location check can make a real decision.
        hydration_order = sorted(
            surviving,
            key=lambda pair: 0 if _has_unknown_locations(pair[0]) else 1,
        )
        for job, target_slug in hydration_order:
            if hydrated >= args.max_hydrate:
                break
            if job.description is not None:
                continue
            try:
                called = _hydrate_job(job, target_slug, session)
            except Exception as exc:
                print(
                    f"[hydrate-error] {job.platform}:{target_slug}:{job.job_id}: "
                    f"{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            if called:
                hydrated += 1
                fetchers._detail_sleep()

    emitted_jobs: list[Job] = []
    dropped_stale = 0
    dropped_desc = 0
    dropped_location = 0
    skipped_unhydrated_budget = 0
    skipped_no_desc_platform = 0
    for job, _ in surviving:
        if job.locations:
            job.locations = _dedupe_locations(job.locations)
        if (location_pats or exclude_location) and not _passes_location_filters(
            job, location_pats, exclude_location, args.include_remote
        ):
            dropped_location += 1
            continue
        if not _passes_age_filter(job.posted_at, args.max_age_days, args.drop_undated, today_utc):
            dropped_stale += 1
            continue
        if args.plain_text and job.description:
            job.description = _clean_description(job.description)
        if include_desc or exclude_desc:
            if include_desc and job.description is None:
                if args.keep_missing_desc:
                    emitted_jobs.append(job)
                    continue
                if job.platform in DESCRIPTION_PLATFORMS:
                    skipped_unhydrated_budget += 1
                else:
                    skipped_no_desc_platform += 1
                continue
            haystack = f"{job.title or ''}\n{job.description or ''}"
            if include_desc and not any(p.search(haystack) for p in include_desc):
                dropped_desc += 1
                continue
            if exclude_desc and any(p.search(haystack) for p in exclude_desc):
                dropped_desc += 1
                continue
        emitted_jobs.append(job)

    out_path = Path(args.out) if args.out != "-" else None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out = out_path.open("w", encoding="utf-8", newline="")
    else:
        out = sys.stdout

    try:
        if args.format == "csv":
            writer = csv.DictWriter(out, fieldnames=JOB_FIELDS, lineterminator="\n")
            writer.writeheader()
            for job in emitted_jobs:
                writer.writerow(_flatten_row(job))
        else:
            for job in emitted_jobs:
                out.write(json.dumps(job.to_dict(), ensure_ascii=False) + "\n")
    finally:
        if out is not sys.stdout:
            out.close()

    if args.update_seen and seen_path is not None and emitted_jobs:
        _append_seen(seen_path, emitted_jobs)

    unverifiable_no_desc = sum(1 for j in emitted_jobs if not j.description)
    undated = sum(1 for j in emitted_jobs if not j.posted_at)
    extra = []
    if dropped_location:
        extra.append(f"dropped_location={dropped_location}")
    if dropped_stale:
        extra.append(f"dropped_stale={dropped_stale}")
    if dropped_desc:
        extra.append(f"dropped_desc={dropped_desc}")
    if skipped_unhydrated_budget:
        extra.append(
            f"skipped_unhydrated_budget={skipped_unhydrated_budget} (raise --max-hydrate to screen them)"
        )
    if skipped_no_desc_platform:
        extra.append(
            f"skipped_no_desc_platform={skipped_no_desc_platform} (platform exposes no description; use --keep-missing-desc to retain)"
        )
    if unverifiable_no_desc:
        extra.append(f"no_desc={unverifiable_no_desc}")
    if undated:
        extra.append(f"undated={undated}")
    suffix = f", {', '.join(extra)}" if extra else ""
    print(
        f"[done] boards={boards_ok} ok, {boards_failed} failed/missing, "
        f"fetched={raw_fetched}, matched={len(emitted_jobs)}, hydrated={hydrated}{suffix}",
        file=sys.stderr,
    )
    return 0 if boards_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
