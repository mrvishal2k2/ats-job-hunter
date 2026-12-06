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


def _match_rank(row: dict[str, str], term_lower: str, word_re: re.Pattern[str]) -> int | None:
    """Return match quality rank (0=best .. 3=substring), or None if no match."""
    name = row["company_name"].lower()
    slug = row["slug"].lower()
    if term_lower == name or term_lower == slug:
        return 0
    if (name and name.startswith(term_lower)) or slug.startswith(term_lower):
        return 1
    if (name and word_re.search(name)) or word_re.search(slug):
        return 2
    if term_lower in name or term_lower in slug:
        return 3
    return None


def _search_rows(rows: list[dict[str, str]], queries: list[str]) -> list[dict[str, str]]:
    compiled = [
        (q, q.lower(), re.compile(rf"\b{re.escape(q.lower())}\b"))
        for q in queries
    ]
    best_by_key: dict[tuple[str, str], tuple[int, int, str, str, str, dict[str, str]]] = {}

    for row in rows:
        key = (row["platform"], row["slug"])
        display = row["company_name"] or row["slug"]
        for raw_q, q_lower, word_re in compiled:
            rank = _match_rank(row, q_lower, word_re)
            if rank is None:
                continue
            cand = (
                rank,
                len(display),
                row["platform"],
                display.lower(),
                row["slug"].lower(),
                {**row, "matched_query": raw_q},
            )
            prev = best_by_key.get(key)
            if prev is None or cand[:5] < prev[:5]:
                best_by_key[key] = cand

    ranked = sorted(best_by_key.values(), key=lambda item: item[:5])
    return [item[5] for item in ranked]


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
        "--limit",
        type=int,
        default=None,
        help="max rows to emit (default: 50 for query mode, unlimited for --sample; 0 = unlimited)",
    )
    parser.add_argument("--format", choices=("table", "csv", "jsonl"), default="table")
    parser.add_argument("--out", default="-", help="output path; use - for stdout (default: -)")
    args = parser.parse_args()

    queries = _parse_queries(args.query, args.names_file)
    if not queries and args.sample is None:
        parser.error("provide at least one --query, --names-file, or --sample")

    rows = _load_rows(args.platform)
    include_query = bool(queries)

    if queries:
        results = _search_rows(rows, queries)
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

    print(f"[find_companies] matched={len(results)} boards", file=sys.stderr)
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
