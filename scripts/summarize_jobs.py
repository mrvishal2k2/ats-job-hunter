#!/usr/bin/env python3
"""Stage 3.5 triage helper for JSONL output produced by scripts/run_batch.py.

Reads scraped job records and emits compact, non-authoritative audit hints
(YOE range, work mode, shifts, disclosed pay, body seniority/trap flags,
URL-slug YOE hints, and duplicate-JD clusters) without altering the 13-field
Job schema.

Examples:
    python3 scripts/summarize_jobs.py --input .job_hunt/jobs.jsonl
    python3 scripts/summarize_jobs.py --input .job_hunt/jobs.jsonl --format csv --out .job_hunt/triage.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

YOE_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:\+|plus)?\s*(?:to|[-–—])\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
    re.I,
)
YOE_SINGLE_RE = re.compile(
    r"(?:minimum(?:\s+of)?|at\s+least|require[ds]?|with|having)?\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)(?:\s+of)?(?:\s+(?:experience|exp|relevant|hands[- ]on|professional|software|industry|work|coding|development|support))?",
    re.I,
)
YOE_REQ_CUE_RE = re.compile(
    r"\b(?:experience|exp|minimum|at\s+least|require[ds]?|qualifications?|hands[- ]on|proficien\w+|background|must\s+have|bringing|bring)\b",
    re.I,
)
YOE_NOISE_RE = re.compile(
    r"\b(?:anniversary|vintage|founded|established|history|heritage|serving|celebrating|for\s+over\s+\d+\s+years?|sustainable\s+growth|challenged|decades?)\b",
    re.I,
)
URL_YOE_RE = re.compile(r"(?:^|[^a-z0-9])(\d{1,2}[-_](?:to[-_])?\d{1,2}[-_]?(?:yrs?|years?)|\d{1,2}\+?[-_]?(?:yrs?|years?))(?:[^a-z0-9]|$)", re.I)

PAY_PATTERNS = [
    re.compile(
        r"(?:₹|INR|Rs\.?)\s*[\d,.]+\s*(?:[-–—to]+\s*(?:₹|INR|Rs\.?)?\s*[\d,.]+)?\s*(?:LPA|lakhs?|lacs?|crores?|cr|per\s+(?:annum|year|month)|/\s*(?:yr|year|mo|month)|p\.?a\.?)?",
        re.I,
    ),
    re.compile(
        r"[\d,.]+\s*(?:[-–—to]+\s*[\d,.]+)?\s*(?:LPA|lakhs?\s*(?:per\s+annum|p\.?a\.?)?)\b",
        re.I,
    ),
    re.compile(
        r"(?:USD|\$|EUR|€|GBP|£|CAD|AUD)\s*[\d,.]+[kK]?\s*(?:[-–—to]+\s*(?:USD|\$|EUR|€|GBP|£|CAD|AUD)?\s*[\d,.]+[kK]?)?\s*(?:per\s+(?:year|annum|hour|month)|/\s*(?:yr|year|hr|hour|mo|month)|annually|a\s+year)?",
        re.I,
    ),
]
PAY_NOISE_RE = re.compile(
    r"\b(?:raised|funding|series\s+[a-z]|revenue|valuation|customers?|users?|million|billion|market\s+cap|arr|gmv|transactions?|worth|invested|investors?)\b",
    re.I,
)

BODY_FLAG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("AVP", re.compile(r"\b(?:assistant\s+vice\s+president|avp(?:\s+expectations)?)\b", re.I)),
    ("VP", re.compile(r"\b(?:vice\s+president(?:\s+expectations)?)\b", re.I)),
    ("DIRECTOR", re.compile(r"\bdirector\s+(?:level|expectations)\b", re.I)),
    ("STAFF", re.compile(r"\bstaff\s+(?:engineer|developer|level)\b", re.I)),
    ("PRINCIPAL", re.compile(r"\bprincipal\s+(?:engineer|developer|architect|level)\b", re.I)),
    ("ADVISOR", re.compile(r"\badvisor\s+(?:level|expectations)\b", re.I)),
    ("E5_E6", re.compile(r"\b(?:E5|E6|L5|L6|IC5|IC6)\b")),
    ("SE3", re.compile(r"\b(?:SE\s*3|SDE\s*[- ]?(?:III|3)|Software\s+Engineer\s+III)\b", re.I)),
    ("NO_PF_UAN", re.compile(r"\b(?:no\s+provident\s+fund|no\s+pf\b|no\s+uan|uan\s+account)\b", re.I)),
    ("BATCH_YEAR", re.compile(r"\b202[4-7]\s*(?:batch|graduates?|pass[- ]?outs?)\b", re.I)),
    ("HIDDEN_INTERNSHIP", re.compile(r"\b(?:about\s+the\s+internship|duration\s+of\s+(?:the\s+)?internship|stipend)\b", re.I)),
    ("CAREER_GAP_CLAUSE", re.compile(r"\b(?:no\s+(?:career|education|academic)\s+gaps?|gap\s+in\s+(?:education|career)|active\s+backlogs?)\b", re.I)),
]

SHIFT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("24x7", re.compile(r"\b(?:24\s*[x×/]\s*7|24\s*by\s*7)\b", re.I)),
    ("rotational", re.compile(r"\b(?:rotational|rotating)\s+shifts?\b", re.I)),
    ("night", re.compile(r"\b(?:night|us|uk|graveyard|overnight)\s+shifts?\b", re.I)),
    ("weekend", re.compile(r"\bweekend\s+(?:support|shifts?|on[- ]call)\b", re.I)),
]

HYBRID_RE = re.compile(r"(?:#LI-Hybrid|\bhybrid\s+(?:work|model|working|role|schedule|arrangement|mode)\b|\bhybrid\b)", re.I)
ONSITE_RE = re.compile(r"(?:#LI-Onsite|\bon[- ]?site\s+(?:only|role|work|model|position)\b|\bwork\s+from\s+office\b|\bwfo\b|\bin[- ]office\s+\d\s+days\b)", re.I)
REMOTE_BODY_RE = re.compile(r"(?:#LI-Remote|\bfully\s+remote\b|\b100%\s+remote\b|\bwork\s+from\s+(?:home|anywhere)\b)", re.I)

FIELDS = [
    "dup_group",
    "dup_count",
    "platform",
    "company",
    "title",
    "posted_at",
    "locations",
    "work_mode_hint",
    "shift_hint",
    "yoe_hint",
    "url_yoe_hint",
    "pay_hint",
    "desc_chars",
    "body_flags",
    "apply_url",
]


def _extract_yoe_hint(text: str) -> str:
    if not text:
        return ""
    found: list[tuple[int, str]] = []
    for line in text.splitlines():
        ln = line.strip()
        if not ln or YOE_NOISE_RE.search(ln):
            continue
        if not YOE_REQ_CUE_RE.search(ln) and "yrs" not in ln.lower() and "years" not in ln.lower():
            continue
        for m in YOE_RANGE_RE.finditer(ln):
            lo, hi = int(m.group(1)), int(m.group(2))
            if 0 <= lo <= hi <= 25:
                found.append((lo, f"{lo}-{hi}"))
        for m in YOE_SINGLE_RE.finditer(ln):
            # Skip numbers already covered by a range on the same line.
            if not YOE_REQ_CUE_RE.search(ln):
                continue
            val = int(m.group(1))
            if 0 <= val <= 25:
                span = m.group(0)
                label = f"{val}+" if "+" in span else str(val)
                found.append((val, label))
    if not found:
        return ""
    # Prefer ranges when present, otherwise unique labels preserving order.
    ranges = [lbl for _, lbl in found if "-" in lbl]
    labels = list(dict.fromkeys(ranges if ranges else [lbl for _, lbl in found]))
    return "|".join(labels[:3])


def _extract_pay_hint(text: str) -> str:
    if not text:
        return ""
    for line in text.splitlines():
        ln = line.strip()
        if not ln or PAY_NOISE_RE.search(ln):
            continue
        for pat in PAY_PATTERNS:
            m = pat.search(ln)
            if not m:
                continue
            snippet = m.group(0).strip()
            # Filter bare symbols or tiny integers unrelated to salary.
            digits = re.sub(r"[^0-9]", "", snippet)
            if not digits:
                continue
            if snippet.startswith(("$", "€", "£")) and int(digits[:9]) < 15 and "k" not in snippet.lower() and "hour" not in snippet.lower() and "/hr" not in snippet.lower():
                continue
            return snippet[:60]
    return ""


def _extract_work_mode(job: dict) -> str:
    desc = job.get("description") or ""
    if job.get("is_remote") is True:
        return "remote"
    if HYBRID_RE.search(desc):
        return "hybrid"
    if ONSITE_RE.search(desc):
        return "onsite"
    if REMOTE_BODY_RE.search(desc):
        return "remote"
    return "unknown"


def _extract_shifts(text: str) -> str:
    hits = [label for label, pat in SHIFT_PATTERNS if pat.search(text)]
    return "|".join(hits) if hits else "none"


def _extract_url_yoe(url: str) -> str:
    m = URL_YOE_RE.search(url or "")
    return m.group(1) if m else ""


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").replace("\xa0", " ").strip().lower())


def summarize_records(records: list[dict]) -> list[dict[str, str]]:
    """Return enriched triage rows with duplicate-JD clustering."""
    groups: dict[tuple[str, str, str], int] = {}
    group_counts: dict[int, int] = {}
    group_locs: dict[int, list[str]] = {}
    assigned: list[tuple[dict, int]] = []

    for rec in records:
        company = (rec.get("company_name") or rec.get("company_slug") or "").strip()
        title = (rec.get("title") or "").replace("\xa0", " ").strip()
        desc = (rec.get("description") or "").strip()
        sig = (
            company.lower(),
            _norm_title(title),
            re.sub(r"\s+", " ", desc[:300].lower()),
        )
        gid = groups.get(sig)
        if gid is None:
            gid = len(groups) + 1
            groups[sig] = gid
            group_counts[gid] = 0
            group_locs[gid] = []
        group_counts[gid] += 1
        for loc in rec.get("locations") or []:
            loc_s = str(loc).strip()
            if loc_s and loc_s not in group_locs[gid]:
                group_locs[gid].append(loc_s)
        assigned.append((rec, gid))

    seen_gid: set[int] = set()
    rows: list[dict[str, str]] = []
    for rec, gid in assigned:
        if gid in seen_gid:
            continue
        seen_gid.add(gid)
        desc = (rec.get("description") or "").strip()
        title = (rec.get("title") or "").replace("\xa0", " ").strip()
        company = (rec.get("company_name") or rec.get("company_slug") or "").strip()
        url = (rec.get("apply_url") or "").strip()
        posted = (rec.get("posted_at") or "").strip()

        flags: list[str] = []
        if not desc:
            flags.append("NO_DESC")
        elif len(desc) < 120:
            flags.append("STUB_JD")
        if not posted:
            flags.append("UNDATED")
        for label, pat in BODY_FLAG_PATTERNS:
            if pat.search(desc):
                flags.append(label)
        url_yoe = _extract_url_yoe(url)
        if url_yoe:
            flags.append("URL_YOE_HINT")

        rows.append(
            {
                "dup_group": str(gid),
                "dup_count": str(group_counts[gid]),
                "platform": (rec.get("platform") or "").strip(),
                "company": company,
                "title": title,
                "posted_at": posted[:10] if posted else "",
                "locations": " | ".join(group_locs[gid][:4]),
                "work_mode_hint": _extract_work_mode(rec),
                "shift_hint": _extract_shifts(desc),
                "yoe_hint": _extract_yoe_hint(f"{title}\n{desc}"),
                "url_yoe_hint": url_yoe,
                "pay_hint": _extract_pay_hint(desc),
                "desc_chars": str(len(desc)),
                "body_flags": ",".join(flags),
                "apply_url": url,
            }
        )
    return rows


def _md_cell(val: str) -> str:
    return val.replace("|", "\\|").replace("\n", " ")


def _write_markdown(rows: list[dict[str, str]], out) -> None:
    cols = [
        ("Grp", "dup_group"),
        ("Dup", "dup_count"),
        ("Company", "company"),
        ("Title", "title"),
        ("Posted", "posted_at"),
        ("Mode", "work_mode_hint"),
        ("Shift", "shift_hint"),
        ("YOE*", "yoe_hint"),
        ("Pay*", "pay_hint"),
        ("Desc", "desc_chars"),
        ("Flags", "body_flags"),
        ("Locations", "locations"),
        ("Apply", "apply_url"),
    ]
    out.write("| " + " | ".join(lbl for lbl, _ in cols) + " |\n")
    out.write("|" + "|".join("---" for _ in cols) + "|\n")
    for r in rows:
        cells = []
        for lbl, key in cols:
            val = r.get(key, "")
            if lbl == "Apply" and val:
                cells.append(f"[Apply]({val})")
            else:
                cells.append(_md_cell(val))
        out.write("| " + " | ".join(cells) + " |\n")
    out.write("\n*Hints are non-authoritative regex extractions for Stage 4 triage; always verify hard constraints in the full posting.*\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Emit compact non-authoritative triage hints and duplicate-JD clusters for run_batch.py JSONL output."
    )
    parser.add_argument("--input", default="-", help="JSONL file from run_batch.py (default: - for stdin)")
    parser.add_argument("--format", choices=("md", "csv", "jsonl"), default="md")
    parser.add_argument("--out", default="-", help="output path (default: - for stdout)")
    args = parser.parse_args()

    if args.input == "-":
        raw_lines = sys.stdin.read().splitlines()
    else:
        raw_lines = Path(args.input).read_text(encoding="utf-8").splitlines()

    records: list[dict] = []
    for line in raw_lines:
        ln = line.strip()
        if not ln:
            continue
        records.append(json.loads(ln))

    rows = summarize_records(records)

    out_path = Path(args.out) if args.out != "-" else None
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out = out_path.open("w", encoding="utf-8", newline="")
    else:
        out = sys.stdout
    try:
        if args.format == "md":
            _write_markdown(rows, out)
        elif args.format == "csv":
            writer = csv.DictWriter(out, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        else:
            for r in rows:
                out.write(json.dumps(r, ensure_ascii=False) + "\n")
    finally:
        if out is not sys.stdout:
            out.close()

    print(
        f"[summarize_jobs] input={len(records)} jobs, clustered={len(rows)} unique",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
