"""Offline unit tests for scripts/find_companies.py."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PACK_ROOT / "scripts" / "find_companies.py"
if str(PACK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "scripts"))

import find_companies  # noqa: E402


SAMPLE_ROWS = [
    {"platform": "greenhouse", "slug": "stripe", "company_name": "Stripe", "domain": ""},
    {"platform": "greenhouse", "slug": "stripes", "company_name": "stripes", "domain": ""},
    {"platform": "lever", "slug": "allstripes", "company_name": "", "domain": ""},
    {"platform": "bamboohr", "slug": "soundstripe", "company_name": "", "domain": ""},
    {"platform": "ashby", "slug": "openai", "company_name": "OpenAI", "domain": ""},
    {"platform": "ashby", "slug": "1password", "company_name": "1Password", "domain": ""},
    {"platform": "workday", "slug": "capitalone.wd1.c1", "company_name": "Capital One", "domain": ""},
    {"platform": "greenhouse", "slug": "capitalone", "company_name": "", "domain": ""},
]


class FindCompaniesTests(unittest.TestCase):
    def test_norm_and_space_punctuation_matching(self) -> None:
        self.assertEqual(find_companies._norm("Open AI"), "openai")
        self.assertEqual(find_companies._norm("1-Password!"), "1password")

        results, unmatched = find_companies._search_rows(
            SAMPLE_ROWS,
            ["Open AI", "1 Password", "Capital One"],
            exact=True,
        )
        self.assertEqual(unmatched, [])
        got = {(r["platform"], r["slug"]) for r in results}
        self.assertIn(("ashby", "openai"), got)
        self.assertIn(("ashby", "1password"), got)
        self.assertIn(("workday", "capitalone.wd1.c1"), got)
        self.assertIn(("greenhouse", "capitalone"), got)

    def test_exact_filters_substring_collisions(self) -> None:
        results, unmatched = find_companies._search_rows(SAMPLE_ROWS, ["stripe"], exact=True)
        self.assertEqual(unmatched, [])
        self.assertEqual([(r["platform"], r["slug"]) for r in results], [("greenhouse", "stripe")])

    def test_max_per_query_and_unmatched_tracking(self) -> None:
        results, unmatched = find_companies._search_rows(
            SAMPLE_ROWS,
            ["stripe", "NoSuchCompanyXYZ", "Open AI"],
            exact=False,
            max_per_query=2,
        )
        self.assertEqual(unmatched, ["NoSuchCompanyXYZ"])
        stripe_hits = [r for r in results if r["matched_query"] == "stripe"]
        openai_hits = [r for r in results if r["matched_query"] == "Open AI"]
        self.assertEqual(len(stripe_hits), 2)
        self.assertEqual(len(openai_hits), 1)

    def test_cli_names_file_sample_and_cross_cwd_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            wishlist = tmp / "wishlist.txt"
            wishlist.write_text("# comment\n\nOpen AI\nStripe\nMissingCorpXYZ\n", encoding="utf-8")
            out_jsonl = tmp / "targets.jsonl"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--names-file",
                    str(wishlist),
                    "--exact",
                    "--format",
                    "jsonl",
                    "--out",
                    str(out_jsonl),
                ],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("unmatched (1): MissingCorpXYZ", proc.stderr)
            lines = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines()]
            slugs = {(r["platform"], r["slug"]) for r in lines}
            self.assertIn(("ashby", "openai"), slugs)
            self.assertIn(("greenhouse", "stripe"), slugs)
            self.assertNotIn(("bamboohr", "soundstripe"), slugs)

            # Reproducible seeded sample across a real platform CSV
            sample_a = subprocess.run(
                [sys.executable, str(SCRIPT), "--platform", "workable", "--sample", "5", "--seed", "42", "--format", "csv"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=True,
            )
            sample_b = subprocess.run(
                [sys.executable, str(SCRIPT), "--platform", "workable", "--sample", "5", "--seed", "42", "--format", "csv"],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(sample_a.stdout, sample_b.stdout)
            rows = list(csv.DictReader(sample_a.stdout.splitlines()))
            self.assertEqual(len(rows), 5)

    def test_domain_search_and_description_filter(self) -> None:
        domain_rows = [
            {"platform": "greenhouse", "slug": "razorpay", "company_name": "Razorpay", "domain": "razorpay.com"},
            {"platform": "rippling", "slug": "razorpay", "company_name": "Razorpay", "domain": "razorpay.com"},
            {"platform": "keka", "slug": "acmeindia", "company_name": "Acme India", "domain": "acme.in"},
            {"platform": "gem", "slug": "gemco", "company_name": "GemCo", "domain": "gemco.io"},
        ]
        # Domain query matches exact domain even without company name match
        res, unmatched = find_companies._search_rows(domain_rows, ["acme.in"], exact=True)
        self.assertEqual(unmatched, [])
        self.assertEqual([(r["platform"], r["slug"]) for r in res], [("keka", "acmeindia")])

        # --has-descriptions excludes rippling and gem
        filtered = find_companies._filter_rows(
            domain_rows,
            signals={},
            has_descriptions=True,
            domain_filters=[".in", "razorpay.com"],
        )
        self.assertEqual(
            {(r["platform"], r["slug"]) for r in filtered},
            {("greenhouse", "razorpay"), ("keka", "acmeindia")},
        )

    def test_signals_filtering_and_cli_with_signals(self) -> None:
        rows = [
            {"platform": "greenhouse", "slug": "stripe", "company_name": "Stripe", "domain": "stripe.com"},
            {"platform": "keka", "slug": "keka", "company_name": "Keka", "domain": "keka.com"},
            {"platform": "lever", "slug": "emptyco", "company_name": "EmptyCo", "domain": "empty.co"},
        ]
        signals = {
            ("greenhouse", "stripe"): {
                "open_jobs": "45",
                "hiring_countries": "US|IN|GB",
                "has_remote": "true",
                "departments": "Engineering|Data",
            },
            ("keka", "keka"): {
                "open_jobs": "12",
                "hiring_countries": "IN",
                "has_remote": "false",
                "departments": "Engineering|QA",
            },
            ("lever", "emptyco"): {
                "open_jobs": "0",
                "hiring_countries": "",
                "has_remote": "false",
                "departments": "",
            },
        }
        kept = find_companies._filter_rows(
            rows,
            signals=signals,
            country_filters=["IN"],
            min_jobs=1,
            has_remote=True,
            dept_filters=["data"],
            max_countries=3,
        )
        self.assertEqual([(r["platform"], r["slug"]) for r in kept], [("greenhouse", "stripe")])
        self.assertEqual(kept[0]["open_jobs"], "45")
        self.assertEqual(
            [r["slug"] for r in find_companies._filter_rows(rows, signals=signals, country_filters=["IN"], max_countries=1)],
            ["keka"],
        )
        self.assertEqual(
            find_companies._filter_rows(rows, signals=signals, country_filters=["IN"], has_remote=True, max_countries=2),
            [],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sig_csv = tmp / "signals.csv"
            sig_csv.write_text(
                "platform,slug,open_jobs,hiring_countries,has_remote,departments,last_checked\n"
                "greenhouse,stripe,25,US|IN,true,Engineering,2026-12-14\n"
                "greenhouse,airbnb,0,US,false,Engineering,2026-12-14\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--signals",
                    str(sig_csv),
                    "--country",
                    "IN",
                    "--min-jobs",
                    "1",
                    "--has-descriptions",
                    "--with-signals",
                    "--format",
                    "csv",
                ],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_rows = list(csv.DictReader(proc.stdout.splitlines()))
            self.assertEqual(len(out_rows), 1)
            self.assertEqual(out_rows[0]["slug"], "stripe")
            self.assertEqual(out_rows[0]["hiring_countries"], "US|IN")

    def test_filtered_out_reported_separately_and_paas_domain_ignored(self) -> None:
        rows = [
            {"platform": "greenhouse", "slug": "voy", "company_name": "Voy", "domain": "voy-careers-cms.vercel.app"},
        ]
        res, unmatched = find_companies._search_rows(rows, ["vercel"])
        self.assertEqual(res, [])
        self.assertEqual(unmatched, ["vercel"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sig_csv = tmp / "signals.csv"
            sig_csv.write_text(
                "platform,slug,open_jobs,hiring_countries,has_remote,departments,last_checked\n"
                "greenhouse,stripe,25,US|IN|GB|DE|FR,true,Engineering,2026-12-14\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--signals", str(sig_csv),
                    "--query", "stripe",
                    "--query", "NoSuchCompanyZZZ",
                    "--country", "IN",
                    "--max-countries", "2",
                    "--exact",
                ],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("filtered out by active flags (1): stripe", proc.stderr)
            self.assertIn("unmatched (1): NoSuchCompanyZZZ", proc.stderr)

    def test_max_open_jobs_exclude_agencies_and_per_platform_cap(self) -> None:
        rows = [
            {"platform": "smartrecruiters", "slug": "adeeba", "company_name": "Adeeba Staffing", "domain": ""},
            {"platform": "smartrecruiters", "slug": "sr1", "company_name": "Alpha Corp", "domain": ""},
            {"platform": "smartrecruiters", "slug": "sr2", "company_name": "Beta Corp", "domain": ""},
            {"platform": "greenhouse", "slug": "gh1", "company_name": "Gamma", "domain": ""},
        ]
        sigs = {
            ("smartrecruiters", "adeeba"): {"open_jobs": "23736", "hiring_countries": "IN", "has_remote": "false", "departments": ""},
            ("smartrecruiters", "sr1"): {"open_jobs": "50", "hiring_countries": "IN", "has_remote": "false", "departments": ""},
            ("smartrecruiters", "sr2"): {"open_jobs": "40", "hiring_countries": "IN", "has_remote": "false", "departments": ""},
            ("greenhouse", "gh1"): {"open_jobs": "30", "hiring_countries": "IN", "has_remote": "false", "departments": ""},
        }
        kept = find_companies._filter_rows(rows, sigs, max_open_jobs=1000, exclude_agencies=True)
        self.assertEqual([r["slug"] for r in kept], ["sr1", "sr2", "gh1"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sig_csv = tmp / "signals.csv"
            sig_csv.write_text(
                "platform,slug,open_jobs,hiring_countries,has_remote,departments,last_checked\n"
                "smartrecruiters,AdeebaEServicesPvtLtd,23736,IN,false,,2026-12-15\n"
                "smartrecruiters,BoschGroup,500,IN,false,,2026-12-15\n"
                "smartrecruiters,Sutherland,400,IN,false,,2026-12-15\n"
                "greenhouse,razorpaysoftwareprivatelimited,25,IN,false,,2026-12-15\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--signals", str(sig_csv),
                    "--country", "IN",
                    "--max-open-jobs", "1000",
                    "--per-platform-cap", "1",
                    "--format", "csv",
                ],
                cwd="/tmp",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_rows = list(csv.DictReader(proc.stdout.splitlines()))
            self.assertEqual(len(out_rows), 2)
            self.assertEqual({r["platform"] for r in out_rows}, {"smartrecruiters", "greenhouse"})
            self.assertNotIn("AdeebaEServicesPvtLtd", {r["slug"] for r in out_rows})


if __name__ == "__main__":
    unittest.main()
