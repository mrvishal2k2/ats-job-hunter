"""Offline tests for source/signals.py and tools/enrich_boards.py."""
from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))
if str(PACK_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "tools"))

import enrich_boards  # noqa: E402
from source import signals  # noqa: E402
from source.schema import Job  # noqa: E402


class SignalsTests(unittest.TestCase):
    def test_normalize_domain_handles_career_subdomains_and_ats_hosts(self) -> None:
        self.assertEqual(signals.normalize_domain("https://www.stripe.com/jobs/1"), "stripe.com")
        self.assertEqual(signals.normalize_domain("https://careers.razorpay.com/apply"), "razorpay.com")
        self.assertEqual(signals.normalize_domain("https://careers.acme.co.uk/jobs"), "acme.co.uk")
        self.assertEqual(signals.normalize_domain("https://jobs.co.uk/"), "jobs.co.uk")
        self.assertEqual(signals.normalize_domain("https://job-boards.greenhouse.io/stripe/jobs/1"), "")
        self.assertEqual(signals.normalize_domain("https://jobs.lever.co/cred/123"), "")

    def test_extract_domain_from_jobs_and_html(self) -> None:
        jobs = [
            Job(platform="greenhouse", company_slug="acme", company_name="Acme", job_id="1", title="SWE", apply_url="https://boards.greenhouse.io/acme/jobs/1"),
            Job(platform="greenhouse", company_slug="acme", company_name="Acme", job_id="2", title="SWE", apply_url="https://careers.acme.io/openings/2"),
        ]
        self.assertEqual(signals.extract_domain_from_jobs(jobs), "acme.io")
        html_doc = '<a href="https://jobs.lever.co/acme">Jobs</a><a href="https://www.acme.io/about">Home</a>'
        self.assertEqual(signals.extract_domain_from_html(html_doc), "acme.io")

    def test_infer_countries_handles_ambiguities(self) -> None:
        self.assertEqual(signals.infer_countries(["Bengaluru, India"]), ["IN"])
        self.assertEqual(signals.infer_countries(["Remote - Indiana"]), ["US"])
        self.assertEqual(signals.infer_countries(["Indianapolis, IN"]), ["US"])
        self.assertEqual(signals.infer_countries(["San Francisco, CA / Bengaluru, India"]), ["IN", "US"])
        self.assertEqual(signals.infer_countries(["London, UK"]), ["GB"])
        self.assertEqual(signals.infer_countries(["London, ON, Canada"]), ["CA"])
        self.assertEqual(signals.infer_countries(["Paris, TX"]), ["US"])
        self.assertEqual(signals.infer_countries(["Berlin, Deutschland"]), ["DE"])
        self.assertEqual(signals.infer_countries(["IND"]), ["IN"])
        self.assertEqual(signals.infer_countries(["Delhi NCR, IND"]), ["IN"])
        self.assertEqual(signals.infer_countries(["Brazil - Indiana, Brazil, IN, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Peru - NY, Peru, NY, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Delhi - NY, New Delhi, NY, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Dublin - Ohio, Dublin, OH, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Manchester - NH, Manchester, NH, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Birmingham - AL, Birmingham, AL, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Melbourne - FL, Melbourne, FL, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["Vancouver - WA, Vancouver, WA, US"]), ["US"])
        self.assertEqual(signals.infer_countries(["San Francisco, CA / Bengaluru, India"]), ["IN", "US"])
        self.assertEqual(signals.normalize_domain("https://voy-careers-cms.vercel.app/jobs"), "")
        self.assertEqual(signals.normalize_domain("https://static.zohocdn.com/recruit/app.js"), "")
        self.assertEqual(signals.normalize_domain("https://recruiting.ultipro.ca/ABC/JobBoard/1"), "")
        self.assertEqual(signals.normalize_domain("https://widget-dot-refer-io.appspot.com/"), "")


class EnrichBoardsTests(unittest.TestCase):
    def test_summarize_board_jobs(self) -> None:
        jobs = [
            Job(
                platform="greenhouse",
                company_slug="acme",
                company_name="Acme Corp",
                job_id="1",
                title="Associate Engineer",
                department="Engineering",
                locations=["Bengaluru, India"],
                is_remote=False,
                apply_url="https://careers.acme.in/jobs/1",
            ),
            Job(
                platform="greenhouse",
                company_slug="acme",
                company_name="Acme Corp",
                job_id="2",
                title="Remote Data Analyst",
                department="Data",
                locations=["San Francisco, CA", "Remote - US"],
                is_remote=True,
                apply_url="https://boards.greenhouse.io/acme/jobs/2",
            ),
        ]
        sig, cname, domain = enrich_boards.summarize_board_jobs("greenhouse", "acme", jobs, "2026-12-14")
        self.assertEqual(cname, "Acme Corp")
        self.assertEqual(domain, "acme.in")
        self.assertEqual(sig["open_jobs"], "2")
        self.assertEqual(sig["hiring_countries"], "IN|US")
        self.assertEqual(sig["has_remote"], "true")
        self.assertEqual(sig["departments"], "Engineering|Data")

    def test_enrich_platform_backfills_and_respects_refresh_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            ats_dir = tmp / "ats"
            ats_dir.mkdir()
            csv_path = ats_dir / "greenhouse.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=enrich_boards.ATS_FIELDS, lineterminator="\n")
                writer.writeheader()
                writer.writerows(
                    [
                        {"platform": "greenhouse", "slug": "acme", "company_name": "", "domain": ""},
                        {"platform": "greenhouse", "slug": "freshco", "company_name": "FreshCo", "domain": "fresh.co"},
                        {"platform": "greenhouse", "slug": "deadco", "company_name": "DeadCo", "domain": ""},
                    ]
                )

            today_iso = datetime.now(timezone.utc).date().isoformat()
            signals_map = {
                ("greenhouse", "freshco"): {
                    "platform": "greenhouse",
                    "slug": "freshco",
                    "open_jobs": "10",
                    "hiring_countries": "US",
                    "has_remote": "false",
                    "departments": "Engineering",
                    "last_checked": today_iso,
                }
            }

            def fake_fetcher(slug: str, session, fetch_details: bool = False):
                if slug == "acme":
                    return [
                        Job(
                            platform="greenhouse",
                            company_slug="acme",
                            company_name="Acme India",
                            job_id="1",
                            title="Backend Engineer",
                            department="Engineering",
                            locations=["Pune, India"],
                            apply_url="https://acme.in/careers/1",
                        )
                    ]
                if slug == "deadco":
                    return None
                raise AssertionError(f"unexpected fetch for {slug}")

            with patch.object(enrich_boards, "ATS_DIR", ats_dir), patch.dict(
                enrich_boards.run_batch.FETCHERS, {"greenhouse": fake_fetcher}
            ):
                stats = enrich_boards.enrich_platform(
                    "greenhouse",
                    signals_map,
                    workers=1,
                    per_host=1,
                    refresh_days=7,
                    update_ats=True,
                )

            self.assertEqual(stats["skipped_fresh"], 1)
            self.assertEqual(stats["ok"], 1)
            self.assertEqual(stats["miss"], 1)
            self.assertEqual(stats["names_filled"], 1)
            self.assertEqual(stats["domains_filled"], 1)

            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            # Never deletes boards, even when probe returns miss.
            self.assertEqual([r["slug"] for r in rows], ["acme", "freshco", "deadco"])
            self.assertEqual(rows[0]["company_name"], "Acme India")
            self.assertEqual(rows[0]["domain"], "acme.in")

            sig_path = tmp / "board_signals.csv"
            enrich_boards.write_signals(sig_path, signals_map)
            loaded = enrich_boards.load_signals(sig_path)
            self.assertEqual(loaded[("greenhouse", "acme")]["hiring_countries"], "IN")
            self.assertEqual(loaded[("greenhouse", "freshco")]["open_jobs"], "10")

    def test_summarize_workday_page0_facets_and_fallback(self) -> None:
        payload = {
            "total": 450,
            "jobPostings": [{"title": "SWE", "locationsText": "Bengaluru"}],
            "facets": [
                {
                    "facetParameter": "jobFamilyGroup",
                    "values": [
                        {"descriptor": "Engineering", "count": 300},
                        {"descriptor": "Sales", "count": 150},
                    ],
                },
                {
                    "facetParameter": "locationMainGroup",
                    "values": [
                        {
                            "facetParameter": "locationHierarchy2",
                            "values": [{"descriptor": "Remote", "count": 40}],
                        },
                        {
                            "facetParameter": "locationHierarchy1",
                            "values": [
                                {"descriptor": "India", "count": 120},
                                {"descriptor": "United States", "count": 300},
                            ],
                        },
                    ],
                },
            ],
        }
        parsed = enrich_boards._summarize_workday_page0("acme.wd5.External", payload, "2026-12-15")
        self.assertIsNotNone(parsed)
        sig, cname, domain = parsed
        self.assertEqual(cname, "acme")
        self.assertEqual(domain, "")
        self.assertEqual(sig["open_jobs"], "450")
        self.assertEqual(sig["hiring_countries"], "IN|US")
        self.assertEqual(sig["has_remote"], "true")
        self.assertEqual(sig["departments"], "Engineering|Sales")

        # Multi-page payload without location facets/strings falls back to None.
        no_loc = {"total": 100, "jobPostings": [{"title": "SWE"}], "facets": []}
        self.assertIsNone(enrich_boards._summarize_workday_page0("acme.wd5.External", no_loc, "2026-12-15"))


if __name__ == "__main__":
    unittest.main()
