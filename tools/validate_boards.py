#!/usr/bin/env python3
"""Offline structural validation + sampled live probes for ats_skill_pack board lists.

- Reads data/all_comp.csv (relative to pack root).
- Flags likely-invalid slugs with reason codes + confidence.
- Live-probes a stratified random sample to estimate dead rates.
- Writes data/possible_invalid.csv and data/validation_report.md.

Stdlib + requests only. Idempotent. No source list mutation.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Semaphore
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

import requests

PACK_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PACK_ROOT / "data"
SKILLS_DIR = PACK_ROOT / "skills"
ALL_COMP = DATA_DIR / "all_comp.csv"
OUT_CSV = DATA_DIR / "possible_invalid.csv"
OUT_REPORT = DATA_DIR / "validation_report.md"

UA = "ats-jobs-skill-pack-validator/1.0 (+polite-sample; contact=local-audit)"
TIMEOUT = 15
GLOBAL_CONCURRENCY = 8
PER_HOST_CONCURRENCY = 2
SLEEP_MIN = 0.15
SLEEP_MAX = 0.35
SAMPLE_PER_PLATFORM = 50
SAMPLE_PER_RULE = 10
SEED = 20261205

# Platforms whose slug is used as a DNS subdomain label (single label) in <slug>.<host>
SUBDOMAIN_PLATFORMS = {
    "ashby",  # jobs.ashbyhq.com/{slug} (path) but slug should be url-safe token
    "bamboohr",
    "breezy",
    "gem",  # path
    "greenhouse",  # path
    "herp",  # path
    "jazzhr",
    "jobvite",  # path
    "join",  # path
    "keka",
    "lever",  # path
    "personio",
    "pinpoint",
    "recruitee",
    "recruiterbox",
    "rippling",  # path
    "smartrecruiters",  # path
    "softgarden",
    "teamtailor",
    "workable",  # path
}

# Actually split by how slug is used
PATH_TOKEN_PLATFORMS = {"ashby", "gem", "greenhouse", "herp", "jobvite", "join", "lever", "rippling", "smartrecruiters", "workable"}
SUBDOMAIN_TOKEN_PLATFORMS = {"bamboohr", "breezy", "jazzhr", "keka", "personio", "pinpoint", "recruitee", "recruiterbox", "softgarden", "teamtailor"}
SPECIAL_PLATFORMS = {"workday", "dayforce", "icims", "cornerstone"}

RESERVED = {
    "www", "api", "app", "test", "demo", "example", "jobs", "careers", "career",
    "null", "none", "admin", "static", "assets", "cdn", "mail", "ftp", "localhost",
    "staging", "dev", "prod", "internal", "help", "support", "status",
}

# Known-good example slugs from skills docs (controls)
EXAMPLE_SLUGS = {
    "ashby": "openai",
    "bamboohr": "1to1",
    "breezy": "sidelineswap",
    "cornerstone": "jpshealthnet",
    "dayforce": "4refuel/CANDIDATEPORTAL",
    "gem": "43north",
    "greenhouse": "stripe",
    "herp": "awj2020",
    "icims": "thekeycan",
    "jazzhr": "malinandgoetz",
    "jobvite": "aarete",
    "join": "alagoai",
    "keka": "21kschool",
    "lever": "paytm",
    "personio": "effzeh",
    "pinpoint": "10kai",
    "recruitee": "11bitstudios",
    "recruiterbox": "twonice",
    "rippling": "15-lightyears-careers",
    "smartrecruiters": "01Systems",
    "softgarden": "2m-gruppe",
    "teamtailor": "nordddb",
    "workable": "1000heads",
    "workday": "wasatchproperty.wd1.summit",
}

BOGUS_SLUG = "zzq-nonexistent-8f3k29"


@dataclass
class Flag:
    platform: str
    slug: str
    company_name: str
    domain: str
    reason: str
    confidence: str  # high|medium|low
    evidence: str
    kind: str = "offline"  # offline|live|data_quality


@dataclass
class ProbeResult:
    platform: str
    slug: str
    status: str  # alive|empty|dead|unverifiable
    detail: str
    http_status: Optional[int] = None


_host_sems: Dict[str, Semaphore] = {}
_host_lock = Lock()
_global_sem = Semaphore(GLOBAL_CONCURRENCY)


def _host_sem(host: str) -> Semaphore:
    with _host_lock:
        if host not in _host_sems:
            _host_sems[host] = Semaphore(PER_HOST_CONCURRENCY)
        return _host_sems[host]


def _sleep():
    time.sleep(random.uniform(SLEEP_MIN, SLEEP_MAX))


def _is_valid_subdomain_label(s: str) -> bool:
    # DNS label: 1-63 chars, alnum or hyphen, no leading/trailing hyphen.
    # We allow uppercase because some platforms (SmartRecruiters) are case-sensitive paths but
    # still URL-safe; for actual DNS subdomains uppercase is fine too.
    return bool(re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$", s))


def _is_valid_path_token(s: str) -> bool:
    # Conservative: URL path segment token commonly used by these ATSes.
    # Allow letters, digits, hyphen, underscore, dot? (Gem uses ids, some may use underscore)
    # But spaces/percent/control definitely bad.
    return bool(re.match(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,120}[A-Za-z0-9])?$", s))


def _has_mojibake(name: str) -> bool:
    # Common UTF-8-as-latin1 mojibake markers.
    markers = ["Ã", "Â", "â€", "â€™", "â€œ", "â€\x9d", "â€¢", "â€“", "â€”", "ï»¿"]
    return any(m in name for m in markers)


def _printable_ascii_ratio(s: str) -> float:
    if not s:
        return 1.0
    ok = sum(1 for c in s if 32 <= ord(c) <= 126)
    return ok / len(s)


def _looks_random_token(s: str) -> bool:
    # Heuristic: long alnum string with no vowels/hyphens and mixed letters+digits, or hex-like.
    if len(s) < 10:
        return False
    if re.match(r"^[0-9a-f-]{20,}$", s.lower()):
        return True
    # no separators, long, has digits and letters, low vowel ratio
    if '-' in s or '_' in s:
        return False
    if not (any(c.isalpha() for c in s) and any(c.isdigit() for c in s)):
        return False
    vowels = sum(1 for c in s.lower() if c in 'aeiou')
    return len(s) >= 16 and vowels <= max(1, len(s) // 6)


def offline_flags(row: dict) -> List[Flag]:
    platform = (row.get("platform") or "").strip()
    slug = (row.get("slug") or "").strip()
    raw_slug = row.get("slug") or ""
    name = (row.get("company_name") or "").strip()
    domain = (row.get("domain") or "").strip()
    flags: List[Flag] = []

    def add(reason: str, confidence: str, evidence: str, kind: str = "offline"):
        flags.append(Flag(platform, slug, name, domain, reason, confidence, evidence, kind))

    # mojibake is data quality, not invalid board
    if name and _has_mojibake(name):
        add("mojibake_name", "low", f"company_name contains mojibake markers: {name[:80]!r}", kind="data_quality")

    # empty
    if not slug:
        add("empty_slug", "high", "slug is empty")
        return flags

    # whitespace / control chars / non-ascii
    if raw_slug != raw_slug.strip() or any(c.isspace() for c in slug):
        add("whitespace_in_slug", "high", f"slug contains whitespace: {raw_slug!r}")
    if '%' in slug:
        add("percent_encoded_slug", "high", f"slug contains percent-encoding: {slug!r}")
    if any(ord(c) < 32 or ord(c) == 127 for c in slug):
        add("control_chars_in_slug", "high", f"slug contains control chars: {slug!r}")
    if any(ord(c) > 127 for c in slug):
        add("non_ascii_slug", "high", f"slug contains non-ASCII chars: {slug!r}")

    # full URL where not allowed
    if slug.lower().startswith("http://") or slug.lower().startswith("https://"):
        if platform not in ("icims", "cornerstone"):
            add("unexpected_full_url", "high", f"full URL used as slug for platform that expects a token: {slug!r}")
        else:
            # validate URL host
            try:
                u = urlparse(slug)
                host = (u.hostname or "").lower()
                if platform == "icims" and not host.endswith(".icims.com"):
                    add("icims_url_wrong_host", "high", f"iCIMS URL host is not *.icims.com: {host!r}")
                if platform == "cornerstone" and not host.endswith(".csod.com"):
                    add("cornerstone_url_wrong_host", "high", f"Cornerstone URL host is not *.csod.com: {host!r}")
            except Exception as e:
                add("invalid_url_slug", "high", f"URL parse failed: {e}")
        return flags  # URL slugs: skip token rules

    # platform-specific structural checks
    if platform == "workday":
        parts = slug.split(".")
        if len(parts) < 3:
            add("workday_too_few_parts", "high", f"workday slug must be tenant.shard.site (>=3 dot parts): {slug!r}")
        else:
            tenant, shard = parts[0], parts[1]
            site_parts = parts[2:]
            if not re.match(r"^wd\d+$", shard.lower()):
                add("workday_bad_shard", "high", f"workday shard segment is not ^wd\\d+$: shard={shard!r} slug={slug!r}")
            if re.match(r"^wd\d+$", tenant.lower()):
                add("workday_wdn_tenant", "high", f"workday tenant segment looks like a shard (wdN): tenant={tenant!r} slug={slug!r}")
            # tenant and shard are DNS labels (used in hostname)
            for i, p in enumerate([tenant, shard]):
                if not p:
                    add("workday_empty_segment", "high", f"workday segment {i} is empty: {slug!r}")
                elif not re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$", p):
                    add("workday_bad_host_segment", "high", f"workday host segment {i} not a DNS label: {p!r} in {slug!r}")
            # site segments are used in the URL path (/wday/cxs/{tenant}/{site}/jobs) so underscores are allowed.
            for j, p in enumerate(site_parts):
                if not p:
                    add("workday_empty_segment", "high", f"workday site segment is empty: {slug!r}")
                elif not re.match(r"^[A-Za-z0-9]([A-Za-z0-9_-]*[A-Za-z0-9])?$", p):
                    # still flag spaces/control/percent/non-ascii/bad punct, but underscore is fine
                    if re.match(r"^[A-Za-z0-9_][A-Za-z0-9_-]*[A-Za-z0-9_]$", p):
                        # starts/ends with underscore - odd but not clearly invalid; low
                        add("workday_odd_site_segment", "low", f"workday site segment starts/ends with underscore: {p!r} in {slug!r}")
                    else:
                        add("workday_bad_site_segment", "high", f"workday site segment not a safe path token: {p!r} in {slug!r}")
            if tenant.lower() in RESERVED:
                add("reserved_word_slug", "medium", f"tenant is reserved word: {tenant!r}")
        return flags

    if platform == "dayforce":
        # tenant or tenant/board
        if slug.count("/") > 1:
            add("dayforce_too_many_slashes", "high", f"dayforce slug should be tenant or tenant/board: {slug!r}")
        parts = slug.split("/")
        for i, p in enumerate(parts):
            if not p:
                add("dayforce_empty_segment", "high", f"dayforce slug has empty segment: {slug!r}")
            elif not re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$", p):
                add("dayforce_bad_segment_chars", "high", f"dayforce segment {i} not a DNS/board label: {p!r} in {slug!r}")
        if parts and parts[0].lower() in RESERVED:
            add("reserved_word_slug", "medium", f"tenant is reserved word: {parts[0]!r}")
        return flags

    if platform == "icims":
        # should be a subdomain label used as careers-{slug}.icims.com
        if slug.startswith("-") or slug.endswith("-"):
            add("leading_or_trailing_hyphen", "high", f"iCIMS slug has leading/trailing hyphen: {slug!r}")
        if slug.lower().startswith("careers-"):
            add("icims_careers_prefix", "high", f"slug starts with 'careers-' but fetcher already prefixes careers- (would query careers-careers-...icims.com): {slug!r}")
        if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$", slug):
            add("icims_bad_slug_chars", "high", f"iCIMS slug not a valid subdomain label: {slug!r}")
        if slug.lower() in RESERVED:
            add("reserved_word_slug", "medium", f"slug is reserved word: {slug!r}")
        if slug.isdigit():
            add("pure_numeric_slug", "low", f"slug is purely numeric: {slug!r}")
        return flags

    if platform == "cornerstone":
        # either subdomain label or full URL (handled above)
        if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$", slug):
            add("cornerstone_bad_slug_chars", "high", f"Cornerstone slug not a valid subdomain label and not a URL: {slug!r}")
        if slug.lower() in RESERVED:
            add("reserved_word_slug", "medium", f"slug is reserved word: {slug!r}")
        return flags

    # Generic token platforms (path or subdomain)
    if platform in SUBDOMAIN_TOKEN_PLATFORMS:
        if not _is_valid_subdomain_label(slug):
            # give more specific reason
            if slug.startswith("-") or slug.endswith("-"):
                add("leading_or_trailing_hyphen", "high", f"subdomain slug has leading/trailing hyphen: {slug!r}")
            elif "." in slug:
                add("dot_in_subdomain_slug", "medium", f"subdomain slug contains dot: {slug!r}")
            elif "_" in slug:
                add("underscore_in_subdomain_slug", "medium", f"subdomain slug contains underscore (invalid for DNS subdomain): {slug!r}")
            else:
                add("invalid_subdomain_slug_chars", "high", f"slug is not a valid DNS subdomain label: {slug!r}")
    elif platform in PATH_TOKEN_PLATFORMS:
        if not _is_valid_path_token(slug):
            if slug.startswith("-") or slug.endswith("-"):
                add("leading_or_trailing_hyphen", "high", f"slug has leading/trailing hyphen: {slug!r}")
            else:
                add("invalid_path_slug_chars", "high", f"slug contains chars not safe for this platform token: {slug!r}")
        # path tokens that look like they have spaces were caught above; dots/underscores are sometimes ok
        if "." in slug and platform not in ("smartrecruiters",):  # dots unusual
            # ashby has some 'cyber.fund' style? flag low
            add("dot_in_slug", "low", f"slug contains dot (unusual for {platform}): {slug!r}")
    else:
        # unknown platform - basic sanity
        if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9._/-]*[A-Za-z0-9])?$", slug):
            add("invalid_slug_chars", "medium", f"slug has unusual chars: {slug!r}")

    # common quality checks
    if '--' in slug:
        add("double_hyphen_slug", "low", f"slug contains '--': {slug!r}")
    if slug.lower() in RESERVED:
        add("reserved_word_slug", "medium", f"slug is reserved/junk word: {slug!r}")
    if slug.isdigit():
        add("pure_numeric_slug", "low", f"slug is purely numeric: {slug!r}")
    if len(slug) <= 1:
        add("very_short_slug", "medium", f"slug is very short ({len(slug)} chars): {slug!r}")
    if len(slug) > 80:
        add("very_long_slug", "low", f"slug is very long ({len(slug)} chars)")
    if _looks_random_token(slug):
        add("random_looking_slug", "low", f"slug looks random/hash-like: {slug!r}")

    return flags


# -------------------- live probes --------------------

def _http_get(session: requests.Session, url: str, *, headers=None, allow_redirects=True, timeout=TIMEOUT):
    h = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if headers:
        h.update(headers)
    return session.get(url, headers=h, timeout=timeout, allow_redirects=allow_redirects)


def _http_post(session: requests.Session, url: str, *, json_body=None, headers=None, allow_redirects=True, timeout=TIMEOUT):
    h = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if headers:
        h.update(headers)
    return session.post(url, json=json_body, headers=h, timeout=timeout, allow_redirects=allow_redirects)


def _host_of(url: str) -> str:
    try:
        return urlparse(url).hostname or "unknown"
    except Exception:
        return "unknown"


def _probe_http(platform: str, slug: str, fn: Callable[[requests.Session, str], ProbeResult]) -> ProbeResult:
    # Concurrency is enforced inside _with_host_limit (host sem, then global sem) so we don't
    # hold a global slot while waiting on a busy host.
    try:
        with requests.Session() as s:
            return fn(s, slug)
    except requests.exceptions.Timeout as e:
        return ProbeResult(platform, slug, "dead", f"timeout: {e}")
    except requests.exceptions.SSLError as e:
        return ProbeResult(platform, slug, "dead", f"ssl_error: {e}")
    except requests.exceptions.ConnectionError as e:
        return ProbeResult(platform, slug, "dead", f"connection_error: {e}")
    except Exception as e:
        return ProbeResult(platform, slug, "dead", f"error: {type(e).__name__}: {e}")


def _with_host_limit(host: str, fn: Callable[[], ProbeResult]) -> ProbeResult:
    # Acquire per-host first, then global. This avoids starvation (global slots held while
    # waiting on a busy host). No deadlock: we never hold global while waiting for a host sem.
    host_sem = _host_sem(host)
    with host_sem:
        _sleep()
        with _global_sem:
            return fn()


def probe_greenhouse(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://boards-api.greenhouse.io/v1/boards/{quote(unquote(slug), safe='')}/jobs?content=false"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("greenhouse", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("greenhouse", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("greenhouse", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("greenhouse", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            if len(jobs) == 0:
                return ProbeResult("greenhouse", slug, "empty", f"200 with 0 jobs on {url}", 200)
            return ProbeResult("greenhouse", slug, "alive", f"200 with {len(jobs)} jobs on {url}", 200)
        return ProbeResult("greenhouse", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("boards-api.greenhouse.io", do)


def probe_lever(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://api.lever.co/v0/postings/{quote(unquote(slug), safe='')}/?mode=json"
    # note: real endpoint is /v0/postings/{slug}?mode=json (no trailing slash before ?)
    url = f"https://api.lever.co/v0/postings/{quote(unquote(slug), safe='')}?mode=json"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("lever", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("lever", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("lever", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("lever", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        if isinstance(data, list):
            if len(data) == 0:
                return ProbeResult("lever", slug, "empty", f"200 with 0 postings on {url}", 200)
            return ProbeResult("lever", slug, "alive", f"200 with {len(data)} postings on {url}", 200)
        return ProbeResult("lever", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("api.lever.co", do)


def probe_ashby(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{quote(unquote(slug), safe='')}"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("ashby", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("ashby", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("ashby", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("ashby", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            if len(jobs) == 0:
                return ProbeResult("ashby", slug, "empty", f"200 with 0 jobs on {url}", 200)
            return ProbeResult("ashby", slug, "alive", f"200 with {len(jobs)} jobs on {url}", 200)
        # some errors come as 200 with error payload?
        if isinstance(data, dict) and data.get("error"):
            return ProbeResult("ashby", slug, "dead", f"200 but API error on {url}: {str(data.get('error'))[:120]}", 200)
        return ProbeResult("ashby", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("api.ashbyhq.com", do)


def probe_smartrecruiters(session: requests.Session, slug: str) -> ProbeResult:
    """Distinguish a real board from a fake slug via the public careers page.

    The postings API returns `totalFound=0` for both an unknown company and a
    real company with no openings, so it cannot tell them apart. The public
    careers page can: a real board stays on `careers.smartrecruiters.com/<slug>`
    while an unknown slug redirects to the bare `jobs.smartrecruiters.com`
    homepage.
    """
    page_url = f"https://careers.smartrecruiters.com/{quote(unquote(slug), safe='')}"
    api_url = f"https://api.smartrecruiters.com/v1/companies/{quote(unquote(slug), safe='')}/postings?limit=1&offset=0"

    def do():
        r = _http_get(session, page_url, headers={"Accept": "text/html,*/*"}, allow_redirects=True)
        if r.status_code == 404:
            return ProbeResult("smartrecruiters", slug, "dead", f"HTTP 404 on {page_url}", 404)
        if r.status_code >= 500:
            return ProbeResult("smartrecruiters", slug, "dead", f"HTTP {r.status_code} on {page_url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("smartrecruiters", slug, "unverifiable", f"HTTP {r.status_code} on {page_url}", r.status_code)

        final = urlparse(r.url)
        # Compare host and the first path segment exactly: netloc may carry a
        # port ("careers.smartrecruiters.com:443") and a substring test would
        # accept unrelated paths.
        host_ok = (final.hostname or "").lower() == "careers.smartrecruiters.com"
        first_segment = (final.path or "").strip("/").split("/")[0]
        on_board = host_ok and first_segment.lower() == slug.lower()
        if not on_board:
            # Unknown slugs are redirected to the marketplace homepage.
            return ProbeResult(
                "smartrecruiters", slug, "dead",
                f"careers page redirected to {r.url!r} (no board for this slug)", 200,
            )

        # Board exists; use the API only to report open-vs-empty.
        try:
            ar = _http_get(session, api_url)
            data = ar.json() if ar.status_code == 200 else {}
        except Exception:
            data = {}
        total = data.get("totalFound")
        if isinstance(total, int) and total > 0:
            return ProbeResult("smartrecruiters", slug, "alive", f"board page exists with {total} postings", 200)
        return ProbeResult("smartrecruiters", slug, "empty", f"board page exists with no open postings", 200)

    return _with_host_limit("careers.smartrecruiters.com", do)


def probe_workable(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://apply.workable.com/api/v1/widget/accounts/{quote(unquote(slug), safe='')}"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("workable", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("workable", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("workable", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("workable", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        jobs = data.get("jobs")
        if isinstance(jobs, list):
            if len(jobs) == 0:
                return ProbeResult("workable", slug, "empty", f"200 with 0 jobs on {url}", 200)
            return ProbeResult("workable", slug, "alive", f"200 with {len(jobs)} jobs on {url}", 200)
        # sometimes error payload
        if isinstance(data, dict) and data.get("error"):
            return ProbeResult("workable", slug, "dead", f"200 but error payload on {url}: {str(data.get('error'))[:120]}", 200)
        return ProbeResult("workable", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("apply.workable.com", do)


def probe_breezy(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.breezy.hr/json"
    host = f"{slug.lower()}.breezy.hr"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("breezy", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("breezy", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("breezy", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("breezy", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        if isinstance(data, list):
            if len(data) == 0:
                return ProbeResult("breezy", slug, "empty", f"200 with 0 postings on {url}", 200)
            return ProbeResult("breezy", slug, "alive", f"200 with {len(data)} postings on {url}", 200)
        return ProbeResult("breezy", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_personio(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.jobs.personio.de/xml"
    host = f"{slug.lower()}.jobs.personio.de"
    def do():
        r = _http_get(session, url, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location", "")
            return ProbeResult("personio", slug, "dead", f"HTTP {r.status_code} redirect to {loc!r} on {url}", r.status_code)
        if r.status_code == 404:
            return ProbeResult("personio", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("personio", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("personio", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        # light parse: look for <position>
        text = r.text or ""
        if "<position" in text.lower():
            # count roughly
            count = text.lower().count("<position")
            # also catch empty feed with root but no positions
            # (heuristic)
            # better: if count == 0 => empty
            # but root tag may be <workzag-jobs> containing <position>
            positions = len(re.findall(r"<position[\s>]", text))
            if positions == 0:
                return ProbeResult("personio", slug, "empty", f"200 XML with 0 positions on {url}", 200)
            return ProbeResult("personio", slug, "alive", f"200 XML with ~{positions} positions on {url}", 200)
        if "<workzag-jobs" in text.lower() or "<?xml" in text.lower():
            return ProbeResult("personio", slug, "empty", f"200 XML but no <position> on {url}", 200)
        return ProbeResult("personio", slug, "unverifiable", f"200 but not recognizable Personio XML on {url}", 200)
    return _with_host_limit(host, do)


def probe_recruitee(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.recruitee.com/api/offers/"
    host = f"{slug.lower()}.recruitee.com"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("recruitee", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("recruitee", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("recruitee", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("recruitee", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        offers = data.get("offers")
        if isinstance(offers, list):
            if len(offers) == 0:
                return ProbeResult("recruitee", slug, "empty", f"200 with 0 offers on {url}", 200)
            return ProbeResult("recruitee", slug, "alive", f"200 with {len(offers)} offers on {url}", 200)
        return ProbeResult("recruitee", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_pinpoint(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.pinpointhq.com/postings.json"
    host = f"{slug.lower()}.pinpointhq.com"
    def do():
        r = _http_get(session, url, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location", "")
            return ProbeResult("pinpoint", slug, "dead", f"HTTP {r.status_code} redirect to {loc!r} on {url}", r.status_code)
        if r.status_code == 404:
            return ProbeResult("pinpoint", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("pinpoint", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("pinpoint", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("pinpoint", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # Pinpoint returns {"data":[...], "meta":...} or sometimes list
        items = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else None)
        if isinstance(items, list):
            if len(items) == 0:
                return ProbeResult("pinpoint", slug, "empty", f"200 with 0 postings on {url}", 200)
            return ProbeResult("pinpoint", slug, "alive", f"200 with {len(items)} postings on {url}", 200)
        return ProbeResult("pinpoint", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_bamboohr(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.bamboohr.com/careers/list"
    host = f"{slug.lower()}.bamboohr.com"
    def do():
        r = _http_get(session, url, allow_redirects=True)
        # BambooHR marks missing subdomains with 404 or redirect to main site (sometimes 302 to bamboohr.com)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location", "")
            return ProbeResult("bamboohr", slug, "dead", f"HTTP {r.status_code} redirect to {loc!r} on {url}", r.status_code)
        if r.status_code == 404:
            return ProbeResult("bamboohr", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("bamboohr", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("bamboohr", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        # If redirected to marketing site final URL, detect
        final_host = (urlparse(r.url).hostname or "").lower()
        if final_host.endswith("bamboohr.com") and final_host != host:
            return ProbeResult("bamboohr", slug, "dead", f"redirected to {r.url!r} (marketing/other host)", r.status_code)
        try:
            data = r.json()
        except Exception:
            # Some non-customer pages return HTML 200
            text = (r.text or "").lower()
            if "page not found" in text or "not found" in text and len(text) < 5000:
                return ProbeResult("bamboohr", slug, "dead", f"200 but looks like not-found HTML on {url}", 200)
            return ProbeResult("bamboohr", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # BambooHR returns {"meta":..., "result": [...]}
        result = data.get("result")
        if isinstance(result, list):
            if len(result) == 0:
                return ProbeResult("bamboohr", slug, "empty", f"200 with 0 jobs on {url}", 200)
            return ProbeResult("bamboohr", slug, "alive", f"200 with {len(result)} jobs on {url}", 200)
        # sometimes {"error":...}
        if isinstance(data, dict) and data.get("error"):
            return ProbeResult("bamboohr", slug, "dead", f"200 but API error on {url}: {str(data.get('error'))[:120]}", 200)
        return ProbeResult("bamboohr", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_teamtailor(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.teamtailor.com/jobs.rss"
    host = f"{slug.lower()}.teamtailor.com"
    def do():
        r = _http_get(session, url, headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
        if r.status_code == 404:
            return ProbeResult("teamtailor", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("teamtailor", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("teamtailor", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        text = r.text or ""
        # Check it's RSS/xml
        if "<rss" not in text.lower() and "<feed" not in text.lower() and "<?xml" not in text.lower():
            # could be a custom 404 page
            if "not found" in text.lower()[:2000]:
                return ProbeResult("teamtailor", slug, "dead", f"200 but not-found-like HTML on {url}", 200)
            return ProbeResult("teamtailor", slug, "unverifiable", f"200 but not RSS/XML on {url}", 200)
        items = len(re.findall(r"<item[\s>]", text))
        # Also detect "no jobs" empty channel
        if items == 0:
            # distinguish "real board with empty feed" vs "no such board"? 
            # Teamtailor tends to 404 for missing boards; empty feed means real board.
            return ProbeResult("teamtailor", slug, "empty", f"200 RSS with 0 items on {url}", 200)
        return ProbeResult("teamtailor", slug, "alive", f"200 RSS with {items} items on {url}", 200)
    return _with_host_limit(host, do)


def probe_softgarden(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://{slug}.career.softgarden.de/jobs.feed.json"
    host = f"{slug.lower()}.career.softgarden.de"
    def do():
        r = _http_get(session, url)
        if r.status_code in (400, 404):
            # Unknown softgarden subdomains answer the feed with HTTP 400
            # (a 208-byte body); real boards always return 200.
            return ProbeResult("softgarden", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code >= 500:
            return ProbeResult("softgarden", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("softgarden", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("softgarden", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # schema.org dataFeedElement
        items = data.get("dataFeedElement")
        if isinstance(items, list):
            if len(items) == 0:
                return ProbeResult("softgarden", slug, "empty", f"200 with 0 dataFeedElement items on {url}", 200)
            return ProbeResult("softgarden", slug, "alive", f"200 with {len(items)} items on {url}", 200)
        # sometimes the feed is just a list? be defensive
        if isinstance(data, list):
            if len(data) == 0:
                return ProbeResult("softgarden", slug, "empty", f"200 with empty list on {url}", 200)
            return ProbeResult("softgarden", slug, "alive", f"200 with {len(data)} list items on {url}", 200)
        return ProbeResult("softgarden", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_rippling(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{quote(unquote(slug), safe='')}/jobs"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("rippling", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("rippling", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            # Rippling may return 400 for bad slug
            if r.status_code == 400:
                return ProbeResult("rippling", slug, "dead", f"HTTP 400 on {url}", 400)
            return ProbeResult("rippling", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("rippling", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # error object
        if isinstance(data, dict) and (data.get("error_code") or data.get("error")):
            return ProbeResult("rippling", slug, "dead", f"200 but API error on {url}: {str(data.get('error_code') or data.get('error'))[:120]}", 200)
        items = None
        if isinstance(data, dict):
            items = data.get("items") or data.get("results")
            # sometimes it's directly the list under another key
            if items is None and isinstance(data.get("jobs"), list):
                items = data.get("jobs")
        elif isinstance(data, list):
            items = data
        if isinstance(items, list):
            if len(items) == 0:
                return ProbeResult("rippling", slug, "empty", f"200 with 0 items on {url}", 200)
            return ProbeResult("rippling", slug, "alive", f"200 with {len(items)} items on {url}", 200)
        # maybe the board exists but structure different
        return ProbeResult("rippling", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("api.rippling.com", do)


def probe_gem(session: requests.Session, slug: str) -> ProbeResult:
    """Use the public board page to decide existence, then the API for counts.

    An unknown boardId answers the GraphQL API with `jobPostings: []`, which is
    the same as a real board with no openings. The rendered page at
    `jobs.gem.com/<slug>` is the reliable existence signal: it 404s for an
    unknown board and 200s for a real one.
    """
    page_url = f"https://jobs.gem.com/{quote(unquote(slug), safe='')}"
    url = "https://jobs.gem.com/api/public/graphql/batch"
    # The public endpoint is a GraphQL **batch** API: it expects a list of
    # operations. Sending a bare object returns HTTP 400 for every board, which
    # made this probe unverifiable.
    payload = [
        {
            "operationName": "JobBoardList",
            "variables": {"boardId": slug},
            "query": (
                "query JobBoardList($boardId: String!) { "
                "oatsExternalJobPostings(boardId: $boardId) { "
                "jobPostings { id title } } }"
            ),
        }
    ]
    def do():
        page = _http_get(session, page_url, headers={"Accept": "text/html,*/*"}, allow_redirects=True)
        if page.status_code == 404:
            return ProbeResult("gem", slug, "dead", f"HTTP 404 on board page {page_url}", 404)
        if page.status_code >= 500:
            return ProbeResult("gem", slug, "dead", f"HTTP {page.status_code} on board page {page_url}", page.status_code)
        if page.status_code != 200:
            return ProbeResult("gem", slug, "unverifiable", f"HTTP {page.status_code} on board page {page_url}", page.status_code)

        r = _http_post(session, url, json_body=payload, headers={"Content-Type": "application/json"})
        if r.status_code >= 500:
            return ProbeResult("gem", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("gem", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("gem", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # GraphQL batch returns a list of operation results.
        obj = data[0] if isinstance(data, list) and data else data
        if isinstance(obj, dict) and obj.get("errors"):
            msg = json.dumps(obj.get("errors"))[:200]
            if "not found" in msg.lower() or "no job board" in msg.lower() or "invalid" in msg.lower():
                return ProbeResult("gem", slug, "dead", f"GraphQL error on {url}: {msg}", 200)
            return ProbeResult("gem", slug, "unverifiable", f"GraphQL errors on {url}: {msg}", 200)
        payload_data = (obj.get("data") or {}) if isinstance(obj, dict) else {}
        board = payload_data.get("oatsExternalJobPostings") or payload_data.get("jobBoard")
        if not isinstance(board, dict):
            # A missing board object means the boardId does not exist.
            return ProbeResult("gem", slug, "dead", f"no job board object on {url}", 200)
        postings = board.get("jobPostings")
        if isinstance(postings, list):
            if len(postings) == 0:
                # NOTE: an unknown boardId also answers with [], so this is not
                # proof the board is gone; it is reported as `empty`.
                return ProbeResult("gem", slug, "empty", f"200 with 0 jobPostings on {url}", 200)
            return ProbeResult("gem", slug, "alive", f"200 with {len(postings)} jobPostings on {url}", 200)
        return ProbeResult("gem", slug, "unverifiable", f"200 but unexpected GraphQL shape on {url}", 200)
    return _with_host_limit("jobs.gem.com", do)


def probe_workday(session: requests.Session, slug: str) -> ProbeResult:
    parts = slug.split(".")
    if len(parts) < 3:
        return ProbeResult("workday", slug, "dead", f"invalid workday slug (needs tenant.shard.site): {slug!r}")
    tenant, shard = parts[0], parts[1]
    site = ".".join(parts[2:])
    host = f"{tenant}.{shard}.myworkdayjobs.com"
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    def do():
        r = _http_post(session, url, json_body={"limit": 1, "offset": 0, "searchText": ""}, headers={"Content-Type": "application/json"})
        if r.status_code == 404:
            return ProbeResult("workday", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            # workday sometimes 500s for bad tenants
            return ProbeResult("workday", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code in (400, 422):
            return ProbeResult("workday", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("workday", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("workday", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        total = data.get("total")
        postings = data.get("jobPostings")
        if isinstance(total, int):
            if total == 0:
                return ProbeResult("workday", slug, "empty", f"200 with total=0 on {url}", 200)
            return ProbeResult("workday", slug, "alive", f"200 with total={total} on {url}", 200)
        if isinstance(postings, list):
            if len(postings) == 0:
                return ProbeResult("workday", slug, "empty", f"200 with 0 jobPostings on {url}", 200)
            return ProbeResult("workday", slug, "alive", f"200 with {len(postings)} jobPostings on {url}", 200)
        # error payload
        if isinstance(data, dict) and data.get("errorCode"):
            return ProbeResult("workday", slug, "dead", f"200 but errorCode on {url}: {str(data.get('errorCode'))[:120]}", 200)
        return ProbeResult("workday", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_dayforce(session: requests.Session, slug: str) -> ProbeResult:
    # slug is tenant or tenant/board
    parts = [p for p in slug.split("/") if p]
    if not parts:
        return ProbeResult("dayforce", slug, "dead", f"empty dayforce slug: {slug!r}")
    tenant = parts[0]
    board = parts[1] if len(parts) > 1 else "CANDIDATEPORTAL"
    host = "www.dayforcehcm.com"
    url = f"https://{host}/api/{quote(tenant, safe='')}/V1/JobFeeds?includeActivePostingOnly=true&internalJobBoardCode={quote(board, safe='')}"
    def do():
        r = _http_get(session, url)
        if r.status_code == 404:
            return ProbeResult("dayforce", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("dayforce", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code in (400, 401, 403):
            # some tenants return 400/403 for invalid
            return ProbeResult("dayforce", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("dayforce", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("dayforce", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        # feed is usually a list
        if isinstance(data, list):
            if len(data) == 0:
                return ProbeResult("dayforce", slug, "empty", f"200 with 0 postings on {url}", 200)
            return ProbeResult("dayforce", slug, "alive", f"200 with {len(data)} postings on {url}", 200)
        if isinstance(data, dict):
            # sometimes wrapped
            for k in ("items", "jobs", "postings"):
                v = data.get(k)
                if isinstance(v, list):
                    if len(v) == 0:
                        return ProbeResult("dayforce", slug, "empty", f"200 with 0 postings on {url}", 200)
                    return ProbeResult("dayforce", slug, "alive", f"200 with {len(v)} postings on {url}", 200)
            if data.get("error") or data.get("Message"):
                return ProbeResult("dayforce", slug, "dead", f"200 but error payload on {url}: {str(data.get('error') or data.get('Message'))[:120]}", 200)
        return ProbeResult("dayforce", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit(host, do)


def probe_join(session: requests.Session, slug: str) -> ProbeResult:
    # Join renders server-side; we fetch the company page and look for island-page-data containing the slug
    url = f"https://join.com/companies/{quote(unquote(slug), safe='')}"
    host = "join.com"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,application/xhtml+xml,*/*"})
        if r.status_code == 404:
            return ProbeResult("join", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("join", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("join", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        text = r.text or ""
        # Look for embedded page data
        if 'id="island-page-data"' not in text and "island-page-data" not in text:
            # could be a generic page / not found rendered as 200
            if "page not found" in text.lower() or "couldn't find" in text.lower():
                return ProbeResult("join", slug, "dead", f"200 but not-found content on {url}", 200)
            return ProbeResult("join", slug, "unverifiable", f"200 but no island-page-data on {url}", 200)
        # extract JSON
        m = re.search(r'<script[^>]*id="island-page-data"[^>]*>(.*?)</script>', text, re.S)
        if not m:
            return ProbeResult("join", slug, "unverifiable", f"200 but could not extract island-page-data JSON on {url}", 200)
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except Exception:
            return ProbeResult("join", slug, "unverifiable", f"200 but island-page-data not valid JSON on {url}", 200)
        page = data.get("pageData") or {}
        company = page.get("company") or {}
        domain = (company.get("domain") or "").strip()
        # Join may render some page even for unknown slugs; check domain match
        if domain and domain.lower() != slug.lower():
            return ProbeResult("join", slug, "dead", f"200 but embedded company.domain={domain!r} does not match slug {slug!r}", 200)
        jobs = page.get("jobs") or {}
        items = jobs.get("items") if isinstance(jobs, dict) else None
        if isinstance(items, list):
            if len(items) == 0:
                # real page but no jobs
                return ProbeResult("join", slug, "empty", f"200 with matching domain and 0 jobs on {url}", 200)
            return ProbeResult("join", slug, "alive", f"200 with matching domain and {len(items)} jobs on page 1 on {url}", 200)
        # domain matched but no jobs structure
        if domain.lower() == slug.lower():
            return ProbeResult("join", slug, "empty", f"200 with matching domain but no jobs.items on {url}", 200)
        return ProbeResult("join", slug, "unverifiable", f"200 but could not confirm company match on {url}", 200)
    return _with_host_limit(host, do)


def probe_recruiterbox(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://jsapi.recruiterbox.com/v1/openings?client_name={quote(unquote(slug), safe='')}&limit=1&offset=0"
    def do():
        r = _http_get(session, url)
        if r.status_code in (400, 404):
            return ProbeResult("recruiterbox", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code >= 500:
            return ProbeResult("recruiterbox", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("recruiterbox", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        try:
            data = r.json()
        except Exception:
            return ProbeResult("recruiterbox", slug, "unverifiable", f"non-JSON 200 on {url}", 200)
        meta = data.get("meta") or {}
        total = meta.get("total")
        objects = data.get("objects")
        if isinstance(total, int):
            if total == 0:
                return ProbeResult("recruiterbox", slug, "empty", f"200 with total=0 on {url}", 200)
            return ProbeResult("recruiterbox", slug, "alive", f"200 with total={total} on {url}", 200)
        if isinstance(objects, list):
            if len(objects) == 0:
                return ProbeResult("recruiterbox", slug, "empty", f"200 with 0 objects on {url}", 200)
            return ProbeResult("recruiterbox", slug, "alive", f"200 with {len(objects)} objects on {url}", 200)
        return ProbeResult("recruiterbox", slug, "unverifiable", f"200 but unexpected JSON shape on {url}", 200)
    return _with_host_limit("jsapi.recruiterbox.com", do)


def probe_jazzhr(session: requests.Session, slug: str) -> ProbeResult:
    # JazzHR may return 200 for unknown subdomains (task note) - probe must be marked weak based on control
    url = f"https://{slug}.applytojob.com/apply/jobs/"
    host = f"{slug.lower()}.applytojob.com"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"})
        if r.status_code == 404:
            return ProbeResult("jazzhr", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("jazzhr", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("jazzhr", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        # Unknown subdomains redirect off the tenant host to JazzHR marketing
        # (www.jazzhr.com/job-seekers); a real board stays on its own subdomain.
        final_host = (urlparse(r.url).hostname or "").lower()
        if final_host != host:
            return ProbeResult(
                "jazzhr", slug, "dead",
                f"redirected off-board to {r.url!r} (no JazzHR board for this slug)", 200,
            )
        text = r.text or ""
        low = text.lower()
        # Real JazzHR boards have job detail links like /apply/jobs/details/<id> and/or job_title_link/list-group items.
        job_links = re.findall(r'/apply/jobs/details/[a-z0-9]+', low)
        has_job_links = len(job_links) > 0
        has_jobs_table = ('id="resumator-job-listings"' in low or "resumator-job-listings" in low
                          or 'class="resumator-job-title"' in low or 'class="job_title_link"' in low
                          or 'id="jobs_table"' in low or 'class="list-group-item"' in low)
        no_jobs_msg = ("there are no openings" in low or "no current openings" in low
                       or "there are currently no openings" in low or "we're sorry" in low and "no openings" in low)
        not_found = ("page not found" in low or "doesn't exist" in low or "does not exist" in low
                     or "this page is no longer available" in low)
        if has_job_links:
            uniq = len(set(job_links))
            return ProbeResult("jazzhr", slug, "alive", f"200 with {uniq} job detail links on {url}", 200)
        if has_jobs_table:
            if no_jobs_msg:
                return ProbeResult("jazzhr", slug, "empty", f"200 with jobs container but no openings on {url}", 200)
            return ProbeResult("jazzhr", slug, "alive", f"200 with jobs container on {url}", 200)
        if no_jobs_msg:
            return ProbeResult("jazzhr", slug, "empty", f"200 with explicit no-openings message on {url}", 200)
        if not_found:
            return ProbeResult("jazzhr", slug, "dead", f"200 but not-found text on {url}", 200)
        # Ambiguous 200 (this is the weak case) - JazzHR may serve a generic page for unknown slugs.
        return ProbeResult("jazzhr", slug, "unverifiable", f"200 but no recognizable JazzHR jobs markers on {url} (ambiguous; JazzHR may 200 on unknown slugs)", 200)
    return _with_host_limit(host, do)


def probe_keka(session: requests.Session, slug: str) -> ProbeResult:
    """Keka answers 200 for any subdomain, so existence comes from the page body.

    An unknown tenant renders a page titled `Invalid Tenant`; a real board
    renders the careers shell that fetches `/ats/documents/…/careerportal/….html`.
    """
    url = f"https://{slug}.keka.com/careers"
    host = f"{slug.lower()}.keka.com"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"}, allow_redirects=True)
        if r.status_code == 404:
            return ProbeResult("keka", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("keka", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("keka", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        text = r.text or ""
        low = text.lower()
        if "invalid tenant" in low:
            return ProbeResult("keka", slug, "dead", f"200 but 'Invalid Tenant' page on {url}", 200)
        if "careerportal/" in low or "isdocareerspage" in low or "iscareerspage" in low:
            return ProbeResult("keka", slug, "alive", f"200 with Keka careers shell on {url}", 200)
        return ProbeResult("keka", slug, "unverifiable", f"200 but no recognizable Keka careers markers on {url}", 200)
    return _with_host_limit(host, do)


def probe_icims(session: requests.Session, slug: str) -> ProbeResult:
    # Mirror fetch_icims() host rules exactly, otherwise the probe hits a
    # non-existent host (e.g. careers-orkin-careers-rollins.icims.com) and
    # reports a live board as dead.
    if slug.lower().startswith("http://") or slug.lower().startswith("https://"):
        u = urlparse(slug)
        host = u.hostname or ""
        base = f"{u.scheme}://{host}"
        url = f"{base}/jobs/search?ss=1&in_iframe=1"
    elif slug.startswith(("careers-", "uscareers-")) or "-careers-" in slug:
        host = f"{slug}.icims.com"
        url = f"https://{host}/jobs/search?ss=1&in_iframe=1"
    else:
        host = f"careers-{slug}.icims.com"
        url = f"https://{host}/jobs/search?ss=1&in_iframe=1"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"}, allow_redirects=True)
        if r.status_code == 404:
            return ProbeResult("icims", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("icims", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("icims", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        final_host = (urlparse(r.url).hostname or "").lower()
        text = r.text or ""
        low = text.lower()
        # iCIMS boards usually have "icims" markers and job listings; missing board often redirects or shows generic page
        has_icims = "icims" in low
        has_job = "icims_job" in low or "job-list" in low or "/jobs/" in low and "search" in low
        no_jobs = "no jobs found" in low or "0 job" in low or "sorry, no" in low
        not_found = "page not found" in low or "this page cannot be found" in low
        # DNS-resolved but wrong host page
        if not_found:
            return ProbeResult("icims", slug, "dead", f"200 but not-found content on {url} (final={r.url})", 200)
        if has_job:
            # count rough
            n = len(re.findall(r'/jobs/\d+', text))
            return ProbeResult("icims", slug, "alive", f"200 with iCIMS job markers on {url} (~{n} job links)", 200)
        if has_icims and no_jobs:
            return ProbeResult("icims", slug, "empty", f"200 iCIMS page with no-jobs message on {url}", 200)
        if has_icims:
            # Could be empty board or landing page; treat as alive-but-maybe-empty (weak)
            return ProbeResult("icims", slug, "empty", f"200 iCIMS page but no obvious job links on {url} (may be empty board)", 200)
        return ProbeResult("icims", slug, "unverifiable", f"200 but no recognizable iCIMS markers on {url} (final={r.url})", 200)
    return _with_host_limit((urlparse(url).hostname or "icims.com").lower(), do)


def probe_cornerstone(session: requests.Session, slug: str) -> ProbeResult:
    # slug can be full URL with /careersite/<id>/ or a subdomain
    site_id = "1"
    if slug.lower().startswith("http://") or slug.lower().startswith("https://"):
        u = urlparse(slug)
        host = u.hostname or ""
        m = re.search(r"/careersite/([^/]+)", u.path)
        if m:
            site_id = m.group(1)
        base = f"{u.scheme}://{host}"
        tenant = host.split(".")[0] if host else slug
        url = f"{base}/ux/ats/careersite/{quote(site_id, safe='')}/home?c={quote(tenant, safe='')}"
    else:
        host = f"{slug}.csod.com"
        tenant = slug
        url = f"https://{host}/ux/ats/careersite/{quote(site_id, safe='')}/home?c={quote(tenant, safe='')}"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"}, allow_redirects=True)
        if r.status_code == 404:
            return ProbeResult("cornerstone", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("cornerstone", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("cornerstone", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        text = r.text or ""
        low = text.lower()
        # Cornerstone career site has "csod" / "cornerstone" / "careersite" markers
        has_csod = "csod" in low or "cornerstone" in low or "careersite" in low
        not_found = "page not found" in low or "not found" in low and "careersite" not in low
        if has_csod and not not_found:
            # can't easily tell if jobs exist without token+API call; mark alive (board exists)
            return ProbeResult("cornerstone", slug, "alive", f"200 with Cornerstone careersite markers on {url}", 200)
        if not_found:
            return ProbeResult("cornerstone", slug, "dead", f"200 but not-found content on {url}", 200)
        return ProbeResult("cornerstone", slug, "unverifiable", f"200 but no recognizable Cornerstone markers on {url}", 200)
    return _with_host_limit((urlparse(url).hostname or "csod.com").lower(), do)


def probe_jobvite(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://jobs.jobvite.com/{quote(unquote(slug), safe='')}/search"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"})
        if r.status_code == 404:
            return ProbeResult("jobvite", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("jobvite", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("jobvite", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        # Unknown slugs redirect to Jobvite support (…/job-seeker-support?invalid=1);
        # a real board stays on jobs.jobvite.com/<slug>/search.
        final = urlparse(r.url)
        if not (final.netloc or "").lower().startswith("jobs.jobvite.com") or slug.lower() not in (final.path or "").lower():
            return ProbeResult(
                "jobvite", slug, "dead",
                f"redirected off-board to {r.url!r} (no Jobvite board for this slug)", 200,
            )
        text = r.text or ""
        low = text.lower()
        if "jv-job-list" in low or "jobvite" in low and ("/job/" in low or "jv-" in low):
            # look for job links
            n = len(re.findall(r'/job/\w+', text))
            if n == 0 and ("no jobs" in low or "no openings" in low):
                return ProbeResult("jobvite", slug, "empty", f"200 Jobvite page with no jobs on {url}", 200)
            if n == 0:
                # could be empty or different structure
                return ProbeResult("jobvite", slug, "empty", f"200 Jobvite page but no /job/ links found on {url}", 200)
            return ProbeResult("jobvite", slug, "alive", f"200 with ~{n} job links on {url}", 200)
        if "page not found" in low or "does not exist" in low:
            return ProbeResult("jobvite", slug, "dead", f"200 but not-found content on {url}", 200)
        return ProbeResult("jobvite", slug, "unverifiable", f"200 but no recognizable Jobvite markers on {url}", 200)
    return _with_host_limit("jobs.jobvite.com", do)


def probe_herp(session: requests.Session, slug: str) -> ProbeResult:
    url = f"https://herp.careers/v1/{quote(unquote(slug), safe='')}"
    def do():
        r = _http_get(session, url, headers={"Accept": "text/html,*/*"})
        if r.status_code == 404:
            return ProbeResult("herp", slug, "dead", f"HTTP 404 on {url}", 404)
        if r.status_code >= 500:
            return ProbeResult("herp", slug, "dead", f"HTTP {r.status_code} on {url}", r.status_code)
        if r.status_code != 200:
            return ProbeResult("herp", slug, "unverifiable", f"HTTP {r.status_code} on {url}", r.status_code)
        text = r.text or ""
        low = text.lower()
        if "requisition-list" in low or "herp" in low and "career" in low:
            # count cards
            n = len(re.findall(r'requisition-list-card', low))
            if n == 0:
                return ProbeResult("herp", slug, "empty", f"200 HERP page but no requisition cards on {url}", 200)
            return ProbeResult("herp", slug, "alive", f"200 with ~{n} requisition cards on {url}", 200)
        if "page not found" in low or "404" in low[:1000]:
            return ProbeResult("herp", slug, "dead", f"200 but not-found content on {url}", 200)
        return ProbeResult("herp", slug, "unverifiable", f"200 but no recognizable HERP markers on {url}", 200)
    return _with_host_limit("herp.careers", do)


PROBES: Dict[str, Callable[[requests.Session, str], ProbeResult]] = {
    "greenhouse": probe_greenhouse,
    "lever": probe_lever,
    "ashby": probe_ashby,
    "smartrecruiters": probe_smartrecruiters,
    "workable": probe_workable,
    "breezy": probe_breezy,
    "personio": probe_personio,
    "recruitee": probe_recruitee,
    "pinpoint": probe_pinpoint,
    "bamboohr": probe_bamboohr,
    "teamtailor": probe_teamtailor,
    "softgarden": probe_softgarden,
    "rippling": probe_rippling,
    "gem": probe_gem,
    "workday": probe_workday,
    "dayforce": probe_dayforce,
    "join": probe_join,
    "recruiterbox": probe_recruiterbox,
    "jazzhr": probe_jazzhr,
    "keka": probe_keka,
    "icims": probe_icims,
    "cornerstone": probe_cornerstone,
    "jobvite": probe_jobvite,
    "herp": probe_herp,
}


def load_rows() -> List[dict]:
    with open(ALL_COMP, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def stratified_sample(rows: List[dict], per_platform: int, per_rule: int, rule_index: Dict[Tuple[str, str], List[str]]) -> List[dict]:
    """Return list of rows to probe. Includes stratified per-platform sample and per-rule samples."""
    rng = random.Random(SEED)
    by_platform: Dict[str, List[dict]] = defaultdict(list)
    for r in rows:
        by_platform[r["platform"]].append(r)

    selected_keys = set()  # (platform, slug)
    selected: List[dict] = []

    def add_row(r: dict):
        k = (r["platform"], r["slug"])
        if k in selected_keys:
            return
        selected_keys.add(k)
        selected.append(r)

    # per platform
    for platform, items in sorted(by_platform.items()):
        pool = list(items)
        rng.shuffle(pool)
        take = min(per_platform, len(pool))
        for r in pool[:take]:
            add_row(r)

    # per rule: sample from rows that triggered the rule
    # rule_index maps (platform, reason) -> [slug,...]
    by_key = {(r["platform"], r["slug"]): r for r in rows}
    for (platform, reason), slugs in sorted(rule_index.items()):
        uniq = list(dict.fromkeys(slugs))
        rng.shuffle(uniq)
        # prefer ones not already selected
        not_sel = [s for s in uniq if (platform, s) not in selected_keys]
        sel_first = not_sel + [s for s in uniq if (platform, s) in selected_keys]
        for s in sel_first[:per_rule]:
            r = by_key.get((platform, s))
            if r:
                add_row(r)

    # Always include control slugs (known-good examples) if present in rows
    for platform, ex in EXAMPLE_SLUGS.items():
        r = by_key.get((platform, ex))
        if r:
            add_row(r)

    return selected


def run_offline(rows: List[dict]) -> Tuple[List[Flag], Dict[Tuple[str, str], List[str]]]:
    flags: List[Flag] = []
    rule_index: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for r in rows:
        f = offline_flags(r)
        for flag in f:
            flags.append(flag)
            rule_index[(flag.platform, flag.reason)].append(flag.slug)
    return flags, rule_index


def run_probes(rows_to_probe: List[dict], max_workers: int = GLOBAL_CONCURRENCY) -> List[ProbeResult]:
    results: List[ProbeResult] = []
    total = 0
    tasks = {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for r in rows_to_probe:
            platform = r["platform"]
            slug = r["slug"]
            fn = PROBES.get(platform)
            if not fn:
                results.append(ProbeResult(platform, slug, "unverifiable", "no probe implemented"))
                continue
            fut = ex.submit(_probe_http, platform, slug, fn)
            tasks[fut] = (platform, slug)
            total += 1
        done = 0
        pending = set(tasks.keys())
        while pending:
            finished, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            if not finished:
                # no progress in 30s - record stuck tasks as unverifiable but keep waiting? 
                # better: mark remaining as unverifiable and break to avoid hanging forever.
                print(f"  [probes] stall: {len(pending)} tasks pending after 30s with no completion; marking unverifiable", file=sys.stderr, flush=True)
                for fut in pending:
                    platform, slug = tasks[fut]
                    results.append(ProbeResult(platform, slug, "unverifiable", "probe stalled (no completion within 30s window)"))
                    done += 1
                # cancel what we can
                for fut in pending:
                    fut.cancel()
                break
            for fut in finished:
                platform, slug = tasks[fut]
                try:
                    results.append(fut.result(timeout=0))
                except Exception as e:
                    results.append(ProbeResult(platform, slug, "unverifiable", f"probe exception/timeout: {type(e).__name__}: {e}"))
                done += 1
                if done % 100 == 0 or done == total:
                    c = Counter(p.status for p in results)
                    print(f"  [probes] {done}/{total} {dict(c)}", file=sys.stderr, flush=True)
    return results


def run_controls() -> Dict[str, dict]:
    """Run known-good and bogus control per platform. Returns per-platform control info."""
    controls = {}
    bogus = BOGUS_SLUG
    with ThreadPoolExecutor(max_workers=GLOBAL_CONCURRENCY) as ex:
        futs = {}
        for platform, probe in PROBES.items():
            good = EXAMPLE_SLUGS.get(platform)
            if good:
                futs[ex.submit(_probe_http, platform, good, probe)] = (platform, "good", good)
            futs[ex.submit(_probe_http, platform, bogus, probe)] = (platform, "bogus", bogus)
        for fut in as_completed(futs):
            platform, kind, slug = futs[fut]
            controls.setdefault(platform, {})
            try:
                res = fut.result()
            except Exception as e:
                res = ProbeResult(platform, slug, "unverifiable", f"exception: {e}")
            controls[platform][kind] = {"slug": slug, "status": res.status, "detail": res.detail, "http_status": res.http_status}

    # Determine probe reliability
    for platform, c in controls.items():
        good = c.get("good", {})
        bad = c.get("bogus", {})
        good_ok = good.get("status") in ("alive", "empty")  # alive is ideal; empty is at least "exists"
        good_alive = good.get("status") == "alive"
        bad_dead = bad.get("status") == "dead"
        bad_ambiguous = bad.get("status") in ("empty", "alive")
        if good_alive and bad_dead:
            reliability = "strong"
            note = "control good=alive, bogus=dead"
        elif good_ok and bad_dead:
            reliability = "medium"
            note = f"control good={good.get('status')} (exists), bogus=dead"
        elif good_ok and bad_ambiguous:
            reliability = "weak"
            note = f"control good={good.get('status')} but bogus={bad.get('status')} (cannot distinguish unknown from empty/alive)"
        elif not good_ok and bad_dead:
            reliability = "weak"
            note = f"control good={good.get('status')} but bogus=dead (good control failed)"
        else:
            reliability = "weak"
            note = f"control good={good.get('status')}, bogus={bad.get('status')}"
        c["reliability"] = reliability
        c["note"] = note
    return controls


def confidence_for_probe(probe: ProbeResult, controls: Dict[str, dict]) -> str:
    rel = (controls.get(probe.platform) or {}).get("reliability", "weak")
    if probe.status == "dead":
        if rel == "strong":
            return "high"
        if rel == "medium":
            return "medium"
        return "low"
    return "low"


def summarize(rows: List[dict], flags: List[Flag], probe_results: List[ProbeResult], controls: Dict[str, dict]) -> dict:
    by_platform_rows = defaultdict(list)
    for r in rows:
        by_platform_rows[r["platform"]].append(r)

    by_platform_flags = defaultdict(list)
    for f in flags:
        if f.kind == "data_quality":
            continue
        by_platform_flags[f.platform].append(f)

    by_platform_probes = defaultdict(list)
    for p in probe_results:
        by_platform_probes[p.platform].append(p)

    summary = {}
    for platform in sorted(by_platform_rows.keys()):
        total = len(by_platform_rows[platform])
        flagged_rows = len({(f.slug) for f in by_platform_flags.get(platform, [])})
        probes = by_platform_probes.get(platform, [])
        counts = Counter(p.status for p in probes)
        sample = len(probes)
        dead = counts.get("dead", 0)
        alive = counts.get("alive", 0)
        empty = counts.get("empty", 0)
        unverifiable = counts.get("unverifiable", 0)
        # dead rate estimate over probeable (exclude unverifiable)
        denom = dead + alive + empty
        dead_rate = (dead / denom) if denom else None
        # 95% Wilson interval
        if denom:
            z = 1.96
            phat = dead / denom
            center = (phat + z*z/(2*denom)) / (1 + z*z/denom)
            margin = z * math.sqrt((phat*(1-phat) + z*z/(4*denom)) / denom) / (1 + z*z/denom)
            lo, hi = max(0.0, center - margin), min(1.0, center + margin)
        else:
            lo = hi = None
        control = controls.get(platform, {})
        summary[platform] = {
            "total": total,
            "flagged_offline": flagged_rows,
            "sample": sample,
            "dead": dead,
            "empty": empty,
            "alive": alive,
            "unverifiable": unverifiable,
            "dead_rate": dead_rate,
            "dead_rate_lo": lo,
            "dead_rate_hi": hi,
            "reliability": control.get("reliability", "unknown"),
            "control_note": control.get("note", ""),
            "control_good": control.get("good"),
            "control_bogus": control.get("bogus"),
        }
    return summary


def write_possible_invalid(rows: List[dict], flags: List[Flag], probe_results: List[ProbeResult], controls: Dict[str, dict]) -> int:
    """Write data/possible_invalid.csv. Returns row count."""
    # combine offline flags + live dead probes
    out: Dict[Tuple[str, str, str, str, str], dict] = {}

    def key(r):
        return (r["platform"], r["slug"], r["reason"], r["confidence"], r["evidence"])

    for f in flags:
        # include data_quality? task says "possible_invalid.csv" - keep data-quality notes? The instruction says
        # "mojibake ... as a separate non-invalid data-quality note" and also says include all offline-flagged rows...
        # I'll include mojibake rows but reason makes it clear it's data quality; confidence low.
        rec = {
            "platform": f.platform,
            "slug": f.slug,
            "company_name": f.company_name,
            "domain": f.domain,
            "reason": f.reason,
            "confidence": f.confidence,
            "evidence": f.evidence,
        }
        out[key(rec)] = rec

    # add live-dead results (including ones not offline-flagged)
    # we need company_name/domain from original rows
    row_lookup = {(r["platform"], r["slug"]): r for r in rows}
    for p in probe_results:
        if p.status != "dead":
            continue
        src = row_lookup.get((p.platform, p.slug), {})
        conf = confidence_for_probe(p, controls)
        rec = {
            "platform": p.platform,
            "slug": p.slug,
            "company_name": (src.get("company_name") or "").strip(),
            "domain": (src.get("domain") or "").strip(),
            "reason": "live_probe_dead",
            "confidence": conf,
            "evidence": p.detail,
        }
        out[key(rec)] = rec

    # Also add unverifiable? No, not "possible invalid". But empty? no.
    rows_out = list(out.values())
    # sort deterministically
    rows_out.sort(key=lambda r: (r["platform"], r["confidence"] != "high", r["confidence"] != "medium", r["reason"], r["slug"]))

    fieldnames = ["platform", "slug", "company_name", "domain", "reason", "confidence", "evidence"]
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        for r in rows_out:
            w.writerow(r)
    return len(rows_out)


def _pct(x: Optional[float]) -> str:
    if x is None:
        return "n/a"
    return f"{x*100:.1f}%"


def _interval(lo: Optional[float], hi: Optional[float]) -> str:
    if lo is None or hi is None:
        return "n/a"
    return f"{lo*100:.1f}–{hi*100:.1f}%"


def write_report(rows: List[dict], flags: List[Flag], probe_results: List[ProbeResult], controls: Dict[str, dict], summary: dict, sampled_n: int) -> None:
    total_rows = len(rows)
    total_flagged = len({(f.platform, f.slug) for f in flags if f.kind != "data_quality"})
    total_data_quality = len({(f.platform, f.slug) for f in flags if f.kind == "data_quality"})
    by_reason = Counter(f.reason for f in flags)
    by_reason_plat = Counter((f.platform, f.reason) for f in flags)

    lines = []
    lines.append("# ATS board validation report")
    lines.append("")
    lines.append(f"Generated: {datetime.now(timezone.utc).isoformat()}")
    lines.append("")
    lines.append("## Scope")
    lines.append("")
    lines.append(f"- Source: `data/all_comp.csv` ({total_rows} rows, {len(summary)} platforms)")
    lines.append(f"- Offline structural screen: all rows (no network)")
    lines.append(f"- Live probes: stratified random sample ({sampled_n} boards total; target {SAMPLE_PER_PLATFORM}/platform + {SAMPLE_PER_RULE}/rule, plus 1 known-good control per platform). Concurrency <= {GLOBAL_CONCURRENCY} global, <= {PER_HOST_CONCURRENCY} per host, {TIMEOUT}s timeout, polite sleeps.")
    lines.append(f"- Offline-flagged rows (excluding data-quality notes): {total_flagged}")
    lines.append(f"- Data-quality note rows (mojibake name etc., not invalid boards): {total_data_quality}")
    lines.append("")
    lines.append("## Method")
    lines.append("")
    lines.append("- **Offline rules** (per platform): slug/token format, whitespace/control chars, percent-encoding, non-ASCII, leading/trailing hyphen, double hyphen, reserved/junk tokens, pure-numeric/very-short/random-looking tokens, Workday shard/segment structure (`tenant.wdN.site`), iCIMS `careers-` double-prefix and wrong-host full URLs, Cornerstone wrong-host full URLs, Dayforce segment structure, unexpected full URLs for token-only platforms. Mojibake in `company_name` flagged as a separate data-quality note (not an invalid board).")
    lines.append("- **Live probe**: one lightweight request per sampled board using the endpoint documented in `skills/<platform>_scraper.md` (never paginate, never fetch job details). Classification: `alive` (board exists and has >=1 posting / recognizable board), `empty` (board exists but 0 postings), `dead` (404/DNS/connection/SSL/explicit API error/redirect-to-marketing where documented), `unverifiable` (ambiguous 200, unexpected shape, or probe cannot distinguish).")
    lines.append("- **Controls (per platform)**: probed one known-good example slug from the skill doc and one bogus slug (`zzq-nonexistent-8f3k29`). A platform is `strong` only if good=alive and bogus=dead; otherwise downgraded (and dead-rate treated cautiously).")
    lines.append("- **Dead-rate estimate**: dead / (dead+empty+alive) from the sample, with Wilson 95% interval. `unverifiable` probes excluded from denominator. Small/weak samples mean wide intervals.")
    lines.append("")
    lines.append("## Per-platform summary")
    lines.append("")
    lines.append("| Platform | Total | Offline flagged | Sample | Alive | Empty | Dead | Unverifiable | Est. dead rate (95% CI) | Probe reliability |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for p, s in summary.items():
        dr = _pct(s["dead_rate"])
        ci = _interval(s["dead_rate_lo"], s["dead_rate_hi"])
        dr_cell = f"{dr} ({ci})" if s["dead_rate"] is not None else "n/a"
        lines.append(f"| {p} | {s['total']} | {s['flagged_offline']} | {s['sample']} | {s['alive']} | {s['empty']} | {s['dead']} | {s['unverifiable']} | {dr_cell} | {s['reliability']} |")
    lines.append("")

    lines.append("## Control results")
    lines.append("")
    lines.append("| Platform | Good slug | Good result | Bogus slug | Bogus result | Reliability | Note |")
    lines.append("|---|---|---|---|---|---|---|")
    for p, s in summary.items():
        g = s.get("control_good") or {}
        b = s.get("control_bogus") or {}
        lines.append(f"| {p} | `{g.get('slug','')}` | {g.get('status','')} ({(g.get('detail') or '')[:120]}) | `{b.get('slug','')}` | {b.get('status','')} ({(b.get('detail') or '')[:120]}) | {s['reliability']} | {s['control_note']} |")
    lines.append("")

    lines.append("## Offline rule hits (by reason)")
    lines.append("")
    lines.append("| Reason | Count | Confidence (rule) |")
    lines.append("|---|---:|---|")
    # show confidence from first occurrence
    reason_conf = {}
    for f in flags:
        reason_conf.setdefault(f.reason, f.confidence)
    for reason, count in by_reason.most_common():
        lines.append(f"| `{reason}` | {count} | {reason_conf.get(reason,'')} |")
    lines.append("")

    lines.append("## Top offline-flagged platforms")
    lines.append("")
    lines.append("| Platform | Offline flagged | Top reasons |")
    lines.append("|---|---:|---|")
    plat_flag_counts = Counter(f.platform for f in flags if f.kind != "data_quality")
    for platform, n in plat_flag_counts.most_common(15):
        reasons = Counter(f.reason for f in flags if f.platform == platform and f.kind != "data_quality").most_common(4)
        reason_str = ", ".join(f"{r}({c})" for r, c in reasons)
        lines.append(f"| {platform} | {n} | {reason_str} |")
    lines.append("")

    # Notable dead probe examples (up to 15)
    dead_probes = [p for p in probe_results if p.status == "dead"]
    lines.append("## Sampled live-dead examples (evidence)")
    lines.append("")
    lines.append(f"Total sampled dead: {len(dead_probes)}")
    lines.append("")
    for p in dead_probes[:25]:
        lines.append(f"- `{p.platform}` / `{p.slug}`: {p.detail}")
    if len(dead_probes) > 25:
        lines.append(f"- ... ({len(dead_probes)-25} more)")
    lines.append("")

    lines.append("## Caveats")
    lines.append("")
    lines.append("- This is a **candidate** list for manual audit, not a deletion list. No source files were modified.")
    lines.append("- Live probes are sampled; dead-rate is an estimate (Wilson 95% CI shown). Platforms with weak/ambiguous controls (notably where bogus slugs return 200) have low-confidence dead classification.")
    lines.append("- `empty` (0 postings) is **not** treated as invalid — many real boards are temporarily empty.")
    lines.append("- Some platforms block/rate-limit automated requests or serve bot challenges; such cases are marked `unverifiable` and not counted as dead.")
    lines.append("- iCIMS/CORNERSTONE full-URL slugs and Workday multi-part slugs have platform-specific rules; a malformed slug is flagged but the underlying company may still exist under a different slug.")
    lines.append("- SmartRecruiters: control showed totalFound=0 for bogus slugs (ambiguous). Dead/empty cannot be distinguished by the public postings endpoint alone; SmartRecruiters probe is weak for liveness unless totalFound>0.")
    lines.append("- JazzHR/Keka: known to return HTTP 200 for unknown/empty-looking cases in some configurations; controls determine reliability and probes may be marked unverifiable/weak.")
    lines.append("- Offline `pure_numeric_slug` / `random_looking_slug` / `double_hyphen_slug` are low-confidence heuristics (included but labeled low).")
    lines.append("- No captcha/anti-bot bypass; no logins; no job-detail fetches.")
    lines.append("")

    OUT_REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_args():
    ap = argparse.ArgumentParser(description="Validate ATS board slugs (offline + sampled live probes).")
    ap.add_argument("--sample-per-platform", type=int, default=SAMPLE_PER_PLATFORM)
    ap.add_argument("--sample-per-rule", type=int, default=SAMPLE_PER_RULE)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--max-workers", type=int, default=GLOBAL_CONCURRENCY)
    ap.add_argument("--skip-live", action="store_true", help="Offline only (no network probes).")
    ap.add_argument("--platform", action="append", default=[], help="Limit to platform(s).")
    ap.add_argument("--out-csv", default=str(OUT_CSV))
    ap.add_argument("--out-report", default=str(OUT_REPORT))
    return ap.parse_args()


def main():
    args = parse_args()
    global SEED, SAMPLE_PER_PLATFORM, SAMPLE_PER_RULE, OUT_CSV, OUT_REPORT
    SEED = args.seed
    SAMPLE_PER_PLATFORM = args.sample_per_platform
    SAMPLE_PER_RULE = args.sample_per_rule
    OUT_CSV = Path(args.out_csv)
    OUT_REPORT = Path(args.out_report)
    random.seed(SEED)

    rows = load_rows()
    if args.platform:
        want = set(args.platform)
        rows = [r for r in rows if r["platform"] in want]

    # Offline
    flags, rule_index = run_offline(rows)

    probe_results: List[ProbeResult] = []
    controls: Dict[str, dict] = {}
    sampled_n = 0

    if not args.skip_live:
        # controls first (small, helps interpret)
        print(f"[controls] probing known-good + bogus for {len(PROBES)} platforms...", file=sys.stderr)
        controls = run_controls()
        for p, c in sorted(controls.items()):
            g = c.get("good", {})
            b = c.get("bogus", {})
            print(f"  {p}: good={g.get('status')} bogus={b.get('status')} => {c.get('reliability')}", file=sys.stderr)

        # sample
        sample_rows = stratified_sample(rows, SAMPLE_PER_PLATFORM, SAMPLE_PER_RULE, rule_index)
        sampled_n = len(sample_rows)
        print(f"[sample] {sampled_n} rows selected for live probing", file=sys.stderr)

        # run probes
        probe_results = run_probes(sample_rows, max_workers=min(args.max_workers, GLOBAL_CONCURRENCY))
        # summarize probe statuses
        c = Counter(p.status for p in probe_results)
        print(f"[probes] done: {dict(c)}", file=sys.stderr)
    else:
        print("[live] skipped (--skip-live)", file=sys.stderr)

    # Write outputs
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    n = write_possible_invalid(rows, flags, probe_results, controls)
    summary = summarize(rows, flags, probe_results, controls)
    write_report(rows, flags, probe_results, controls, summary, sampled_n)

    # Console summary
    print(f"[output] wrote {OUT_CSV} ({n} rows)", file=sys.stderr)
    print(f"[output] wrote {OUT_REPORT}", file=sys.stderr)

    # print compact totals
    by_conf = Counter()
    # re-read what we wrote for confidence totals
    with open(OUT_CSV, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            by_conf[r["confidence"]] += 1
    print(json.dumps({
        "possible_invalid_rows": n,
        "by_confidence": dict(by_conf),
        "offline_flagged_rows": len({(f.platform, f.slug) for f in flags if f.kind != 'data_quality'}),
        "data_quality_rows": len({(f.platform, f.slug) for f in flags if f.kind == 'data_quality'}),
        "sampled": sampled_n,
    }, indent=2))


if __name__ == "__main__":
    main()
