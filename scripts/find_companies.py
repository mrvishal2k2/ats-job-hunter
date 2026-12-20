#!/usr/bin/env python3
"""Offline company-to-ATS board resolver and sampler.

Searches the packaged ATS board CSVs (or data/all_comp.csv) by company name,
board slug, or domain, and optionally filters by ATS description support or
board-level hiring signals in data/board_signals.csv (hiring_countries,
open_jobs, has_remote, departments).

Examples:
    python3 scripts/find_companies.py --query stripe --query openai
    python3 scripts/find_companies.py --names-file .job_hunt/wishlist.txt --format csv --out .job_hunt/targets.csv
    python3 scripts/find_companies.py --platform ashby --sample 40 --seed 42 --format csv
    python3 scripts/find_companies.py --country IN --min-jobs 1 --has-descriptions --with-signals --limit 50
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import unicodedata
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))

from source.signals import DESCRIPTION_PLATFORMS, is_ats_or_third_party_host  # noqa: E402

ATS_DIR = PACK_ROOT / "ats"
MASTER_CSV = PACK_ROOT / "data" / "all_comp.csv"
DEFAULT_SIGNALS_CSV = PACK_ROOT / "data" / "board_signals.csv"


def _available_platforms() -> list[str]:
    if not ATS_DIR.exists():
        return []
    return sorted(p.stem for p in ATS_DIR.glob("*.csv"))


def _parse_terms(raw_items: list[str], names_file: str | None = None) -> list[str]:
    terms: list[str] = []
    for item in raw_items:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned:
                terms.append(cleaned)
    if names_file:
        text = Path(names_file).read_text(encoding="utf-8")
        for line in text.splitlines():
            cleaned = line.strip()
            if not cleaned or cleaned.startswith("#"):
                continue
            terms.append(cleaned)
    return list(dict.fromkeys(terms))


def _load_rows(platforms: list[str]) -> list[dict[str, str]]:
    known = set(_available_platforms())
    if platforms:
        unknown = [p for p in platforms if p not in known]
        if unknown:
            raise SystemExit(
                f"unknown platform(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(known))}"
            )
        paths = [ATS_DIR / f"{p}.csv" for p in dict.fromkeys(platforms)]
    elif MASTER_CSV.exists():
        paths = [MASTER_CSV]
    else:
        paths = [ATS_DIR / f"{p}.csv" for p in sorted(known)]

    rows: list[dict[str, str]] = []
    for path in paths:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            for row in csv.DictReader(handle):
                slug = (row.get("slug") or "").strip()
                platform = (row.get("platform") or path.stem).strip()
                if not slug or not platform:
                    continue
                rows.append(
                    {
                        "platform": platform,
                        "slug": slug,
                        "company_name": (row.get("company_name") or "").strip(),
                        "domain": (row.get("domain") or "").strip().lower(),
                    }
                )
    return rows


def _load_signals(signals_arg: str | None) -> tuple[dict[tuple[str, str], dict[str, str]], bool]:
    if signals_arg:
        path = Path(signals_arg)
        if not path.exists():
            raise SystemExit(f"signals file not found: {path}")
    else:
        path = DEFAULT_SIGNALS_CSV
        if not path.exists():
            return {}, False

    signals: dict[tuple[str, str], dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            plat = (row.get("platform") or "").strip().lower()
            slug = (row.get("slug") or "").strip()
            if not plat or not slug:
                continue
            signals[(plat, slug)] = {
                "open_jobs": (row.get("open_jobs") or "").strip(),
                "hiring_countries": (row.get("hiring_countries") or "").strip(),
                "has_remote": (row.get("has_remote") or "").strip().lower(),
                "departments": (row.get("departments") or "").strip(),
            }
    return signals, True


def _norm(text: str) -> str:
    # Fold accents instead of dropping the whole character: "Köln" -> "koln"
    # (not "kln", which would falsely match "klnswiss").
    folded = unicodedata.normalize("NFKD", text.replace("ß", "ss").replace("ẞ", "SS"))
    folded = folded.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", folded.lower())


def _match_rank(
    name: str,
    slug: str,
    domain: str,
    name_norm: str,
    slug_norm: str,
    domain_norm: str,
    term_lower: str,
    term_norm: str,
    word_re: re.Pattern[str],
    exact: bool = False,
) -> int | None:
    """Return match quality rank (0=best .. 3=substring), or None if no match."""
    if (
        term_lower == name
        or term_lower == slug
        or (domain and term_lower == domain)
        or (
            term_norm
            and (
                term_norm == name_norm
                or term_norm == slug_norm
                or (domain_norm and term_norm == domain_norm)
            )
        )
    ):
        return 0
    if exact:
        return None
    if (
        (name and name.startswith(term_lower))
        or slug.startswith(term_lower)
        or (domain and domain.startswith(term_lower))
        or (
            len(term_norm) >= 3
            and (
                name_norm.startswith(term_norm)
                or slug_norm.startswith(term_norm)
                or (domain_norm and domain_norm.startswith(term_norm))
            )
        )
    ):
        return 1
    if (name and word_re.search(name)) or word_re.search(slug) or (domain and word_re.search(domain)):
        return 2
    if (
        term_lower in name
        or term_lower in slug
        or (domain and term_lower in domain)
        or (
            len(term_norm) >= 3
            and (
                term_norm in name_norm
                or term_norm in slug_norm
                or (domain_norm and term_norm in domain_norm)
            )
        )
    ):
        return 3
    return None


def _matches_domain_filter(domain: str, filters: list[str]) -> bool:
    if not filters:
        return True
    if not domain:
        return False
    dom = domain.lower()
    for pat in filters:
        p = pat.lower().lstrip("*").strip()
        if not p:
            continue
        if p.startswith("."):
            if dom.endswith(p):
                return True
        elif dom == p or dom.endswith("." + p) or p in dom:
            return True
    return False


_AGENCY_NAME_RE = re.compile(
    r"\b(?:recruit(?:ing|ment|ers?)|staffing|manpower|headhunt\w*|placement\w*|"
    r"hr\s+solutions|talent\s+solutions|consultancy|executive\s+search)\b",
    re.I,
)


def _filter_rows(
    rows: list[dict[str, str]],
    signals: dict[tuple[str, str], dict[str, str]],
    has_descriptions: bool = False,
    domain_filters: list[str] | None = None,
    country_filters: list[str] | None = None,
    min_jobs: int | None = None,
    max_open_jobs: int | None = None,
    has_remote: bool = False,
    dept_filters: list[str] | None = None,
    max_countries: int | None = None,
    exclude_agencies: bool = False,
) -> list[dict[str, str]]:
    want_countries = {c.upper() for c in (country_filters or []) if c.strip()}
    dept_pats: list[re.Pattern[str]] = []
    for raw in dept_filters or []:
        try:
            dept_pats.append(re.compile(raw, re.I))
        except re.error:
            dept_pats.append(re.compile(re.escape(raw), re.I))

    kept: list[dict[str, str]] = []
    for row in rows:
        plat = row["platform"].lower()
        if has_descriptions and plat not in DESCRIPTION_PLATFORMS:
            continue
        if domain_filters and not _matches_domain_filter(row.get("domain", ""), domain_filters):
            continue

        sig = signals.get((plat, row["slug"]), {})
        open_jobs_raw = sig.get("open_jobs", "")
        countries_raw = sig.get("hiring_countries", "")
        remote_raw = sig.get("has_remote", "")
        depts_raw = sig.get("departments", "")

        if min_jobs is not None:
            try:
                if int(open_jobs_raw) < min_jobs:
                    continue
            except (TypeError, ValueError):
                continue

        if max_open_jobs is not None and open_jobs_raw:
            try:
                if int(open_jobs_raw) > max_open_jobs:
                    continue
            except (TypeError, ValueError):
                pass

        if exclude_agencies:
            label = f"{row.get('company_name', '')} {row.get('slug', '')}"
            if _AGENCY_NAME_RE.search(label):
                continue

        if want_countries or max_countries is not None:
            board_countries = {c.strip().upper() for c in countries_raw.split("|") if c.strip()}
            if want_countries and not (board_countries & want_countries):
                continue
            if max_countries is not None and (not board_countries or len(board_countries) > max_countries):
                continue

        if has_remote and remote_raw != "true":
            continue

        if dept_pats and not any(p.search(depts_raw) for p in dept_pats):
            continue

        enriched = dict(row)
        enriched["open_jobs"] = open_jobs_raw
        enriched["hiring_countries"] = countries_raw
        enriched["has_remote"] = remote_raw
        enriched["departments"] = depts_raw
        kept.append(enriched)
    return kept


def _search_rows(
    rows: list[dict[str, str]],
    queries: list[str],
    exact: bool = False,
    max_per_query: int = 0,
) -> tuple[list[dict[str, str]], list[str]]:
    indexed = []
    for row in rows:
        name = row["company_name"].lower()
        slug = row["slug"].lower()
        domain = (row.get("domain") or "").lower()
        if domain and is_ats_or_third_party_host(domain):
            domain = ""
        display = row["company_name"] or row["slug"]
        indexed.append(
            (row, name, slug, domain, _norm(name), _norm(slug), _norm(domain), display)
        )

    best_by_key: dict[tuple[str, str], tuple[int, int, str, str, str, dict[str, str]]] = {}
    matched_queries: set[str] = set()

    for raw_q in queries:
        q_lower = raw_q.lower()
        q_norm = _norm(raw_q)
        word_re = re.compile(rf"\b{re.escape(q_lower)}\b")
        per_query: list[tuple[int, int, str, str, str, dict[str, str]]] = []
        for row, name, slug, domain, name_norm, slug_norm, domain_norm, display in indexed:
            rank = _match_rank(
                name,
                slug,
                domain,
                name_norm,
                slug_norm,
                domain_norm,
                q_lower,
                q_norm,
                word_re,
                exact=exact,
            )
            if rank is None:
                continue
            per_query.append(
                (
                    rank,
                    len(display),
                    row["platform"],
                    display.lower(),
                    slug,
                    {**row, "matched_query": raw_q},
                )
            )
        if not per_query:
            continue
        matched_queries.add(raw_q)
        per_query.sort(key=lambda item: item[:5])
        if max_per_query > 0:
            per_query = per_query[:max_per_query]
        for cand in per_query:
            row = cand[5]
            key = (row["platform"], row["slug"])
            prev = best_by_key.get(key)
            if prev is None or cand[:5] < prev[:5]:
                best_by_key[key] = cand

    ranked = sorted(best_by_key.values(), key=lambda item: item[:5])
    unmatched = [q for q in queries if q not in matched_queries]
    return [item[5] for item in ranked], unmatched


def _write_table(
    rows: list[dict[str, str]],
    handle,
    include_query: bool,
    with_signals: bool,
) -> None:
    cols = ["platform", "slug", "company_name"]
    if any(r.get("domain") for r in rows) or with_signals:
        cols.append("domain")
    if include_query:
        cols.append("matched_query")
    if with_signals:
        cols.extend(["open_jobs", "hiring_countries", "has_remote", "departments"])
    widths = {c: len(c) for c in cols}
    for row in rows:
        for c in cols:
            widths[c] = min(48, max(widths[c], len(row.get(c, ""))))

    def fmt_line(values: dict[str, str]) -> str:
        cells = []
        for c in cols:
            val = values.get(c, "")
            if len(val) > 48:
                val = val[:45] + "..."
            cells.append(val.ljust(widths[c]))
        return "  ".join(cells).rstrip()

    handle.write(fmt_line({c: c for c in cols}) + "\n")
    handle.write(fmt_line({c: "-" * widths[c] for c in cols}) + "\n")
    for row in rows:
        handle.write(fmt_line(row) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Search or sample packaged ATS boards by company name, slug, domain, "
            "or hiring signals. Exit code 0 when >=1 board matches, 1 when 0 match."
        )
    )
    parser.add_argument(
        "--query",
        action="append",
        default=[],
        help="company name, slug, or domain substring (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--names-file",
        help="file with one company name or keyword per line (# comments ignored)",
    )
    parser.add_argument(
        "--platform",
        action="append",
        default=[],
        help="restrict search/sampling to an ATS key (repeatable)",
    )
    parser.add_argument(
        "--domain",
        action="append",
        default=[],
        help="filter by employer domain or suffix (e.g. stripe.com, .in; repeatable or comma-separated)",
    )
    parser.add_argument(
        "--has-descriptions",
        action="store_true",
        help="restrict to ATS platforms whose feeds expose full job descriptions",
    )
    parser.add_argument(
        "--signals",
        help="path to board_signals.csv (defaults to data/board_signals.csv when present)",
    )
    parser.add_argument(
        "--country",
        action="append",
        default=[],
        help="filter by hiring_countries in board_signals.csv (e.g. IN, US; repeatable or comma-separated)",
    )
    parser.add_argument(
        "--min-jobs",
        type=int,
        default=None,
        help="filter to boards with open_jobs >= N in board_signals.csv",
    )
    parser.add_argument(
        "--max-open-jobs",
        type=int,
        default=None,
        help="exclude boards with open_jobs > N in board_signals.csv (suppresses mega staffing boards)",
    )
    parser.add_argument(
        "--exclude-agencies",
        action="store_true",
        help="opt-in heuristic to exclude obvious recruiting/staffing agency names & slugs",
    )
    parser.add_argument(
        "--per-platform-cap",
        type=int,
        default=None,
        help="cap emitted boards per ATS platform so large platforms do not crowd out smaller ones",
    )
    parser.add_argument(
        "--has-remote",
        action="store_true",
        help="filter to boards with has_remote=true in board_signals.csv",
    )
    parser.add_argument(
        "--department",
        action="append",
        default=[],
        help="filter by departments in board_signals.csv (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--max-countries",
        type=int,
        default=None,
        help="exclude boards hiring across more than N countries (helps filter global staffing agencies)",
    )
    parser.add_argument(
        "--with-signals",
        action="store_true",
        help="include open_jobs, hiring_countries, has_remote, and departments in output",
    )
    parser.add_argument(
        "--sample",
        type=int,
        help="sample N boards (from matching results, or full filtered pool without queries)",
    )
    parser.add_argument("--seed", type=int, help="random seed for reproducible --sample")
    parser.add_argument(
        "--exact",
        action="store_true",
        help="only return exact matches (including punctuation/space-normalized slug/name/domain matches)",
    )
    parser.add_argument(
        "--max-per-query",
        type=int,
        default=None,
        help="cap results per query term (default: 5 for multi-query runs, unlimited for single query; 0 = unlimited)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="max rows to emit (default: >=50 in query/filter mode, unlimited for --sample; 0 = unlimited)",
    )
    parser.add_argument("--format", choices=("table", "csv", "jsonl"), default="table")
    parser.add_argument("--out", default="-", help="output path; use - for stdout (default: -)")
    args = parser.parse_args()

    queries = _parse_terms(args.query, args.names_file)
    domain_filters = _parse_terms(args.domain)
    country_filters = _parse_terms(args.country)
    dept_filters = _parse_terms(args.department)

    has_any_filter = bool(
        queries
        or args.sample is not None
        or domain_filters
        or args.has_descriptions
        or country_filters
        or args.min_jobs is not None
        or args.max_open_jobs is not None
        or args.has_remote
        or dept_filters
        or args.max_countries is not None
        or args.exclude_agencies
    )
    if not has_any_filter:
        parser.error("provide at least one --query, --names-file, --sample, or filter flag")

    signals_map, signals_loaded = _load_signals(args.signals)
    needs_signals = bool(
        country_filters
        or args.min_jobs is not None
        or args.max_open_jobs is not None
        or args.has_remote
        or dept_filters
        or args.max_countries is not None
    )
    if needs_signals and (not signals_loaded or not signals_map):
        print(
            "[find_companies] warning: no board signals loaded; run "
            "`python3 tools/enrich_boards.py --platform <key>` to populate data/board_signals.csv",
            file=sys.stderr,
        )

    effective_per_query = args.max_per_query
    if effective_per_query is None:
        effective_per_query = 5 if len(queries) > 1 else 0

    rows = _load_rows(args.platform)
    filtered_rows = _filter_rows(
        rows,
        signals_map,
        has_descriptions=args.has_descriptions,
        domain_filters=domain_filters,
        country_filters=country_filters,
        min_jobs=args.min_jobs,
        max_open_jobs=args.max_open_jobs,
        has_remote=args.has_remote,
        dept_filters=dept_filters,
        max_countries=args.max_countries,
        exclude_agencies=args.exclude_agencies,
    )

    include_query = bool(queries)
    unmatched: list[str] = []
    filtered_out: list[str] = []

    if queries:
        results, unmatched = _search_rows(
            filtered_rows,
            queries,
            exact=args.exact,
            max_per_query=max(0, effective_per_query),
        )
        if unmatched and len(filtered_rows) < len(rows):
            _unfiltered_hits, truly_unmatched = _search_rows(
                rows,
                unmatched,
                exact=args.exact,
                max_per_query=1,
            )
            truly_set = set(truly_unmatched)
            filtered_out = [q for q in unmatched if q not in truly_set]
            unmatched = truly_unmatched
    else:
        results = filtered_rows
        if args.sample is None and (needs_signals or args.with_signals):
            def _jobs_sort_key(r: dict[str, str]) -> tuple[int, str, str, str]:
                try:
                    oj = -int(r.get("open_jobs") or -1)
                except ValueError:
                    oj = 1
                return (oj, r["platform"], (r["company_name"] or r["slug"]).lower(), r["slug"])

            results.sort(key=_jobs_sort_key)

    if args.sample is not None:
        if args.sample < 0:
            parser.error("--sample must be >= 0")
        rng = random.Random(args.seed)
        if len(results) > args.sample:
            results = rng.sample(results, args.sample)

    if args.per_platform_cap is not None and args.per_platform_cap > 0:
        plat_counts: dict[str, int] = {}
        capped: list[dict[str, str]] = []
        for r in results:
            p = r["platform"].lower()
            if plat_counts.get(p, 0) >= args.per_platform_cap:
                continue
            plat_counts[p] = plat_counts.get(p, 0) + 1
            capped.append(r)
        results = capped

    effective_limit = args.limit
    if effective_limit is None and args.sample is None:
        if args.max_per_query == 0:
            # Explicit 0 means "no per-query cap" and therefore no global cap.
            effective_limit = 0
        elif len(queries) > 1 and effective_per_query > 0:
            effective_limit = max(50, len(queries) * effective_per_query)
        else:
            effective_limit = 50
    if effective_limit and effective_limit > 0:
        results = results[:effective_limit]

    fields = ["platform", "slug", "company_name", "domain"]
    if include_query:
        fields.append("matched_query")
    if args.with_signals:
        fields.extend(["open_jobs", "hiring_countries", "has_remote", "departments"])

    out_path = Path(args.out) if args.out != "-" else None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out = out_path.open("w", encoding="utf-8", newline="")
    else:
        out = sys.stdout

    try:
        if args.format == "table":
            _write_table(results, out, include_query=include_query, with_signals=args.with_signals)
        elif args.format == "csv":
            writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows(results)
        else:
            for row in results:
                record = {k: row.get(k, "") for k in fields}
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
    finally:
        if out is not sys.stdout:
            out.close()

    if filtered_out:
        print(
            f"[find_companies] filtered out by active flags ({len(filtered_out)}): {', '.join(filtered_out)}",
            file=sys.stderr,
        )
    if unmatched:
        print(
            f"[find_companies] unmatched ({len(unmatched)}): {', '.join(unmatched)}",
            file=sys.stderr,
        )
    print(f"[find_companies] matched={len(results)} boards", file=sys.stderr)
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
