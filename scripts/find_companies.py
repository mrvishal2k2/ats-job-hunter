#!/usr/bin/env python3
"""Offline company-to-ATS board resolver and sampler.

Searches the packaged ATS board CSVs (or data/all_comp.csv) by company name
and/or board slug so an AI or user can build a targeted shortlist before
scraping live feeds.

Examples:
    python3 scripts/find_companies.py --query stripe --query openai
    python3 scripts/find_companies.py --names-file .job_hunt/wishlist.txt --format csv --out .job_hunt/targets.csv
    python3 scripts/find_companies.py --platform ashby --sample 40 --seed 42 --format csv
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
ATS_DIR = PACK_ROOT / "ats"
MASTER_CSV = PACK_ROOT / "data" / "all_comp.csv"


def _available_platforms() -> list[str]:
    if not ATS_DIR.exists():
        return []
    return sorted(p.stem for p in ATS_DIR.glob("*.csv"))


def _parse_queries(raw_queries: list[str], names_file: str | None) -> list[str]:
    terms: list[str] = []
    for item in raw_queries:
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
                        "domain": (row.get("domain") or "").strip(),
                    }
                )
    return rows


def _norm(text: str) -> str:
    # Fold accents instead of dropping the whole character: "Köln" -> "koln"
    # (not "kln", which would falsely match "klnswiss").
    folded = unicodedata.normalize("NFKD", text.replace("ß", "ss").replace("ẞ", "SS"))
    folded = folded.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", folded.lower())


def _match_rank(
    name: str,
    slug: str,
    name_norm: str,
    slug_norm: str,
    term_lower: str,
    term_norm: str,
    word_re: re.Pattern[str],
    exact: bool = False,
) -> int | None:
    """Return match quality rank (0=best .. 3=substring), or None if no match."""
    if term_lower == name or term_lower == slug or (
        term_norm and (term_norm == name_norm or term_norm == slug_norm)
    ):
        return 0
    if exact:
        return None
    if (
        (name and name.startswith(term_lower))
        or slug.startswith(term_lower)
        or (len(term_norm) >= 3 and (name_norm.startswith(term_norm) or slug_norm.startswith(term_norm)))
    ):
        return 1
    if (name and word_re.search(name)) or word_re.search(slug):
        return 2
    if (
        term_lower in name
        or term_lower in slug
        or (len(term_norm) >= 3 and (term_norm in name_norm or term_norm in slug_norm))
    ):
        return 3
    return None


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
        display = row["company_name"] or row["slug"]
        indexed.append((row, name, slug, _norm(name), _norm(slug), display))

    best_by_key: dict[tuple[str, str], tuple[int, int, str, str, str, dict[str, str]]] = {}
    matched_queries: set[str] = set()

    for raw_q in queries:
        q_lower = raw_q.lower()
        q_norm = _norm(raw_q)
        word_re = re.compile(rf"\b{re.escape(q_lower)}\b")
        per_query: list[tuple[int, int, str, str, str, dict[str, str]]] = []
        for row, name, slug, name_norm, slug_norm, display in indexed:
            rank = _match_rank(
                name, slug, name_norm, slug_norm, q_lower, q_norm, word_re, exact=exact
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


def _write_table(rows: list[dict[str, str]], handle, include_query: bool) -> None:
    cols = ["platform", "slug", "company_name"]
    if include_query:
        cols.append("matched_query")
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
        description="Search or sample packaged ATS boards by company name, slug, or platform."
    )
    parser.add_argument(
        "--query",
        action="append",
        default=[],
        help="company name or slug substring (repeatable or comma-separated)",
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
        "--sample",
        type=int,
        help="sample N boards (from matching results, or full filtered pool without queries)",
    )
    parser.add_argument("--seed", type=int, help="random seed for reproducible --sample")
    parser.add_argument(
        "--exact",
        action="store_true",
        help="only return exact matches (including punctuation/space-normalized slug/name matches)",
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
        help="max rows to emit (default: >=50 in query mode, unlimited for --sample; 0 = unlimited)",
    )
    parser.add_argument("--format", choices=("table", "csv", "jsonl"), default="table")
    parser.add_argument("--out", default="-", help="output path; use - for stdout (default: -)")
    args = parser.parse_args()

    queries = _parse_queries(args.query, args.names_file)
    if not queries and args.sample is None:
        parser.error("provide at least one --query, --names-file, or --sample")

    effective_per_query = args.max_per_query
    if effective_per_query is None:
        effective_per_query = 5 if len(queries) > 1 else 0

    rows = _load_rows(args.platform)
    include_query = bool(queries)
    unmatched: list[str] = []

    if queries:
        results, unmatched = _search_rows(
            rows,
            queries,
            exact=args.exact,
            max_per_query=max(0, effective_per_query),
        )
    else:
        results = rows

    if args.sample is not None:
        if args.sample < 0:
            parser.error("--sample must be >= 0")
        rng = random.Random(args.seed)
        if len(results) > args.sample:
            results = rng.sample(results, args.sample)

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

    out_path = Path(args.out) if args.out != "-" else None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out = out_path.open("w", encoding="utf-8", newline="")
    else:
        out = sys.stdout

    try:
        if args.format == "table":
            _write_table(results, out, include_query=include_query)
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

    if unmatched:
        print(
            f"[find_companies] unmatched ({len(unmatched)}): {', '.join(unmatched)}",
            file=sys.stderr,
        )
    print(f"[find_companies] matched={len(results)} boards", file=sys.stderr)
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
