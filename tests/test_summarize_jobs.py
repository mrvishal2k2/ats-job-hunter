"""Offline unit tests for scripts/summarize_jobs.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "scripts"))

import summarize_jobs  # noqa: E402


class SummarizeJobsTests(unittest.TestCase):
    def test_yoe_pay_work_mode_flags_and_dedupe(self) -> None:
        records = [
            {
                "platform": "workday",
                "company_slug": "acme.wd1.ext",
                "company_name": "Acme",
                "job_id": "J1",
                "title": "Software Engineer - AI",
                "locations": ["Pune, India"],
                "is_remote": False,
                "posted_at": "2026-12-10",
                "apply_url": "https://acme.wd1.myworkdayjobs.com/ext/job/3-6-Yrs-Dev_J1",
                "description": (
                    "For 45 years of sustainable growth we built platforms.\n"
                    "We raised $30 million from investors.\n"
                    "Assistant Vice President Expectations\n"
                    "Minimum 3-5 years of experience with Java & Spring.\n"
                    "Compensation: INR 18-24 LPA\n"
                    "#LI-Hybrid\n"
                    "Requires rotational shifts.\n"
                ),
            },
            {
                "platform": "workday",
                "company_slug": "acme.wd1.ext",
                "company_name": "Acme",
                "job_id": "J2",
                "title": "Software Engineer - AI",
                "locations": ["Bengaluru, India"],
                "is_remote": False,
                "posted_at": "2026-12-10",
                "apply_url": "https://acme.wd1.myworkdayjobs.com/ext/job/3-6-Yrs-Dev_J2",
                "description": (
                    "For 45 years of sustainable growth we built platforms.\n"
                    "We raised $30 million from investors.\n"
                    "Assistant Vice President Expectations\n"
                    "Minimum 3-5 years of experience with Java & Spring.\n"
                    "Compensation: INR 18-24 LPA\n"
                    "#LI-Hybrid\n"
                    "Requires rotational shifts.\n"
                ),
            },
            {
                "platform": "rippling",
                "company_slug": "beta",
                "company_name": "Beta",
                "job_id": "R1",
                "title": "Associate",
                "locations": ["Remote - India"],
                "is_remote": True,
                "posted_at": None,
                "apply_url": "https://ats.rippling.com/beta/jobs/R1",
                "description": None,
            },
        ]

        rows = summarize_jobs.summarize_records(records)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["dup_count"], "2")
        self.assertEqual(first["locations"], "Pune, India | Bengaluru, India")
        self.assertEqual(first["work_mode_hint"], "hybrid")
        self.assertEqual(first["shift_hint"], "rotational")
        self.assertEqual(first["yoe_hint"], "3-5")
        self.assertEqual(first["url_yoe_hint"], "3-6-Yrs")
        self.assertIn("18-24 LPA", first["pay_hint"])
        self.assertNotIn("30 million", first["pay_hint"])
        self.assertIn("AVP", first["body_flags"])
        self.assertIn("URL_YOE_HINT", first["body_flags"])

        second = rows[1]
        self.assertEqual(second["work_mode_hint"], "remote")
        self.assertIn("NO_DESC", second["body_flags"])
        self.assertIn("UNDATED", second["body_flags"])

    def test_cli_markdown_and_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            inp = tmp / "jobs.jsonl"
            out = tmp / "out.md"
            inp.write_text(
                json.dumps(
                    {
                        "platform": "keka",
                        "company_slug": "demo",
                        "company_name": "Demo",
                        "job_id": "1",
                        "title": "Backend Dev",
                        "locations": ["Hyderabad"],
                        "is_remote": False,
                        "posted_at": "2026-12-18",
                        "apply_url": "https://demo.keka.com/careers/jobdetails/1",
                        "description": "No Provident Fund or UAN account. 2026 batch graduates.",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with tempfile.TemporaryDirectory():
                old_argv = sys.argv
                try:
                    sys.argv = ["summarize_jobs.py", "--input", str(inp), "--out", str(out)]
                    rc = summarize_jobs.main()
                finally:
                    sys.argv = old_argv
            self.assertEqual(rc, 0)
            md = out.read_text(encoding="utf-8")
            self.assertIn("NO_PF_UAN", md)
            self.assertIn("BATCH_YEAR", md)
            self.assertIn("[Apply](https://demo.keka.com/careers/jobdetails/1)", md)


if __name__ == "__main__":
    unittest.main()
