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


if __name__ == "__main__":
    unittest.main()
