#!/usr/bin/env python3
"""Live-verify every board in data/possible_invalid.csv and write data/invalid.csv.

Only boards that fail *the actual ATS endpoint* on two independent passes are
written to invalid.csv. Timeouts, 403/429, 5xx, bot challenges and ambiguous
200s are kept out (they land in verification_results.csv as `unverified`).

Resumable: every attempt is appended to data/invalid_verify.jsonl, so a killed
run can be restarted without re-probing completed boards.

Stdlib + requests only.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import socket
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests

PACK_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PACK_ROOT / "data"
SRC_CSV = DATA_DIR / "possible_invalid.csv"
CHECKPOINT = DATA_DIR / "invalid_verify.jsonl"
OUT_CSV = DATA_DIR / "invalid.csv"
ALL_RESULTS_CSV = DATA_DIR / "verification_results.csv"
OUT_REPORT = DATA_DIR / "invalid_report.md"

TIMEOUT = (6, 15)
DEFAULT_WORKERS = 10
UA_BROWSER = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UA_JSON = "ats-jobs-skill-pack-verifier/1.0 (+manual audit; contact=local)"

ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
ACCEPT_JSON = "application/json, text/plain, */*"
ACCEPT_XML = "application/xml, application/rss+xml, text/xml, */*"

_write_lock = threading.Lock()
_print_lock = threading.Lock()
_platform_lock = threading.Lock()
_platform_sems: dict[str, threading.Semaphore] = {}
PLATFORM_CONCURRENCY = {"recruitee": 2, "dayforce": 2, "keka": 2}


def _platform_semaphore(platform: str):
    n = PLATFORM_CONCURRENCY.get(platform)
    if not n:
        return None
    with _platform_lock:
        sem = _platform_sems.get(platform)
        if sem is None:
            sem = threading.Semaphore(n)
            _platform_sems[platform] = sem
        return sem


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _session(accept: str = ACCEPT_HTML, ua: str = UA_BROWSER) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": ua, "Accept": accept, "Accept-Language": "en-US,en;q=0.8"})
    return s


def _sleep() -> None:
    time.sleep(random.uniform(0.02, 0.10))


def _result(verdict: str, http=None, url: str = "", final_url: str = "", detail: str = "") -> dict:
    return {
        "verdict": verdict,
        "http": http,
        "url": url,
        "final_url": final_url,
        "detail": detail,
    }


def _json_items(data, key: str):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return None
    cur = data
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur if isinstance(cur, list) else None


def _probe_json_list(
    platform: str,
    slug: str,
    url: str,
    key: str | None,
    *,
    method: str = "GET",
    body=None,
    dead_codes=(404, 410),
    dead_extra_codes=(),
    extra: str = "",
) -> dict:
    s = _session(ACCEPT_JSON, UA_JSON)
    try:
        for attempt in range(3):
            _sleep()
            if method == "POST":
                r = s.post(url, json=body, timeout=TIMEOUT, allow_redirects=True)
            else:
                r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
            if r.status_code != 429:
                break
            ra = (r.headers.get("Retry-After") or "").strip()
            wait = float(ra) if re.match(r"^\d+(\.\d+)?$", ra) else 4.0 * (attempt + 1)
            time.sleep(min(wait, 20.0))
    finally:
        s.close()

    detail_prefix = f"{extra} " if extra else ""
    if r.status_code in dead_codes or r.status_code in dead_extra_codes:
        return _result("dead", r.status_code, url, r.url, f"{detail_prefix}HTTP {r.status_code} on {url}")
    if r.status_code >= 500 or r.status_code in (401, 403, 429):
        return _result("unverified", r.status_code, url, r.url, f"{detail_prefix}HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"{detail_prefix}HTTP {r.status_code} on {url}")

    try:
        data = r.json()
    except Exception:
        return _result("unverified", r.status_code, url, r.url, f"{detail_prefix}non-JSON 200 on {url}")

    if isinstance(data, dict) and (data.get("error") or data.get("errorCode") or data.get("message")):
        msg = str(data.get("error") or data.get("errorCode") or data.get("message"))[:200]
        low = msg.lower()
        if any(x in low for x in ("not found", "no such", "does not exist", "invalid board", "unknown board")):
            return _result("dead", r.status_code, url, r.url, f"{detail_prefix}API not-found: {msg}")
        return _result("unverified", r.status_code, url, r.url, f"{detail_prefix}API error payload: {msg}")

    items = _json_items(data, key) if key else (data if isinstance(data, list) else None)
    if items is None:
        return _result("unverified", r.status_code, url, r.url, f"{detail_prefix}200 but unexpected JSON shape on {url}")

    n = len(items)
    verdict = "alive" if n else "empty"
    return _result(verdict, r.status_code, url, r.url, f"{detail_prefix}200 with {n} item(s) on {url}")


# ----------------------------- platform probes -----------------------------

def probe_greenhouse(slug: str) -> dict:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=false"
    return _probe_json_list("greenhouse", slug, url, "jobs")


def probe_lever(slug: str) -> dict:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    return _probe_json_list("lever", slug, url, None)


def probe_ashby(slug: str) -> dict:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    return _probe_json_list("ashby", slug, url, "jobs")


def probe_workable(slug: str) -> dict:
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
    return _probe_json_list("workable", slug, url, "jobs")


def probe_breezy(slug: str) -> dict:
    url = f"https://{slug}.breezy.hr/json"
    return _probe_json_list("breezy", slug, url, None)


def probe_rippling(slug: str) -> dict:
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
    return _probe_json_list("rippling", slug, url, "items", dead_extra_codes=(400,))


def probe_recruitee(slug: str) -> dict:
    url = f"https://{slug}.recruitee.com/api/offers/"
    return _probe_json_list("recruitee", slug, url, "offers")


def probe_pinpoint(slug: str) -> dict:
    url = f"https://{slug}.pinpointhq.com/postings.json"
    return _probe_json_list("pinpoint", slug, url, "data")


def probe_bamboohr(slug: str) -> dict:
    url = f"https://{slug}.bamboohr.com/careers/list"
    res = _probe_json_list("bamboohr", slug, url, "result")
    if res["verdict"] == "unverified" and res.get("final_url"):
        host = (urlparse(res["final_url"]).hostname or "").lower()
        if host in ("www.bamboohr.com", "bamboohr.com"):
            return _result("dead", res.get("http"), url, res["final_url"], f"redirected to marketing site {res['final_url']!r}")
    if res["verdict"] == "unverified":
        # Some missing subdomains serve an HTML 200 instead of 404.
        try:
            s = _session(ACCEPT_JSON, UA_JSON)
            r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
            s.close()
            low = (r.text or "").lower()
            if r.status_code == 200 and ("page not found" in low or "could not be found" in low) and len(low) < 8000:
                return _result("dead", 200, url, r.url, f"200 but not-found HTML on {url}")
        except Exception:
            pass
    return res


def probe_softgarden(slug: str) -> dict:
    url = f"https://{slug}.career.softgarden.de/jobs.feed.json"
    return _probe_json_list("softgarden", slug, url, "dataFeedElement", dead_extra_codes=(400,))


def probe_recruiterbox(slug: str) -> dict:
    url = f"https://jsapi.recruiterbox.com/v1/openings?client_name={quote(slug, safe='')}&limit=1&offset=0"
    s = _session(ACCEPT_JSON, UA_JSON)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT)
    finally:
        s.close()
    if r.status_code in (400, 404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    try:
        data = r.json()
    except Exception:
        return _result("unverified", 200, url, r.url, f"non-JSON 200 on {url}")
    meta = data.get("meta") or {}
    total = meta.get("total")
    objects = data.get("objects")
    if isinstance(total, int):
        return _result("alive" if total else "empty", 200, url, r.url, f"200 with total={total} on {url}")
    if isinstance(objects, list):
        return _result("alive" if objects else "empty", 200, url, r.url, f"200 with {len(objects)} object(s) on {url}")
    return _result("unverified", 200, url, r.url, f"200 but unexpected JSON shape on {url}")


def probe_workday(slug: str) -> dict:
    parts = slug.split(".")
    if len(parts) < 3:
        return _result("dead", None, "", "", f"workday slug needs tenant.wdN.site: {slug!r}")
    tenant, shard = parts[0], parts[1]
    site = ".".join(parts[2:])
    host = f"{tenant}.{shard}.myworkdayjobs.com"
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    return _probe_json_list(
        "workday", slug, url, "jobPostings", method="POST",
        body={"limit": 1, "offset": 0, "searchText": ""},
        dead_extra_codes=(400, 422),
        extra="POST",
    )


def probe_personio(slug: str) -> dict:
    url = f"https://{slug}.jobs.personio.de/xml"
    s = _session(ACCEPT_XML, UA_JSON)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    low = (r.text or "").lower()
    if "<workzag-jobs" not in low and "<position" not in low:
        if "not found" in low[:4000] or "does not exist" in low[:4000]:
            return _result("dead", 200, url, r.url, f"200 but not-found HTML on {url}")
        return _result("unverified", 200, url, r.url, f"200 but not Personio XML on {url}")
    n = len(re.findall(r"<position[\s>]", low))
    return _result("alive" if n else "empty", 200, url, r.url, f"200 XML with {n} position(s) on {url}")


def probe_teamtailor(slug: str) -> dict:
    url = f"https://{slug}.teamtailor.com/jobs.rss"
    s = _session(ACCEPT_XML, UA_JSON)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    text = r.text or ""
    low = text.lower()
    if "<rss" not in low and "<feed" not in low and "<?xml" not in low:
        if "not found" in low[:2000]:
            return _result("dead", 200, url, r.url, f"200 but not-found HTML on {url}")
        return _result("unverified", 200, url, r.url, f"200 but not RSS/XML on {url}")
    n = len(re.findall(r"<item[\s>]", text))
    return _result("alive" if n else "empty", 200, url, r.url, f"200 RSS with {n} item(s) on {url}")


def probe_join(slug: str) -> dict:
    url = f"https://join.com/companies/{slug}"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    text = r.text or ""
    low = text.lower()

    def check_page(page: dict):
        company = page.get("company") or {}
        domain = (company.get("domain") or "").strip()
        if domain and domain.lower() != slug.lower():
            return _result("dead", 200, url, r.url, f"embedded company.domain={domain!r} does not match slug {slug!r}")
        jobs = page.get("jobs") or {}
        items = jobs.get("items") if isinstance(jobs, dict) else None
        if isinstance(items, list):
            return _result("alive" if items else "empty", 200, url, r.url, f"200 matching domain with {len(items)} job(s) on page 1")
        if domain.lower() == slug.lower():
            return _result("empty", 200, url, r.url, f"200 matching domain but no jobs.items on {url}")
        return _result("unverified", 200, url, r.url, f"200 but company match not confirmed on {url}")

    if 'id="island-page-data"' in low:
        m = re.search(r'<script[^>]*id="island-page-data"[^>]*>(.*?)</script>', text, re.S)
        if not m:
            return _result("unverified", 200, url, r.url, f"200 but island-page-data not extractable on {url}")
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            return _result("unverified", 200, url, r.url, f"200 but island-page-data invalid JSON on {url}")
        return check_page(data.get("pageData") or {})

    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            page = (data.get("props") or {}).get("pageProps", {}).get("pageData") or {}
        except Exception:
            return _result("unverified", 200, url, r.url, f"200 but __NEXT_DATA__ invalid JSON on {url}")
        if page:
            return check_page(page)

    if "page not found" in low or "couldn't find" in low or "could not be found" in low:
        return _result("dead", 200, url, r.url, f"200 but not-found content on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable JOIN page data on {url}")


def _probe_icims_host(host: str, label: str = "") -> dict:
    url = f"https://{host}/jobs/search?ss=1&in_iframe=1"
    label = label or host
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    text = r.text or ""
    low = text.lower()
    if "icims_jobcarditem" in low or "icims_job" in low:
        n = len(re.findall(r"/jobs/\d+", text))
        return _result("alive", 200, url, r.url, f"200 iCIMS job markers (~{n} job links) on {url}")
    if re.search(r"window\.top\.location\.href\s*=\s*['\"]https?", text, re.I):
        return _result("alive", 200, url, r.url, f"200 iCIMS board redirects to a real careers site on {url}")
    if any(x in low for x in ("no jobs found", "no results found", "sorry, no", "there are no")):
        return _result("empty", 200, url, r.url, f"200 iCIMS page with explicit no-jobs message on {url}")
    if "page not found" in low or "page cannot be found" in low or "we couldn't find" in low:
        return _result("dead", 200, url, r.url, f"200 but not-found content on {url} (final={r.url})")
    if "icims" in low:
        return _result("empty", 200, url, r.url, f"200 iCIMS page but no obvious job links on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable iCIMS markers on {url} (final={r.url})")


def probe_icims(slug: str) -> dict:
    if slug.lower().startswith(("http://", "https://")):
        host = (urlparse(slug).hostname or "").lower()
    elif slug.lower().startswith(("careers-", "uscareers-")):
        host = f"{slug}.icims.com"
    else:
        host = f"careers-{slug}.icims.com"
    return _probe_icims_host(host, slug)


def _probe_icims_altpath(host: str) -> dict:
    """Modern iCIMS tenants serve the board at /careers-home/jobs; legacy at /jobs/search."""
    url = f"https://{host}/careers-home/jobs"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    text = r.text or ""
    low = text.lower()
    if "gone:" in low[:2000] or "page not found" in low or "page cannot be found" in low:
        return _result("dead", 200, url, r.url, f"200 gone/not-found page on {url}")
    if "jibeapply" in low or "icims_job" in low or "/jobs/" in low:
        return _result("alive", 200, url, r.url, f"200 live iCIMS careers-home page on {url}")
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    title = (m.group(1).strip() if m else "")[:100]
    if title and ("career" in title.lower() or "job" in title.lower()):
        return _result("alive", 200, url, r.url, f"200 iCIMS careers-home title {title!r} on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no iCIMS careers-home markers on {url}")


def probe_herp(slug: str) -> dict:
    url = f"https://herp.careers/v1/{slug}"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    low = (r.text or "").lower()
    if "requisition-list" in low or ("herp" in low and "career" in low):
        n = low.count("requisition-list-card")
        return _result("alive" if n else "empty", 200, url, r.url, f"200 HERP page with ~{n} requisition card(s) on {url}")
    if "page not found" in low or "404" in low[:1000]:
        return _result("dead", 200, url, r.url, f"200 but not-found content on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable HERP markers on {url}")


def probe_smartrecruiters(slug: str) -> dict:
    # Public job page: unknown companies are redirected to the bare site root.
    page_url = f"https://jobs.smartrecruiters.com/{slug}"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(page_url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    final = urlparse(r.url)
    final_host = (final.hostname or "").lower()
    final_path = (final.path or "").strip("/")
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, page_url, r.url, f"HTTP {r.status_code} on {page_url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, page_url, r.url, f"HTTP {r.status_code} on {page_url} (final={r.url})")
    if final_host in ("jobs.smartrecruiters.com", "www.smartrecruiters.com") and final_path == "":
        return _result("dead", 200, page_url, r.url, f"redirected to SmartRecruiters home for unknown board (final={r.url})")
    if final_host == "careers.smartrecruiters.com" and final_path.lower() == slug.lower():
        low = (r.text or "").lower()
        if "no jobs" in low or "no open positions" in low:
            return _result("empty", 200, page_url, r.url, f"real board with no open postings (final={r.url})")
        return _result("alive", 200, page_url, r.url, f"real SmartRecruiters board page (final={r.url})")
    # Fall back to API: totalFound > 0 is proof of existence.
    api = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1&offset=0"
    s2 = _session(ACCEPT_JSON, UA_JSON)
    try:
        _sleep()
        r2 = s2.get(api, timeout=TIMEOUT)
    finally:
        s2.close()
    if r2.status_code == 200:
        try:
            total = r2.json().get("totalFound")
        except Exception:
            total = None
        if isinstance(total, int) and total > 0:
            return _result("alive", 200, api, r2.url, f"API totalFound={total} on {api}")
    return _result("unverified", 200, page_url, r.url, f"ambiguous SmartRecruiters page (final={r.url})")


def probe_jobvite(slug: str) -> dict:
    url = f"https://jobs.jobvite.com/{slug}/search"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    final = urlparse(r.url)
    final_host = (final.hostname or "").lower()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if "invalid=1" in (final.query or "") or final_host in ("www.jobvite.com", "jobvite.com") and final.path.startswith("/support"):
        return _result("dead", 200, url, r.url, f"unknown board redirected to Jobvite support (final={r.url})")
    low = (r.text or "").lower()
    if "jv-job-list" in low or "jobvite" in low and ("/job/" in low or "jv-" in low):
        n = len(re.findall(r"/job/\w+", r.text or ""))
        if n == 0 and ("no jobs" in low or "no openings" in low):
            return _result("empty", 200, url, r.url, f"200 Jobvite page with no jobs on {url}")
        return _result("alive" if n else "empty", 200, url, r.url, f"200 with ~{n} Jobvite job link(s) on {url}")
    if "page not found" in low or "does not exist" in low:
        return _result("dead", 200, url, r.url, f"200 but not-found content on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable Jobvite markers on {url}")


def probe_jazzhr(slug: str) -> dict:
    url = f"https://{slug}.applytojob.com/apply/jobs"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    final = urlparse(r.url)
    final_host = (final.hostname or "").lower()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if final_host in ("www.jazzhr.com", "jazzhr.com") and (final.path or "/") == "/":
        return _result("dead", 200, url, r.url, f"unknown board redirected to JazzHR marketing site (final={r.url})")
    low = (r.text or "").lower()
    job_links = set(re.findall(r"/apply/jobs/details/[a-z0-9]+", low))
    has_table = any(x in low for x in ("resumator-job-listings", "resumator-job-title", "job_title_link", "jobs_table", "list-group-item"))
    no_jobs = any(x in low for x in ("there are no openings", "no current openings", "there are currently no openings"))
    if job_links:
        return _result("alive", 200, url, r.url, f"200 with {len(job_links)} job detail link(s) on {url}")
    if has_table:
        return _result("empty" if no_jobs else "alive", 200, url, r.url, f"200 JazzHR jobs container on {url}")
    if no_jobs:
        return _result("empty", 200, url, r.url, f"200 explicit no-openings message on {url}")
    if "page not found" in low or "doesn't exist" in low or "does not exist" in low:
        return _result("dead", 200, url, r.url, f"200 but not-found text on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable JazzHR markers on {url}")


def probe_keka(slug: str) -> dict:
    host = slug.split(".")[0].lower()
    url = f"https://{host}.keka.com/careers/"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    final_low = (r.url or "").lower()
    low = (r.text or "").lower()
    if "tenantnotfound" in final_low or "tenant-not-found" in final_low:
        return _result("dead", 200, url, r.url, f"redirected to Keka tenant-not-found page (final={r.url})")
    if (
        any(x in low for x in ("embedjobs", "careerportalinfo", "keka-careers", "careers/api/"))
        or "window.iscareerspage = true" in low
        or "<title>careers at" in low
        or "/careerportal/" in low
    ):
        return _result("alive", 200, url, r.url, f"200 Keka careers page markers on {url}")
    if any(x in low for x in ("page not found", "something went wrong", "tenant not found")):
        return _result("dead", 200, url, r.url, f"200 but not-found/error text on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable Keka markers on {url}")


def probe_gem(slug: str) -> dict:
    url = f"https://jobs.gem.com/{slug}"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    low = (r.text or "").lower()
    if "page not found" in low or "job board not found" in low or "board not found" in low:
        return _result("dead", 200, url, r.url, f"200 but Gem board not-found page on {url}")
    if "gem" in low or "job" in low:
        return _result("alive", 200, url, r.url, f"200 Gem job board page on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable Gem markers on {url}")


def probe_dayforce(slug: str) -> dict:
    tenant = slug.split("/")[0]
    board = slug.split("/")[1] if "/" in slug else "CANDIDATEPORTAL"
    # The JSON feed distinguishes nothing for bogus tenants, but a real board
    # normally has postings. Use it only as a positive signal.
    api = (
        f"https://www.dayforcehcm.com/api/{quote(tenant, safe='')}/V1/JobFeeds"
        f"?includeActivePostingOnly=true&internalJobBoardCode={quote(board, safe='')}"
    )
    s = _session(ACCEPT_JSON, UA_JSON)
    try:
        _sleep()
        r = s.get(api, timeout=TIMEOUT)
    finally:
        s.close()
    if r.status_code == 200:
        try:
            data = r.json()
        except Exception:
            data = None
        items = data if isinstance(data, list) else None
        if items:
            return _result("alive", 200, api, r.url, f"Dayforce API returned {len(items)} posting(s) on {api}")
        # empty feed is ambiguous (bogus tenants also return []), fall through
    return _result("unverified", r.status_code, api, r.url, f"Dayforce cannot distinguish empty/unknown tenant (HTTP {r.status_code})")


def probe_cornerstone(slug: str) -> dict:
    if slug.lower().startswith(("http://", "https://")):
        u = urlparse(slug)
        host = u.hostname or ""
        m = re.search(r"/careersite/([^/]+)", u.path)
        site_id = m.group(1) if m else "1"
        tenant = host.split(".")[0] if host else slug
        base = f"{u.scheme}://{host}"
    else:
        host = f"{slug}.csod.com"
        tenant = slug
        site_id = "1"
        base = f"https://{host}"
    url = f"{base}/ux/ats/careersite/{quote(site_id, safe='')}/home?c={quote(tenant, safe='')}"
    s = _session(ACCEPT_HTML, UA_BROWSER)
    try:
        _sleep()
        r = s.get(url, timeout=TIMEOUT, allow_redirects=True)
    finally:
        s.close()
    if r.status_code in (404, 410):
        return _result("dead", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    if r.status_code != 200:
        return _result("unverified", r.status_code, url, r.url, f"HTTP {r.status_code} on {url}")
    low = (r.text or "").lower()
    if "csod" in low or "cornerstone" in low or "careersite" in low:
        return _result("alive", 200, url, r.url, f"200 Cornerstone careersite markers on {url}")
    if "page not found" in low:
        return _result("dead", 200, url, r.url, f"200 but not-found content on {url}")
    return _result("unverified", 200, url, r.url, f"200 but no recognizable Cornerstone markers on {url}")


PROBES = {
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


# ----------------------------- variants / wrapper -----------------------------

def _variants(platform: str, slug: str) -> list[str]:
    variants = [slug]
    if platform == "jobvite" and "/" in slug:
        tail = slug.rstrip("/").split("/")[-1]
        if tail and tail not in variants:
            variants.append(tail)
    if platform in ("ashby", "lever", "greenhouse", "workable", "rippling", "smartrecruiters", "jobvite", "gem", "herp", "join"):
        # API/path platforms: also try a fully percent-encoded interpretation
        q = quote(slug, safe="")
        if q != slug and q not in variants:
            variants.append(q)
    if platform == "icims":
        low = slug.lower()
        if low.startswith("careers-"):
            variants.append("uscareers-" + slug[8:])
        elif low.startswith("uscareers-"):
            variants.append("careers-" + slug[10:])
    if platform == "keka" and "." in slug:
        first = slug.split(".")[0]
        if first and first not in variants:
            variants.append(first)
    return variants


def _salvage_variants(platform: str, slug: str) -> list[str]:
    """Obvious typo fixes only: strip stray punctuation, collapse '--', tail after '/'.

    If the exact stored token is dead but a trivially repaired token is a real
    board, the row is a data-quality problem, not a nonexistent company, so it
    must not be called 100% invalid.
    """
    out: list[str] = []

    def add(x: str):
        x = (x or "").strip()
        if x and x != slug and x not in out:
            out.append(x)

    base = slug.strip().strip("-. ")
    add(base)
    add(re.sub(r"-{2,}", "-", base).strip("-. "))
    if platform in ("ashby", "lever", "greenhouse", "workable", "rippling", "smartrecruiters", "gem", "herp", "join"):
        add(re.sub(r"%20| ", "-", slug).strip("-. "))
        add(re.sub(r"%20| ", "", slug).strip("-. "))
    if platform == "workday":
        parts = slug.split(".")
        if len(parts) >= 3:
            site = ".".join(parts[2:]).strip("-")
            add(f"{parts[0]}.{parts[1]}.{site}")
            add(f"{parts[0].strip('-')}.{parts[1]}.{site}")
    if platform == "jobvite" and "/" in slug:
        add(slug.rstrip("/").split("/")[-1])
    if platform == "keka" and "." in slug:
        add(slug.split(".")[0])
    return out


def _icims_salvage_hosts(slug: str) -> list[str]:
    hosts: list[str] = []

    def add(host: str):
        host = (host or "").strip().strip("-. ").lower()
        if host and host not in hosts:
            hosts.append(host)

    if slug.lower().startswith(("http://", "https://")):
        add((urlparse(slug).hostname or "").strip())
        return hosts

    base = slug.strip().strip("-. ").lower()
    if not base:
        return hosts
    add(f"{base}.icims.com")  # host as stored (careers-X is the common form)
    if base.startswith("careers-"):
        tail = base[len("careers-"):]
        add(f"{tail}.icims.com")
        add(f"careers-{tail}.icims.com")
        add(f"uscareers-{tail}.icims.com")
    elif base.startswith("uscareers-"):
        tail = base[len("uscareers-"):]
        add(f"{tail}.icims.com")
        add(f"careers-{tail}.icims.com")
        add(f"uscareers-{tail}.icims.com")
    else:
        add(f"careers-{base}.icims.com")
        add(f"uscareers-{base}.icims.com")
    return hosts


def _dns_nxdomain(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443)
        return False
    except socket.gaierror as e:
        msg = str(e).lower()
        return any(x in msg for x in ("nodename nor servname", "name or service not known", "no address associated", "temporary failure in name resolution"))


def probe_board(platform: str, slug: str) -> dict:
    fn = PROBES.get(platform)
    if not fn:
        return _result("unverified", None, "", "", f"no probe implemented for {platform}")

    attempts = []
    sem = _platform_semaphore(platform)
    for variant in _variants(platform, slug):
        try:
            if sem is not None:
                with sem:
                    res = fn(variant)
            else:
                res = fn(variant)
        except requests.exceptions.SSLError as e:
            res = _result("unverified", None, "", "", f"ssl_error: {str(e)[:200]}")
        except requests.exceptions.ConnectionError as e:
            host = ""
            try:
                host = urlparse(getattr(e.request, "url", "") or "").hostname or ""
            except Exception:
                pass
            if host and _dns_nxdomain(host):
                res = _result("dead", None, "", "", f"DNS NXDOMAIN: {host}")
            else:
                res = _result("unverified", None, "", "", f"connection_error: {str(e)[:200]}")
        except requests.exceptions.Timeout as e:
            res = _result("unverified", None, "", "", f"timeout: {str(e)[:200]}")
        except Exception as e:
            res = _result("unverified", None, "", "", f"{type(e).__name__}: {str(e)[:200]}")

        res["variant"] = variant
        attempts.append(res)
        if res["verdict"] in ("alive", "empty"):
            if len(attempts) > 1:
                res["detail"] = f"{res['detail']} (variant {variant!r} after {len(attempts)-1} failed variant(s))"
            return res

    first = attempts[0]
    if len(attempts) == 1:
        return first
    detail = "; ".join(f"{a.get('variant')!r}: {a['detail']}" for a in attempts)
    merged = dict(first)
    if any(a["verdict"] == "unverified" for a in attempts):
        merged["verdict"] = "unverified"
    else:
        merged["verdict"] = "dead"
    merged["detail"] = detail
    return merged


# ----------------------------- data / checkpoint -----------------------------

def load_source() -> dict[str, dict]:
    boards: dict[str, dict] = {}
    with open(SRC_CSV, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            key = (r["platform"].strip(), r["slug"].strip())
            b = boards.setdefault(key, {
                "platform": key[0],
                "slug": key[1],
                "company_name": "",
                "domain": "",
                "reasons": [],
            })
            if not b["company_name"] and (r.get("company_name") or "").strip():
                b["company_name"] = r["company_name"].strip()
            if not b["domain"] and (r.get("domain") or "").strip():
                b["domain"] = r["domain"].strip()
            reason = (r.get("reason") or "").strip()
            if reason and reason not in b["reasons"]:
                b["reasons"].append(reason)
    return boards


def load_checkpoint() -> dict:
    rows = []
    if CHECKPOINT.exists():
        with open(CHECKPOINT, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return rows


def append_checkpoint(rec: dict) -> None:
    line = json.dumps(rec, ensure_ascii=False)
    with _write_lock:
        with open(CHECKPOINT, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()


def run_pass(boards: dict, keys: list, pass_no: int, workers: int) -> dict:
    results = {}
    total = len(keys)
    if not total:
        return results
    done = 0
    started = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(probe_board, boards[k]["platform"], boards[k]["slug"]): k for k in keys}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                res = fut.result()
            except Exception as e:
                res = _result("unverified", None, "", "", f"unhandled: {type(e).__name__}: {e}")
            rec = {
                "platform": key[0],
                "slug": key[1],
                "pass": pass_no,
                "verdict": res["verdict"],
                "http": res.get("http"),
                "url": res.get("url", ""),
                "final_url": res.get("final_url", ""),
                "detail": res.get("detail", ""),
                "variant": res.get("variant", ""),
                "ts": utc_now(),
            }
            append_checkpoint(rec)
            results[key] = rec
            done += 1
            if done % 100 == 0 or done == total:
                c = Counter(r["verdict"] for r in results.values())
                with _print_lock:
                    rate = done / max(time.time() - started, 0.001)
                    print(f"[pass {pass_no}] {done}/{total} {dict(c)} ({rate:.1f}/s)", file=sys.stderr, flush=True)
    return results


def run_salvage(boards: dict, keys: list, workers: int) -> dict:
    """Try trivially repaired spellings for boards that are dead twice on the exact slug."""
    results = {}
    total = len(keys)
    if not total:
        return results
    done = 0
    started = time.time()

    def do_one(key) -> dict:
        platform, slug = key
        attempts = []
        if platform == "icims":
            for host in _icims_salvage_hosts(slug):
                res = _probe_icims_host(host, slug)
                res["variant"] = host
                attempts.append(res)
                if res["verdict"] != "dead":
                    break
        else:
            for variant in _salvage_variants(platform, slug):
                try:
                    res = probe_board(platform, variant)
                except Exception as e:
                    res = _result("unverified", None, "", "", f"{type(e).__name__}: {e}")
                res["variant"] = variant
                attempts.append(res)
                if res["verdict"] != "dead":
                    break
        if not attempts:
            return _result("unverified", None, "", "", "no salvage variants")
        if any(a["verdict"] in ("alive", "empty") for a in attempts):
            return next(a for a in attempts if a["verdict"] in ("alive", "empty"))
        if any(a["verdict"] == "unverified" for a in attempts):
            merged = dict(attempts[0])
            merged["verdict"] = "unverified"
            merged["detail"] = "; ".join(f"{a.get('variant')!r}: {a['detail']}" for a in attempts)
            return merged
        merged = dict(attempts[0])
        merged["verdict"] = "dead"
        merged["detail"] = "; ".join(f"{a.get('variant')!r}: {a['detail']}" for a in attempts)
        return merged

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(do_one, k): k for k in keys}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                res = fut.result()
            except Exception as e:
                res = _result("unverified", None, "", "", f"unhandled salvage: {type(e).__name__}: {e}")
            rec = {
                "platform": key[0],
                "slug": key[1],
                "pass": 3,
                "verdict": res["verdict"],
                "http": res.get("http"),
                "url": res.get("url", ""),
                "final_url": res.get("final_url", ""),
                "detail": res.get("detail", ""),
                "variant": res.get("variant", ""),
                "ts": utc_now(),
            }
            append_checkpoint(rec)
            results[key] = rec
            done += 1
            if done % 50 == 0 or done == total:
                c = Counter(r["verdict"] for r in results.values())
                rate = done / max(time.time() - started, 0.001)
                with _print_lock:
                    print(f"[salvage] {done}/{total} {dict(c)} ({rate:.1f}/s)", file=sys.stderr, flush=True)
    return results


def run_altpaths(boards: dict, keys: list, workers: int) -> dict:
    """Last resort for iCIMS: some tenants only expose /careers-home/jobs."""
    keys = [k for k in keys if k[0] == "icims"]
    results = {}
    total = len(keys)
    if not total:
        return results
    done = 0
    started = time.time()

    def do_one(key) -> dict:
        attempts = []
        for host in _icims_salvage_hosts(key[1]):
            res = _probe_icims_altpath(host)
            res["variant"] = host
            attempts.append(res)
            if res["verdict"] in ("alive", "empty"):
                break
        if not attempts:
            return _result("unverified", None, "", "", "no alt-path hosts")
        if any(a["verdict"] in ("alive", "empty") for a in attempts):
            return next(a for a in attempts if a["verdict"] in ("alive", "empty"))
        if any(a["verdict"] == "unverified" for a in attempts):
            merged = dict(attempts[0])
            merged["verdict"] = "unverified"
            merged["detail"] = "; ".join(f"{a['variant']!r}: {a['detail']}" for a in attempts)
            return merged
        merged = dict(attempts[0])
        merged["verdict"] = "dead"
        merged["detail"] = "; ".join(f"{a['variant']!r}: {a['detail']}" for a in attempts)
        return merged

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(do_one, k): k for k in keys}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                res = fut.result()
            except Exception as e:
                res = _result("unverified", None, "", "", f"unhandled altpath: {type(e).__name__}: {e}")
            rec = {
                "platform": key[0],
                "slug": key[1],
                "pass": 4,
                "verdict": res["verdict"],
                "http": res.get("http"),
                "url": res.get("url", ""),
                "final_url": res.get("final_url", ""),
                "detail": res.get("detail", ""),
                "variant": res.get("variant", ""),
                "ts": utc_now(),
            }
            append_checkpoint(rec)
            results[key] = rec
            done += 1
            if done % 50 == 0 or done == total:
                c = Counter(r["verdict"] for r in results.values())
                rate = done / max(time.time() - started, 0.001)
                with _print_lock:
                    print(f"[altpath] {done}/{total} {dict(c)} ({rate:.1f}/s)", file=sys.stderr, flush=True)
    return results


def run_workday_repair(boards: dict, keys: list, pass1: dict, workers: int) -> dict:
    """Repair Workday slugs whose tenant/site fields were mangled during scraping."""
    keys = [k for k in keys if k[0] == "workday"]
    results = {}
    total = len(keys)
    if not total:
        return results

    generic_sites = {"en-", "en", "en-us", "careers", "career", "external", "corporate", "jobs", "job"}
    alive_by_site = defaultdict(list)
    for k, rec in pass1.items():
        if k[0] != "workday" or rec.get("verdict") not in ("alive", "empty"):
            continue
        parts = k[1].split(".")
        if len(parts) >= 3:
            site = ".".join(parts[2:])
            if len(site) >= 5 and site.lower() not in generic_sites:
                alive_by_site[site].append(k[1])

    done = 0
    started = time.time()

    def do_one(key) -> dict:
        slug = key[1]
        parts = slug.split(".")
        if len(parts) < 3:
            return _result("dead", None, "", "", f"workday slug needs tenant.wdN.site: {slug!r}")
        tenant, shard, site = parts[0], parts[1], ".".join(parts[2:])

        # A live board with the same distinctive site name means this row is a
        # corrupt duplicate of a real board, not a nonexistent company.
        for other in alive_by_site.get(site, []):
            if other != slug:
                res = _result("alive", 200, "", "", f"same Workday site {site!r} is live under {other!r}")
                res["variant"] = other
                return res

        cands = []

        def add(x):
            if x and x != slug and x not in cands:
                cands.append(x)

        if re.fullmatch(r"wd\d+", tenant):
            add(f"{site}.{tenant}.{site}")
            add(f"{site}.{shard}.{site}")
        add(f"{tenant}.{shard}.{tenant}")
        if site.endswith("-"):
            add(f"{tenant}.{shard}.{site.rstrip('-')}")
        if site.lower() == "en-":
            for alt in ("en", "en-US", "external", "External", "careers", "jobs"):
                add(f"{tenant}.{shard}.{alt}")
        if "/" in site:
            add(f"{tenant}.{shard}.{site.split('/')[0]}")

        attempts = []
        for cand in cands:
            try:
                res = probe_workday(cand)
            except Exception as e:
                res = _result("unverified", None, "", "", f"{type(e).__name__}: {e}")
            res["variant"] = cand
            attempts.append(res)
            if res["verdict"] in ("alive", "empty"):
                return res
        if any(a["verdict"] == "unverified" for a in attempts):
            merged = dict(attempts[0])
            merged["verdict"] = "unverified"
            merged["detail"] = "; ".join(f"{a['variant']!r}: {a['detail']}" for a in attempts)
            return merged
        merged = _result("dead", None, "", "", "no repaired Workday variant is live")
        merged["detail"] = "; ".join(f"{a['variant']!r}: {a['detail']}" for a in attempts)
        return merged

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(do_one, k): k for k in keys}
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                res = fut.result()
            except Exception as e:
                res = _result("unverified", None, "", "", f"unhandled workday repair: {type(e).__name__}: {e}")
            rec = {
                "platform": key[0],
                "slug": key[1],
                "pass": 5,
                "verdict": res["verdict"],
                "http": res.get("http"),
                "url": res.get("url", ""),
                "final_url": res.get("final_url", ""),
                "detail": res.get("detail", ""),
                "variant": res.get("variant", ""),
                "ts": utc_now(),
            }
            append_checkpoint(rec)
            results[key] = rec
            done += 1
            if done % 25 == 0 or done == total:
                c = Counter(r["verdict"] for r in results.values())
                rate = done / max(time.time() - started, 0.001)
                with _print_lock:
                    print(f"[workday] {done}/{total} {dict(c)} ({rate:.1f}/s)", file=sys.stderr, flush=True)
    return results


def finalize(boards: dict, pass1: dict, pass2: dict, pass3: dict, pass4: dict, pass5: dict) -> None:
    invalid = []
    all_rows = []
    for key, b in sorted(boards.items()):
        r1 = pass1.get(key)
        r2 = pass2.get(key)
        r3 = pass3.get(key)
        r4 = pass4.get(key)
        r5 = pass5.get(key)
        normalized_match = ""
        if r1 is None:
            final, status, detail = "unverified", None, "not probed"
        elif r1["verdict"] != "dead":
            final, status, detail = r1["verdict"], r1.get("http"), r1["detail"]
        elif r2 is None:
            final, status, detail = "unverified", r1.get("http"), f"dead once, no second confirmation; first: {r1['detail']}"
        elif r2["verdict"] != "dead":
            final = "valid_on_second_pass" if r2["verdict"] in ("alive", "empty") else "unverified"
            status, detail = r2.get("http"), f"first pass dead, second pass {r2['verdict']}: {r2['detail']}"
        elif r3 and r3["verdict"] in ("alive", "empty"):
            final, status, detail = "valid_after_normalization", r3.get("http"), f"exact slug dead twice; repaired variant {r3.get('variant')!r} is a real board: {r3['detail']}"
            normalized_match = r3.get("variant", "")
        elif r4 and r4["verdict"] in ("alive", "empty"):
            final, status, detail = "valid_after_normalization", r4.get("http"), f"legacy /jobs/search dead twice; alternate iCIMS careers-home board is live at {r4.get('variant')!r}: {r4['detail']}"
            normalized_match = r4.get("variant", "")
        elif r5 and r5["verdict"] in ("alive", "empty"):
            final, status, detail = "valid_after_normalization", r5.get("http"), f"stored Workday slug dead twice; repaired variant is a real board: {r5['detail']}"
            normalized_match = r5.get("variant", "")
        else:
            final, status, detail = "invalid", r2.get("http"), r2["detail"]
            if r3:
                detail = f"{detail}; salvage check: {r3['detail']}"
                status = r3.get("http") or status
            if r4:
                detail = f"{detail}; alt-path check: {r4['detail']}"
                status = r4.get("http") or status
            if r5:
                detail = f"{detail}; workday repair: {r5['detail']}"
                status = r5.get("http") or status

        row = {
            "platform": b["platform"],
            "slug": b["slug"],
            "company_name": b["company_name"],
            "domain": b["domain"],
            "verdict": final,
            "http_status": status or "",
            "probe_url": (r5 or r4 or r3 if final == "valid_after_normalization" else (r2 or r1 or {})).get("url", ""),
            "final_url": (r5 or r4 or r3 if final == "valid_after_normalization" else (r2 or r1 or {})).get("final_url", ""),
            "original_reasons": "; ".join(b["reasons"]),
            "evidence": detail,
            "normalized_match": normalized_match,
            "first_checked_utc": (r1 or {}).get("ts", ""),
            "last_checked_utc": (r5 or r4 or r3 or r2 or r1 or {}).get("ts", ""),
        }
        all_rows.append(row)
        if final == "invalid":
            invalid.append(row)

    # invalid.csv
    fields = [
        "platform", "slug", "company_name", "domain", "original_reasons",
        "http_status", "probe_url", "final_url", "evidence",
        "first_checked_utc", "last_checked_utc",
    ]
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in invalid:
            w.writerow({k: r.get(k, "") for k in fields})

    # full audit trail
    all_fields = ["platform", "slug", "company_name", "domain", "verdict", "http_status",
                  "probe_url", "final_url", "original_reasons", "normalized_match", "evidence",
                  "first_checked_utc", "last_checked_utc"]
    with open(ALL_RESULTS_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=all_fields, lineterminator="\n")
        w.writeheader()
        for r in all_rows:
            w.writerow({k: r.get(k, "") for k in all_fields})

    write_report(boards, all_rows, invalid, pass1, pass2)


def write_report(boards: dict, all_rows: list, invalid: list, pass1: dict, pass2: dict) -> None:
    total = len(boards)
    by_verdict = Counter(r["verdict"] for r in all_rows)
    by_platform = defaultdict(lambda: Counter())
    for r in all_rows:
        by_platform[r["platform"]][r["verdict"]] += 1
    normalized = [r for r in all_rows if r["verdict"] == "valid_after_normalization"]

    lines = []
    lines.append("# Invalid ATS board verification report")
    lines.append("")
    lines.append(f"Generated: {utc_now()}")
    lines.append("")
    lines.append("## Scope")
    lines.append("")
    lines.append(f"- Source: `data/possible_invalid.csv` ({sum(1 for _ in open(SRC_CSV, encoding='utf-8')) - 1} rows, {total} unique platform+slug boards)")
    lines.append("- Every unique board was probed live against the ATS endpoint documented in `skills/<platform>_scraper.md`.")
    lines.append("- `invalid.csv` contains only boards that definitively failed on **two independent passes** (fresh session each time).")
    lines.append("- `verification_results.csv` contains every board and its final verdict, including valid and unverified ones.")
    lines.append("")
    lines.append("## Result")
    lines.append("")
    lines.append(f"- **Invalid (100% endpoint absent): {len(invalid)}**")
    lines.append(f"- Valid (alive, empty, or real board under an obvious slug repair): {by_verdict.get('alive', 0) + by_verdict.get('empty', 0) + by_verdict.get('valid_on_second_pass', 0) + len(normalized)}")
    lines.append(f"- Unverified (timeout/403/429/5xx/ambiguous): {by_verdict.get('unverified', 0)}")
    lines.append("")
    lines.append("| Final verdict | Boards |")
    lines.append("|---|---:|")
    for v, n in sorted(by_verdict.items(), key=lambda x: -x[1]):
        lines.append(f"| {v} | {n} |")
    lines.append("")

    lines.append("## Per platform")
    lines.append("")
    lines.append("| Platform | Candidates | Invalid | Alive | Empty | Valid after fix | Unverified |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for p in sorted(by_platform):
        c = by_platform[p]
        lines.append(
            f"| {p} | {sum(c.values())} | {c.get('invalid', 0)} | {c.get('alive', 0)} | "
            f"{c.get('empty', 0)} | {c.get('valid_after_normalization', 0) + c.get('valid_on_second_pass', 0)} | "
            f"{c.get('unverified', 0)} |"
        )
    lines.append("")

    if normalized:
        lines.append("## Real boards found under an obvious slug repair")
        lines.append("")
        lines.append("These are excluded from `invalid.csv`: the stored slug is dead, but a trivially repaired spelling is a live board, so the row is a data-quality fix rather than a nonexistent company.")
        lines.append("")
        lines.append("| Platform | Stored slug | Repaired slug | Evidence |")
        lines.append("|---|---|---|---|")
        for r in normalized[:100]:
            lines.append(f"| {r['platform']} | `{r['slug']}` | `{r['normalized_match']}` | {r['evidence'][:160]} |")
        if len(normalized) > 100:
            lines.append(f"| ... | | | ({len(normalized)-100} more; see `verification_results.csv`) |")
        lines.append("")

    reasons = Counter()
    for r in invalid:
        for x in (r["original_reasons"] or "").split("; "):
            if x:
                reasons[x] += 1
    lines.append("## Invalid rows by original flag reason")
    lines.append("")
    lines.append("| Original reason | Invalid boards |")
    lines.append("|---|---:|")
    for reason, n in reasons.most_common():
        lines.append(f"| `{reason}` | {n} |")
    lines.append("")

    lines.append("## Method")
    lines.append("")
    lines.append("- Probes use the real endpoint per platform: JSON APIs (Greenhouse, Lever, Ashby, Workable, Breezy, Rippling, Recruitee, Pinpoint, BambooHR, Softgarden, Recruiterbox, Workday, SmartRecruiters), XML/RSS (Personio, Teamtailor), or the board HTML page where the platform has no clean public API (iCIMS, Join, JazzHR, Jobvite, Keka, Gem, Dayforce).")
    lines.append("- A board is `alive` if the endpoint returns a real board with postings, `empty` if the board exists but has 0 postings, `dead` only on HTTP 404/410/DNS NXDOMAIN or an explicit ATS not-found page/API error.")
    lines.append("- Timeouts, TLS errors, connection resets, 401/403/429/5xx and ambiguous 200 pages are `unverified` and never written to `invalid.csv`.")
    lines.append("- iCIMS host rules were corrected for this pass: a slug starting with `careers-`/`uscareers-` is the host label itself, so `careers-2cworkforcesolutions` is probed at `careers-2cworkforcesolutions.icims.com` (not double-prefixed).")
    lines.append("- Ashby/Lever path slugs are probed raw (a stored `%20` is a space), which is why many `invalid_path_slug_chars` / `percent_encoded_slug` flags turned out to be valid boards.")
    lines.append("- Each invalid board failed twice, in two separate passes, each with a fresh HTTP session. Before writing `invalid.csv`, obvious typo repairs are tried (stray leading/trailing hyphen/dot, `--`, iCIMS bare host, Workday trailing-hyphen site); a live repaired board excludes the row.")
    lines.append("- iCIMS re-check includes the bare host form (`academiccareers-udst.icims.com`) and the `careers-` form, because the source CSV contains several off-by-a-prefix slugs.")
    lines.append("- iCIMS boards that 404 on the legacy `/jobs/search` path are also checked on the modern `/careers-home/jobs` path, so tenants on either frontend are recognized.")
    lines.append("- Workday rows whose tenant/shard/site fields were mangled by the original scrape are repaired when the same distinctive Workday site is live under another tenant, or when a simple field swap resolves to a live board.")
    lines.append("")
    lines.append("## Caveats")
    lines.append("")
    lines.append("- `invalid.csv` is an endpoint verdict, not proof the company does not exist. A company may have moved to another ATS or renamed its slug.")
    lines.append("- Empty boards are treated as valid; a board can be temporarily empty.")
    lines.append("- Dayforce, Gem empty boards and SmartRecruiters zero-result queries are not used as negative proof; ambiguous cases stay unverified.")
    lines.append("- No logins, captchas or anti-bot bypasses were used.")
    lines.append("")
    OUT_REPORT.write_text("\n".join(lines), encoding="utf-8")


def parse_args():
    ap = argparse.ArgumentParser(description="Live-verify possible_invalid.csv; write invalid.csv with two-pass 100% invalid boards.")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--limit", type=int, default=0, help="Debug: only first N unique boards.")
    ap.add_argument("--platform", action="append", default=[], help="Limit to platform(s).")
    ap.add_argument("--pass1-only", action="store_true", help="Do not run the confirmation pass.")
    ap.add_argument("--no-salvage", action="store_true", help="Do not try obvious slug repairs before writing invalid.csv.")
    ap.add_argument("--reset", action="store_true", help="Delete the checkpoint before starting.")
    return ap.parse_args()


def main():
    args = parse_args()
    if args.reset and CHECKPOINT.exists():
        CHECKPOINT.unlink()

    boards = load_source()
    if args.platform:
        want = set(args.platform)
        boards = {k: v for k, v in boards.items() if k[0] in want}
    if args.limit:
        boards = dict(sorted(boards.items())[: args.limit])

    existing = load_checkpoint()
    pass1, pass2, pass3, pass4, pass5 = {}, {}, {}, {}, {}
    for rec in existing:
        key = (rec["platform"], rec["slug"])
        if key not in boards:
            continue
        if rec.get("pass") == 1:
            pass1[key] = rec
        elif rec.get("pass") == 2:
            pass2[key] = rec
        elif rec.get("pass") == 3:
            pass3[key] = rec
        elif rec.get("pass") == 4:
            pass4[key] = rec
        elif rec.get("pass") == 5:
            pass5[key] = rec

    todo1 = [k for k in boards if k not in pass1]
    print(f"[start] {len(boards)} unique boards; pass1 done={len(pass1)}, todo={len(todo1)}", file=sys.stderr)
    run_pass(boards, todo1, 1, args.workers)
    pass1 = {k: v for k, v in pass1.items()}
    if todo1:
        for rec in load_checkpoint():
            key = (rec["platform"], rec["slug"])
            if key in boards and rec.get("pass") == 1:
                pass1[key] = rec

    candidates = [k for k, r in pass1.items() if r.get("verdict") == "dead"]
    todo2 = [k for k in candidates if k not in pass2]
    if args.pass1_only:
        print(f"[pass1-only] {len(candidates)} dead candidates; skipping confirmation", file=sys.stderr)
        todo2 = []
    else:
        print(f"[confirm] {len(candidates)} dead candidates; second pass todo={len(todo2)}", file=sys.stderr)
        if todo2:
            time.sleep(2.0)
            run_pass(boards, todo2, 2, args.workers)
        for rec in load_checkpoint():
            key = (rec["platform"], rec["slug"])
            if key in boards and rec.get("pass") == 2:
                pass2[key] = rec

    candidates2 = [k for k in candidates if pass2.get(k, {}).get("verdict") == "dead"]
    todo3 = [k for k in candidates2 if k not in pass3]
    if args.pass1_only or args.no_salvage:
        print(f"[salvage] skipped ({len(candidates2)} two-pass-dead candidates)", file=sys.stderr)
        todo3 = []
    else:
        print(f"[salvage] {len(candidates2)} two-pass-dead candidates; salvage todo={len(todo3)}", file=sys.stderr)
        if todo3:
            run_salvage(boards, todo3, args.workers)
        for rec in load_checkpoint():
            key = (rec["platform"], rec["slug"])
            if key in boards and rec.get("pass") == 3:
                pass3[key] = rec

    candidates3 = [k for k in candidates2 if not (pass3.get(k, {}).get("verdict") in ("alive", "empty"))]
    icims_candidates = [k for k in candidates3 if k[0] == "icims"]
    todo4 = [k for k in icims_candidates if k not in pass4]
    if args.pass1_only or args.no_salvage:
        print(f"[altpath] skipped ({len(icims_candidates)} candidate(s))", file=sys.stderr)
        todo4 = []
    else:
        print(f"[altpath] {len(icims_candidates)} candidate(s); alt-path todo={len(todo4)}", file=sys.stderr)
        if todo4:
            run_altpaths(boards, todo4, args.workers)
        for rec in load_checkpoint():
            key = (rec["platform"], rec["slug"])
            if key in boards and rec.get("pass") == 4:
                pass4[key] = rec

    candidates4 = [k for k in candidates3 if not (pass4.get(k, {}).get("verdict") in ("alive", "empty"))]
    workday_candidates = [k for k in candidates4 if k[0] == "workday"]
    todo5 = [k for k in workday_candidates if k not in pass5]
    if args.pass1_only or args.no_salvage:
        print(f"[workday] skipped ({len(workday_candidates)} candidate(s))", file=sys.stderr)
        todo5 = []
    else:
        print(f"[workday] {len(workday_candidates)} candidate(s); repair todo={len(todo5)}", file=sys.stderr)
        if todo5:
            run_workday_repair(boards, todo5, pass1, args.workers)
        for rec in load_checkpoint():
            key = (rec["platform"], rec["slug"])
            if key in boards and rec.get("pass") == 5:
                pass5[key] = rec

    finalize(boards, pass1, pass2, pass3, pass4, pass5)
    counts = Counter()
    with open(OUT_CSV, newline="", encoding="utf-8") as f:
        for _ in csv.DictReader(f):
            counts["invalid"] += 1
    print(f"[done] wrote {OUT_CSV} ({counts['invalid']} invalid) and {ALL_RESULTS_CSV}", file=sys.stderr)
    print(json.dumps({"invalid": counts["invalid"], "boards": len(boards)}, indent=2))


if __name__ == "__main__":
    main()
