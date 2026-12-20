"""Offline unit tests for scripts/run_batch.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))
if str(PACK_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PACK_ROOT / "scripts"))

import run_batch  # noqa: E402
from source.schema import Job  # noqa: E402


def _make_job(
    *,
    platform: str = "greenhouse",
    company_slug: str = "acme",
    job_id: str = "1",
    title: str = "Backend Engineer",
    locations: list[str] | None = None,
    is_remote: bool = False,
    posted_at: str | None = None,
    description: str | None = None,
    apply_url: str = "https://example.com/job/1",
) -> Job:
    return Job(
        platform=platform,
        company_slug=company_slug,
        company_name="Acme",
        job_id=job_id,
        title=title,
        locations=locations or [],
        is_remote=is_remote,
        apply_url=apply_url,
        posted_at=posted_at,
        description=description,
    )


class RunBatchTests(unittest.TestCase):
    def test_strict_location_and_exclude_location(self) -> None:
        today = date.today()
        recent = today.isoformat()
        blr = _make_job(job_id="1", locations=["Bangalore, India"], is_remote=False, posted_at=recent)
        ind_rem = _make_job(job_id="2", locations=["Remote - India"], is_remote=True, posted_at=recent)
        us_rem = _make_job(job_id="3", locations=["Remote - US"], is_remote=True, posted_at=recent)
        jp_rem = _make_job(job_id="4", locations=["Tokyo, Japan"], is_remote=True, posted_at=recent)

        loc_pats = run_batch._parse_patterns(["bangalore,bengaluru,india"])
        excl_us = run_batch._parse_patterns([r"\bus\b,tokyo"])

        # Strict by default: include_remote=False must drop Remote - US and Tokyo remote
        kept_strict = [
            j.job_id
            for j in (blr, ind_rem, us_rem, jp_rem)
            if run_batch._passes_filters(
                j, [], [], loc_pats, [], include_remote=False, remote_only=False,
                max_age_days=30, drop_undated=False, today_utc=today,
            )
        ]
        self.assertEqual(kept_strict, ["1", "2"])

        # Opt-in include_remote=True admits global remote unless blocked by --exclude-location
        kept_opt_in = [
            j.job_id
            for j in (blr, ind_rem, us_rem, jp_rem)
            if run_batch._passes_filters(
                j, [], [], loc_pats, excl_us, include_remote=True, remote_only=False,
                max_age_days=30, drop_undated=False, today_utc=today,
            )
        ]
        self.assertEqual(kept_opt_in, ["1", "2"])

    def test_plain_text_preserves_angle_brackets_and_cleans_html(self) -> None:
        html_desc = "<div class='intro'><p>Build <strong>Java &amp; Spring</strong> APIs.</p></div>"
        plain_math = "Optimize <vector> kernels when latency < 5 ms.\n\nKeep clean spacing."

        self.assertEqual(run_batch._clean_description(html_desc), "Build Java & Spring APIs.")
        self.assertEqual(
            run_batch._clean_description(plain_math),
            "Optimize <vector> kernels when latency < 5 ms.\nKeep clean spacing.",
        )

    def test_end_to_end_workday_post_hydration_age_desc_filter_and_seen_ledger(self) -> None:
        recent = (date.today() - timedelta(days=3)).isoformat()
        stale = "2020-01-15"

        wd_fresh = _make_job(
            platform="workday",
            company_slug="acmewd",
            job_id="/job/Fresh-Java",
            title="Software Engineer",
            locations=["Bengaluru, India"],
            posted_at=None,
            description=None,
        )
        wd_stale = _make_job(
            platform="workday",
            company_slug="acmewd",
            job_id="/job/Old-Java",
            title="Software Engineer",
            locations=["Bengaluru, India"],
            posted_at=None,
            description=None,
        )
        gh_wrong_stack = _make_job(
            platform="greenhouse",
            company_slug="acmegh",
            job_id="100",
            title="Analytics Engineer",
            locations=["Bangalore, India"],
            posted_at=recent,
            description="<p>SQL and dbt warehouse modeling only.</p>",
        )
        gh_right_stack = _make_job(
            platform="greenhouse",
            company_slug="acmegh",
            job_id="101",
            title="Backend Software Engineer",
            locations=["Bangalore, India"],
            posted_at=recent,
            description="<p>Java, Spring Boot &amp; microservices (1-3 years).</p>",
        )

        def fake_wd_fetch(slug, session, fetch_details=False, with_descriptions=False):
            return [wd_fresh, wd_stale]

        def fake_gh_fetch(slug, session, fetch_details=False, with_descriptions=False):
            return [gh_wrong_stack, gh_right_stack]

        def fake_wd_detail(slug, ext_path, session):
            if ext_path == "/job/Fresh-Java":
                return "<p>Java Spring Boot backend role.</p>", recent, ["Bangalore, India"]
            return "<p>Java Spring Boot legacy role.</p>", stale, ["Bangalore, India"]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            out_path = tmp / "out.jsonl"
            seen_path = tmp / "seen.jsonl"
            targets_path = tmp / "targets.csv"
            targets_path.write_text(
                "platform,slug\nworkday,acmewd.wd1.ext\ngreenhouse,acmegh\ngreenhouse,missingboard\n",
                encoding="utf-8",
            )

            def fake_missing_or_gh(slug, session, fetch_details=False, with_descriptions=False):
                if slug == "missingboard":
                    return None
                return fake_gh_fetch(slug, session, fetch_details, with_descriptions)

            fake_fetchers = {
                **run_batch.FETCHERS,
                "workday": fake_wd_fetch,
                "greenhouse": fake_missing_or_gh,
            }

            argv = [
                "run_batch.py",
                "--targets", str(targets_path),
                "--location", "bangalore,bengaluru",
                "--max-age-days", "30",
                "--include-desc", "java,spring",
                "--exclude-desc", "legacy",
                "--hydrate-details",
                "--seen-file", str(seen_path),
                "--update-seen",
                "--out", str(out_path),
            ]
            with (
                mock.patch.dict(run_batch.FETCHERS, fake_fetchers),
                mock.patch.object(run_batch.fetchers, "workday_job_detail_full", side_effect=fake_wd_detail),
                mock.patch.object(run_batch.fetchers, "_detail_sleep", return_value=None),
                mock.patch.object(sys, "argv", argv),
            ):
                rc = run_batch.main()

            self.assertEqual(rc, 0)
            emitted = [json.loads(ln) for ln in out_path.read_text(encoding="utf-8").splitlines()]
            # wd_stale dropped after startDate hydration; gh_wrong_stack dropped by --include-desc
            self.assertEqual([(r["platform"], r["job_id"]) for r in emitted], [
                ("workday", "/job/Fresh-Java"),
                ("greenhouse", "101"),
            ])
            # HTML tags cleaned to plain text
            for r in emitted:
                self.assertNotIn("<p>", r["description"])
            self.assertIn("Java, Spring Boot & microservices", emitted[1]["description"])

            # Verify seen ledger schema & repeat run deduplication
            seen_records = [json.loads(ln) for ln in seen_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(seen_records), 2)
            self.assertEqual(set(seen_records[0].keys()), {"platform", "company_slug", "job_id"})

            out_repeat = tmp / "out_repeat.jsonl"
            argv_repeat = [
                "run_batch.py",
                "--targets", str(targets_path),
                "--location", "bangalore,bengaluru",
                "--max-age-days", "30",
                "--seen-file", str(seen_path),
                "--out", str(out_repeat),
            ]
            # Recreate fresh Job objects without descriptions to simulate second scrape
            wd_fresh_2 = _make_job(
                platform="workday", company_slug="acmewd", job_id="/job/Fresh-Java",
                title="Software Engineer", locations=["Bengaluru, India"], posted_at=None,
            )
            gh_right_2 = _make_job(
                platform="greenhouse", company_slug="acmegh", job_id="101",
                title="Backend Software Engineer", locations=["Bangalore, India"], posted_at=recent,
            )
            with (
                mock.patch.dict(run_batch.FETCHERS, {
                    **run_batch.FETCHERS,
                    "workday": lambda *a, **kw: [wd_fresh_2],
                    "greenhouse": lambda *a, **kw: [gh_right_2],
                }),
                mock.patch.object(sys, "argv", argv_repeat),
            ):
                rc2 = run_batch.main()
            self.assertEqual(rc2, 0)
            self.assertEqual(out_repeat.read_text(encoding="utf-8"), "")

    def test_parse_patterns_preserves_commas_inside_regex_groups(self) -> None:
        pats = run_batch._parse_patterns([r"senior[-–,]?engineer,staff\s*\d{1,2},(foo,bar)"])
        self.assertEqual(len(pats), 3)
        self.assertTrue(pats[0].search("Senior-Engineer"))
        self.assertTrue(pats[0].search("Senior,Engineer"))
        self.assertTrue(pats[1].search("Staff 2"))
        self.assertTrue(pats[2].search("foo,bar"))

    def test_manatal_inline_desc_company_backfill_loc_dedupe_and_keep_missing_desc(self) -> None:
        recent = date.today().isoformat()
        seen_with_desc: dict[str, bool] = {}

        def fake_manatal(slug, session, fetch_details=False, with_descriptions=False):
            seen_with_desc["manatal"] = with_descriptions
            return [
                Job(
                    platform="manatal",
                    company_slug=slug,
                    company_name=None,
                    job_id="m1",
                    title="Junior\xa0Java Developer",
                    locations=["Hyderabad", "Hyderabad"],
                    is_remote=False,
                    posted_at=recent,
                    description="<p>Java Spring Boot role</p>" if with_descriptions else None,
                    apply_url="https://www.careers-page.com/acme/job/m1",
                )
            ]

        def fake_rippling(slug, session, fetch_details=False, with_descriptions=False):
            return [
                Job(
                    platform="rippling",
                    company_slug=slug,
                    company_name=None,
                    job_id="r1",
                    title="Software Engineer",
                    locations=["Bengaluru"],
                    is_remote=False,
                    posted_at=recent,
                    description=None,
                    apply_url="https://ats.rippling.com/acme/jobs/r1",
                )
            ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            targets = tmp / "targets.csv"
            targets.write_text(
                "platform,slug,company_name\nmanatal,acme,Acme Manatal\nrippling,acme,Acme Rippling\n",
                encoding="utf-8",
            )
            out_path = tmp / "out.jsonl"
            argv = [
                "run_batch.py",
                "--targets", str(targets),
                "--include-desc", "java",
                "--keep-missing-desc",
                "--hydrate-details",
                "--out", str(out_path),
            ]
            with (
                mock.patch.dict(run_batch.FETCHERS, {**run_batch.FETCHERS, "manatal": fake_manatal, "rippling": fake_rippling}),
                mock.patch.object(sys, "argv", argv),
            ):
                rc = run_batch.main()

            self.assertEqual(rc, 0)
            self.assertTrue(seen_with_desc.get("manatal"))
            rows = [json.loads(ln) for ln in out_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            m_row = next(r for r in rows if r["platform"] == "manatal")
            r_row = next(r for r in rows if r["platform"] == "rippling")
            self.assertEqual(m_row["company_name"], "Acme Manatal")
            self.assertEqual(m_row["title"], "Junior Java Developer")
            self.assertEqual(m_row["locations"], ["Hyderabad"])
            self.assertEqual(m_row["description"], "Java Spring Boot role")
            self.assertEqual(r_row["company_name"], "Acme Rippling")


if __name__ == "__main__":
    unittest.main()
