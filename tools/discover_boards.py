#!/usr/bin/env python3
"""Discover and live-verify new valid ATS boards from fresh 2024-2026 catalogs and indexes.

Every candidate is:
1. Deduplicated against existing ``ats/<platform>.csv`` (including iCIMS host dedupe).
2. Filtered with ``validate_boards.offline_flags`` (rejecting high/medium flags,
   random/hex tokens, pure numeric tokens, reserved/test words, and bad Workday shards).
3. Live-verified against the real ATS feed: by default only boards returning HTTP 200
   with ``open_jobs >= 1`` (``--min-jobs 1``) are accepted.

Usage:
    python3 tools/discover_boards.py --gather-only
    python3 tools/discover_boards.py --apply
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))
if str(PACK_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "tools"))
if str(PACK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "scripts"))

import enrich_boards  # noqa: E402
import validate_boards as vb  # noqa: E402
from source import signals  # noqa: E402

ATS_DIR = PACK_ROOT / "ats"
ATS_FIELDS = ["platform", "slug", "company_name", "domain"]

_SPAM_SLUG_RE = re.compile(
    r"(?:^(?:test|demo|sandbox|staging|dummy|sample|asdf|qwert|foobar|example)\d*$|"
    r"^(?:test|demo|sandbox)[.-]|[.-](?:test|demo|sandbox)$|"
    r"(?:workdaysandbox|integrationsandbox|atssandbox|dunder-mifflin))",
    re.I,
)

SUBDOMAIN_SOURCES: dict[str, tuple[str, str]] = {
    "bamboohr": ("bamboohr.com", ".bamboohr.com"),
    "breezy": ("breezy.hr", ".breezy.hr"),
    "recruitee": ("recruitee.com", ".recruitee.com"),
    "pinpoint": ("pinpointhq.com", ".pinpointhq.com"),
    "teamtailor": ("teamtailor.com", ".teamtailor.com"),
    "keka": ("keka.com", ".keka.com"),
    "jazzhr": ("applytojob.com", ".applytojob.com"),
    "softgarden": ("softgarden.io", ".softgarden.io"),
    "personio": ("personio.de", ".jobs.personio.de"),
}

_NON_COMPANY_SUBDOMAINS = {
    "www", "api", "app", "apps", "admin", "assets", "auth", "blog", "cdn",
    "careers", "career", "community", "console", "csdemo", "dev", "docs",
    "email", "files", "help", "images", "img", "internal", "jobs", "login",
    "mail", "marketing", "media", "mx", "ns1", "ns2", "portal", "prod",
    "sandbox", "shop", "smtp", "sso", "staging", "static", "status",
    "support", "test", "university", "webmail", "attendance", "portal2",
    "my", "go", "info", "get", "hello", "start", "join", "recruiting",
}

_WAYBACK_ROOT_QUERIES: list[tuple[str, str, str, str]] = [
    # (platform, url_pattern, server_filter_regex, mode)
    ("personio", "*.jobs.personio.de/*", r"^https?://[a-z0-9-]+\.jobs\.personio\.de/?$", "sub"),
    ("workable", "apply.workable.com/*", r"^https?://apply\.workable\.com/[A-Za-z0-9._-]+/?$", "path"),
    ("recruitee", "*.recruitee.com/*", r"^https?://[a-z0-9-]+\.recruitee\.com/?$", "sub"),
    ("teamtailor", "*.teamtailor.com/*", r"^https?://[a-z0-9-]+\.teamtailor\.com/?$", "sub"),
    ("breezy", "*.breezy.hr/*", r"^https?://[a-z0-9-]+\.breezy\.hr/?$", "sub"),
    ("ashby", "jobs.ashbyhq.com/*", r"^https?://jobs\.ashbyhq\.com/[A-Za-z0-9._-]+/?$", "path"),
    ("greenhouse", "job-boards.greenhouse.io/*", r"^https?://job-boards\.greenhouse\.io/[A-Za-z0-9._-]+/?$", "path"),
    ("lever", "jobs.lever.co/*", r"^https?://jobs\.lever\.co/[A-Za-z0-9._-]+/?$", "path"),
    ("smartrecruiters", "jobs.smartrecruiters.com/*", r"^https?://jobs\.smartrecruiters\.com/[A-Za-z0-9._-]+/?$", "path"),
    ("softgarden", "*.softgarden.io/*", r"^https?://[a-z0-9-]+\.softgarden\.io/?$", "sub"),
    ("pinpoint", "*.pinpointhq.com/*", r"^https?://[a-z0-9-]+\.pinpointhq\.com/?$", "sub"),
    ("rippling", "ats.rippling.com/*", r"^https?://ats\.rippling\.com/[A-Za-z0-9._-]+(?:/jobs)?/?$", "path"),
    ("keka", "*.keka.com/careers*", r"^https?://[a-z0-9-]+\.keka\.com/careers/?$", "sub"),
    ("gem", "jobs.gem.com/*", r"^https?://jobs\.gem\.com/[A-Za-z0-9._-]+/?$", "path"),
    ("bamboohr", "*.bamboohr.com/careers*", r"^https?://[a-z0-9-]+\.bamboohr\.com/careers/?$", "sub"),
    ("jazzhr", "*.applytojob.com/apply*", r"^https?://[a-z0-9-]+\.applytojob\.com/apply/?$", "sub"),
    ("jobvite", "jobs.jobvite.com/*", r"^https?://jobs\.jobvite\.com/[A-Za-z0-9._-]+/?$", "path"),
    ("join", "join.com/companies/*", r"^https?://join\.com/companies/[A-Za-z0-9._-]+/?$", "path2"),
]


def _icims_host(slug: str) -> str:
    if slug.startswith("http"):
        return (urlparse(slug).hostname or "").lower()
    if slug.startswith(("careers-", "uscareers-")) or "-careers-" in slug:
        return f"{slug}.icims.com".lower()
    return f"careers-{slug}.icims.com".lower()


def load_existing_catalog() -> tuple[dict[str, list[dict]], dict[str, set[str]], set[str]]:
    rows_by_plat: dict[str, list[dict]] = {}
    slugs_lower: dict[str, set[str]] = {}
    icims_hosts: set[str] = set()
    for p in sorted(ATS_DIR.glob("*.csv")):
        plat = p.stem
        with p.open(newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        rows_by_plat[plat] = rows
        slugs_lower[plat] = {(r.get("slug") or "").strip().lower() for r in rows}
        if plat == "icims":
            icims_hosts = {_icims_host((r.get("slug") or "").strip()) for r in rows}
    return rows_by_plat, slugs_lower, icims_hosts


def is_clean_candidate(
    plat: str,
    raw_slug: str,
    slugs_lower: dict[str, set[str]],
    icims_hosts: set[str],
) -> Optional[str]:
    if plat not in slugs_lower:
        return None
    slug = (raw_slug or "").strip()
    if not slug:
        return None
    if plat == "workday" and "|" in slug:
        slug = slug.replace("|", ".")
    if slug.lower() in slugs_lower[plat]:
        return None
    if plat in SUBDOMAIN_SOURCES and slug.lower() in _NON_COMPANY_SUBDOMAINS:
        return None
    if plat in ("ashby", "greenhouse", "lever", "workable", "smartrecruiters", "rippling", "gem", "jobvite", "join"):
        if slug.lower() in {"embed", "api", "v1", "v0", "jobs", "job", "careers", "assets", "static", "favicon.ico", "robots.txt", "sitemap.xml"}:
            return None
    if _SPAM_SLUG_RE.search(slug):
        return None
    if plat == "icims":
        host = _icims_host(slug)
        if not host.endswith(".icims.com") or host in icims_hosts:
            return None
    flags = vb.offline_flags({"platform": plat, "slug": slug, "company_name": "", "domain": ""})
    for fl in flags:
        if fl.confidence in ("high", "medium") or fl.reason in (
            "random_looking_slug",
            "pure_numeric_slug",
            "leading_or_trailing_hyphen",
            "very_short_slug",
            "icims_careers_prefix",
            "mojibake_name",
        ):
            return None
    return slug


def gather_candidates(
    platforms: Optional[set[str]] = None,
    include_passive_dns: bool = True,
    include_wayback: bool = True,
    include_commoncrawl: bool = True,
    include_github_dumps: bool = False,
) -> tuple[dict[str, list[str]], dict[tuple[str, str], str]]:
    """Return (candidates_by_platform, name_hints[(plat, lower_slug)] -> company_name)."""
    _, slugs_lower, icims_hosts = load_existing_catalog()
    cands: dict[str, dict[str, str]] = defaultdict(dict)
    name_hints: dict[tuple[str, str], str] = {}
    seen_icims = set(icims_hosts)
    s = requests.Session()
    s.headers.update({"User-Agent": "ats-jobs-discovery/1.0"})

    def add(plat: str, raw_slug: str, hint_name: str = "") -> None:
        if platforms and plat not in platforms:
            return
        clean = is_clean_candidate(plat, raw_slug, slugs_lower, seen_icims)
        if not clean:
            return
        key = clean.lower()
        if key not in cands[plat]:
            cands[plat][key] = clean
            if plat == "icims":
                seen_icims.add(_icims_host(clean))
        if hint_name and not vb._has_mojibake(hint_name):
            name_hints.setdefault((plat, key), hint_name.strip())

    # 1. HuggingFace storesignalhq/ats-job-boards (pre-verified active boards w/ company names)
    try:
        r = s.get("https://huggingface.co/datasets/storesignalhq/ats-job-boards/resolve/main/boards.csv", timeout=35)
        if r.status_code == 200:
            for row in csv.DictReader(r.text.splitlines()):
                plat = (row.get("ats") or "").strip().lower()
                slug = (row.get("slug") or "").strip()
                cname = (row.get("company_name") or "").strip()
                add(plat, slug, cname)
    except Exception as exc:
        print(f"[warn] storesignalhq: {exc}", file=sys.stderr)

    # 2. Join.com sitemap
    if not platforms or "join" in platforms:
        try:
            rj = s.get("https://join.com/companies/sitemap.xml", timeout=25)
            if rj.status_code == 200:
                for u in re.findall(r"<loc>(https://join\.com/companies/[^<]+)</loc>", rj.text):
                    add("join", u.rsplit("/", 1)[-1])
        except Exception as exc:
            print(f"[warn] join sitemap: {exc}", file=sys.stderr)

    # 3. Wayback 2024+ root-URL CDX
    if include_wayback:
        for plat, pat, rx, mode in _WAYBACK_ROOT_QUERIES:
            if platforms and plat not in platforms:
                continue
            time.sleep(0.5)
            try:
                r = s.get(
                    "https://web.archive.org/cdx/search/cdx",
                    params={
                        "url": pat,
                        "from": "20240101",
                        "output": "json",
                        "limit": "10000",
                        "fl": "original",
                        "collapse": "urlkey",
                        "filter": f"original:{rx}",
                    },
                    timeout=45,
                )
                if r.status_code != 200:
                    continue
                for row in r.json()[1:]:
                    u = row[0]
                    if mode == "path":
                        m = re.match(r"https?://[^/]+/([A-Za-z0-9._-]+)", u)
                        if m:
                            add(plat, m.group(1))
                    elif mode == "path2":
                        m = re.match(r"https?://[^/]+/[^/]+/([A-Za-z0-9._-]+)", u)
                        if m:
                            add(plat, m.group(1))
                    else:
                        m = re.match(r"https?://([a-z0-9-]+)\.", u, re.I)
                        if m:
                            add(plat, m.group(1).lower())
            except Exception as exc:
                print(f"[warn] wayback {plat}: {exc}", file=sys.stderr)

    # 4. Common Crawl CC-MAIN-2026-39 for high-growth path platforms
    if include_commoncrawl:
        for plat, pat, max_pages in [
            ("gem", "jobs.gem.com/*", 8),
            ("ashby", "jobs.ashbyhq.com/*", 8),
            ("workable", "apply.workable.com/*", 6),
            ("smartrecruiters", "jobs.smartrecruiters.com/*", 4),
        ]:
            if platforms and plat not in platforms:
                continue
            for pg in range(max_pages):
                time.sleep(0.7)
                try:
                    r = s.get(
                        "https://index.commoncrawl.org/CC-MAIN-2026-39-index",
                        params={"url": pat, "output": "json", "page": pg, "fl": "url"},
                        timeout=25,
                    )
                    if r.status_code != 200:
                        break
                    lines = r.text.splitlines()
                    if not lines:
                        break
                    for ln in lines:
                        m = re.search(r'"url":\s*"([^"]+)"', ln)
                        if not m:
                            continue
                        pm = re.match(r"https?://[^/]+/([A-Za-z0-9._-]+)", m.group(1))
                        if pm:
                            add(plat, pm.group(1))
                except Exception:
                    break

    # 5. Passive subdomain discovery (subdomain.center, hackertarget, certspotter)
    if include_passive_dns:
        for plat, (query_dom, suffix) in SUBDOMAIN_SOURCES.items():
            if platforms and plat not in platforms:
                continue
            hosts: set[str] = set()
            for url, mode in [
                (f"https://api.subdomain.center/?domain={query_dom}", "json_list"),
                (f"https://api.hackertarget.com/hostsearch/?q={query_dom}", "csv_lines"),
                (
                    f"https://api.certspotter.com/v1/issuances?domain={query_dom}&include_subdomains=true&expand=dns_names",
                    "certspotter",
                ),
            ]:
                try:
                    rx = s.get(url, timeout=20)
                    if rx.status_code != 200:
                        continue
                    if mode == "json_list" and rx.text.strip().startswith("["):
                        for h in rx.json():
                            hosts.add(str(h).lower().strip("."))
                    elif mode == "csv_lines":
                        for ln in rx.text.splitlines():
                            h = ln.split(",", 1)[0].strip().lower()
                            if h:
                                hosts.add(h)
                    elif mode == "certspotter" and rx.text.strip().startswith("["):
                        for item in rx.json():
                            for h in item.get("dns_names") or []:
                                hosts.add(str(h).lower().strip("."))
                except Exception:
                    pass
            for h in hosts:
                if h.endswith(suffix):
                    sub = h[: -len(suffix)]
                    if sub and "." not in sub and "*" not in sub:
                        add(plat, sub)

    # 6. Optional legacy GitHub dumps
    if include_github_dumps:
        for fname, plat in [
            ("workable_companies.json", "workable"),
            ("workday_companies.json", "workday"),
            ("join_company_ids.json", "join"),
        ]:
            if platforms and plat not in platforms:
                continue
            try:
                r = s.get(
                    f"https://raw.githubusercontent.com/Riley-Dorrington/job-board-aggregator/main/data/{fname}",
                    timeout=25,
                )
                if r.status_code == 200:
                    for item in r.json():
                        add(plat, str(item))
            except Exception:
                pass

    return {p: sorted(vals.values(), key=str.lower) for p, vals in cands.items() if vals}, name_hints


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_OG_TITLE_RE_A = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', re.I
)
_OG_TITLE_RE_B = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']', re.I
)


def _best_effort_company_meta(
    plat: str, slug: str, cname: str, domain: str, hint_name: str = ""
) -> tuple[str, str]:
    clean_cname = cname.strip() if cname else ""
    if clean_cname and vb._has_mojibake(clean_cname):
        clean_cname = ""
    if (not clean_cname or clean_cname.lower() == slug.lower()) and hint_name:
        clean_cname = hint_name.strip()
    clean_domain = domain.strip().lower() if domain else ""
    needs_cname = not clean_cname or clean_cname.lower() == slug.lower()
    needs_domain = not clean_domain
    if not needs_cname:
        return clean_cname, clean_domain

    url_map = {
        "ashby": f"https://jobs.ashbyhq.com/{slug}",
        "lever": f"https://jobs.lever.co/{slug}",
        "workable": f"https://apply.workable.com/{slug}/",
        "rippling": f"https://ats.rippling.com/{slug}/jobs",
        "gem": f"https://jobs.gem.com/{slug}",
        "breezy": f"https://{slug}.breezy.hr/",
        "recruitee": f"https://{slug}.recruitee.com/",
        "keka": f"https://{slug}.keka.com/careers/",
    }
    url = url_map.get(plat)
    if url:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
            if r.status_code == 200:
                if needs_cname:
                    m_og = _OG_TITLE_RE_A.search(r.text) or _OG_TITLE_RE_B.search(r.text)
                    raw = html.unescape(m_og.group(1)).strip() if m_og else ""
                    if not raw:
                        m_t = _TITLE_RE.search(r.text)
                        raw = html.unescape(m_t.group(1)).strip() if m_t else ""
                    for suffix in (" - Current Openings", " Jobs", " jobs", " Careers", " careers"):
                        if raw.endswith(suffix) and len(raw) > len(suffix) + 1:
                            raw = raw[: -len(suffix)].strip()
                    if raw and not vb._has_mojibake(raw) and raw.lower() not in (
                        "ashby", "lever", "workable", "rippling", "gem", "breezy", "recruitee", "keka",
                    ):
                        clean_cname = raw
                if needs_domain:
                    dom = signals.extract_domain_from_html(r.text)
                    if dom:
                        clean_domain = dom
        except requests.RequestException:
            pass
    return clean_cname, clean_domain


def verify_and_apply(
    candidates_by_plat: dict[str, list[str]],
    name_hints: Optional[dict[tuple[str, str], str]] = None,
    min_jobs: int = 1,
    workers: int = 16,
    per_host: int = 4,
    delay: float = 0.02,
    apply: bool = False,
    signals_path: Optional[Path] = None,
) -> dict[str, dict[str, int]]:
    rows_by_plat, slugs_lower, icims_hosts = load_existing_catalog()
    today_iso = datetime.now(timezone.utc).date().isoformat()
    signals_map = enrich_boards.load_signals(signals_path) if (apply and signals_path) else {}
    hints = name_hints or {}
    summary: dict[str, dict[str, int]] = {}

    for plat, slugs in candidates_by_plat.items():
        if not slugs:
            continue
        csv_path = ATS_DIR / f"{plat}.csv"
        existing_rows = list(rows_by_plat[plat])
        existing_lower = set(slugs_lower[plat])
        seen_icims = set(icims_hosts) if plat == "icims" else set()
        slugs = [
            s for s in slugs
            if s.lower() not in existing_lower
            and (plat != "icims" or _icims_host(s) not in seen_icims)
        ]
        if not slugs:
            continue
        stats = Counter(candidates=len(slugs), verified=0, empty_skipped=0, miss=0, error=0)
        new_rows: list[dict] = []

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = [
                pool.submit(
                    enrich_boards._enrich_one,
                    plat,
                    slug,
                    max(1, per_host),
                    today_iso,
                    delay,
                    True,
                )
                for slug in slugs
            ]
            for done, fut in enumerate(as_completed(futs), start=1):
                _, slug, sig_row, cname, domain, status = fut.result()
                if status == "ok" and sig_row is not None:
                    open_jobs = int(sig_row.get("open_jobs") or 0)
                    if open_jobs < min_jobs:
                        stats["empty_skipped"] += 1
                    elif slug.lower() in existing_lower:
                        continue
                    elif plat == "icims" and _icims_host(slug) in seen_icims:
                        continue
                    else:
                        hint = hints.get((plat, slug.lower()), "")
                        final_cname, final_domain = _best_effort_company_meta(plat, slug, cname, domain, hint)
                        if plat == "workday" and "|" in final_cname:
                            final_cname = slug.split(".", 1)[0]
                        new_rows.append(
                            {
                                "platform": plat,
                                "slug": slug,
                                "company_name": final_cname,
                                "domain": final_domain,
                            }
                        )
                        existing_lower.add(slug.lower())
                        if plat == "icims":
                            seen_icims.add(_icims_host(slug))
                        if apply and signals_path:
                            signals_map[(plat, slug)] = sig_row
                        stats["verified"] += 1
                elif status == "miss":
                    stats["miss"] += 1
                else:
                    stats["error"] += 1

                if done % 250 == 0 or done == len(slugs):
                    print(
                        f"[discover:{plat}] {done}/{len(slugs)} "
                        f"(verified={stats['verified']}, empty_skipped={stats['empty_skipped']}, "
                        f"miss={stats['miss']}, err={stats['error']})",
                        file=sys.stderr,
                        flush=True,
                    )

        if apply and new_rows:
            combined = existing_rows + new_rows
            combined.sort(
                key=lambda r: (
                    (r.get("company_name") or "").strip().lower() or "zzzzzzzz",
                    (r.get("slug") or "").strip().lower(),
                )
            )
            tmp = csv_path.with_suffix(".csv.tmp")
            with tmp.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=ATS_FIELDS, extrasaction="ignore", lineterminator="\n"
                )
                writer.writeheader()
                writer.writerows(combined)
            tmp.replace(csv_path)
            if signals_path:
                enrich_boards.write_signals(signals_path, signals_map)

        summary[plat] = dict(stats)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover and live-verify new valid ATS boards.")
    parser.add_argument("--platform", action="append", default=[], help="limit to platform(s)")
    parser.add_argument("--no-passive-dns", action="store_true", help="skip subdomain.center/hackertarget/certspotter")
    parser.add_argument("--no-wayback", action="store_true", help="skip Wayback 2024+ root-URL queries")
    parser.add_argument("--no-commoncrawl", action="store_true", help="skip Common Crawl 2026-39 queries")
    parser.add_argument("--include-github-dumps", action="store_true", help="include older GitHub company lists")
    parser.add_argument("--gather-only", action="store_true", help="print candidate counts without probing")
    parser.add_argument("--save-candidates", help="write gathered candidates + name hints JSON to file")
    parser.add_argument("--from-candidates", help="load previously gathered candidates + name hints JSON instead of re-querying")
    parser.add_argument("--min-jobs", type=int, default=1, help="minimum live open jobs required (default: 1)")
    parser.add_argument("--workers", type=int, default=16, help="concurrent verification workers")
    parser.add_argument("--per-host", type=int, default=4, help="concurrent requests per host")
    parser.add_argument("--delay", type=float, default=0.02, help="per-request delay seconds")
    parser.add_argument("--apply", action="store_true", help="append verified boards to ats/<platform>.csv and board_signals.csv")
    parser.add_argument(
        "--signals-path",
        default=str(enrich_boards.DEFAULT_SIGNALS_PATH),
        help="board_signals.csv path to merge verified rows into when --apply is set",
    )
    args = parser.parse_args()

    plat_filter = {p.lower().strip() for p in args.platform} if args.platform else None
    if args.from_candidates:
        payload = json.loads(Path(args.from_candidates).read_text(encoding="utf-8"))
        cands = {
            p: slugs
            for p, slugs in payload.get("candidates", {}).items()
            if not plat_filter or p in plat_filter
        }
        name_hints = {
            (k.split("::", 1)[0], k.split("::", 1)[1]): v
            for k, v in payload.get("name_hints", {}).items()
        }
    else:
        cands, name_hints = gather_candidates(
            platforms=plat_filter,
            include_passive_dns=not args.no_passive_dns,
            include_wayback=not args.no_wayback,
            include_commoncrawl=not args.no_commoncrawl,
            include_github_dumps=args.include_github_dumps,
        )
        if args.save_candidates:
            out_p = Path(args.save_candidates)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(
                json.dumps(
                    {
                        "candidates": cands,
                        "name_hints": {f"{p}::{s}": v for (p, s), v in name_hints.items()},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
    total_cands = sum(len(v) for v in cands.values())
    print(f"[gather] {total_cands} clean net-new candidates across {len(cands)} platforms", file=sys.stderr)
    for plat, slugs in sorted(cands.items(), key=lambda x: -len(x[1])):
        print(f"  {plat:<16} {len(slugs):>6}", file=sys.stderr)

    if args.gather_only:
        return 0

    summary = verify_and_apply(
        cands,
        name_hints=name_hints,
        min_jobs=args.min_jobs,
        workers=args.workers,
        per_host=args.per_host,
        delay=args.delay,
        apply=args.apply,
        signals_path=Path(args.signals_path) if args.apply else None,
    )
    total_verified = sum(s["verified"] for s in summary.values())
    print(f"[done] verified={total_verified} live boards (apply={args.apply})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
