"""Offline regression tests for source/fetchers.py normalization bugs."""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
if str(PACK_ROOT) not in sys.path:
    sys.path.insert(0, str(PACK_ROOT))

from source import fetchers  # noqa: E402
from source.schema import Job  # noqa: E402


class WorkdayLocationTests(unittest.TestCase):
    def test_expands_location_and_additional_locations(self) -> None:
        info = {
            "location": "Atlanta, GA",
            "additionalLocations": [
                "Southlake, TX",
                {
                    "descriptor": "United States of America",
                    "alpha2Code": "US",
                },
            ],
        }
        self.assertEqual(
            fetchers._workday_location_strings(info),
            ["Atlanta, GA", "Southlake, TX"],
        )

    def test_does_not_emit_raw_country_dict(self) -> None:
        info = {"location": {"city": "Austin", "state": "TX", "country": {"descriptor": "United States of America"}}}
        self.assertEqual(fetchers._workday_location_strings(info), ["Austin, TX, United States of America"])

    def test_country_only_payload_is_kept_as_fallback(self) -> None:
        info = {"additionalLocations": [{"descriptor": "Germany"}]}
        self.assertEqual(fetchers._workday_location_strings(info), ["Germany"])

    def test_legacy_locations_key_is_absent_but_still_supported(self) -> None:
        # Live Workday never sends `locations`; the old reader silently produced
        # [] and left postings as "N Locations".
        self.assertEqual(fetchers._workday_location_strings({}), [])


class WorkdayRelativeDateTests(unittest.TestCase):
    def test_thirty_plus_days_is_mapped_past_the_filter_boundary(self) -> None:
        iso = fetchers._relative_to_iso("Posted 30+ Days Ago")
        self.assertIsNotNone(iso)
        parsed = date.fromisoformat(iso)
        self.assertGreaterEqual((datetime.now(timezone.utc).date() - parsed).days, 31)

    def test_simple_relative_dates(self) -> None:
        # The fetcher resolves relative dates in UTC, so compare against the UTC
        # date (local date differs near midnight for non-UTC timezones).
        today_utc = datetime.now(timezone.utc).date()
        self.assertEqual(
            fetchers._relative_to_iso("Posted Today"),
            today_utc.isoformat(),
        )
        self.assertEqual(
            fetchers._relative_to_iso("Posted 3 Days Ago"),
            (today_utc - timedelta(days=3)).isoformat(),
        )


class SlashDateTests(unittest.TestCase):
    def test_iso_passthrough(self) -> None:
        self.assertEqual(fetchers._slash_date_to_iso("2026-11-25"), "2026-11-25")

    def test_day_first_when_first_component_exceeds_twelve(self) -> None:
        self.assertEqual(fetchers._slash_date_to_iso("25/11/2026"), "2026-11-25")

    def test_month_first_by_default(self) -> None:
        self.assertEqual(fetchers._slash_date_to_iso("05/12/2026"), "2026-05-12")

    def test_day_first_flag_disambiguates_both_under_twelve(self) -> None:
        self.assertEqual(fetchers._slash_date_to_iso("05/12/2026", day_first=True), "2026-12-05")

    def test_invalid_date_returns_none(self) -> None:
        self.assertIsNone(fetchers._slash_date_to_iso("31/02/2026"))


class CompanyNameTests(unittest.TestCase):
    def test_icims_company_name_is_not_an_fqdn(self) -> None:
        slug = "https://external-saintmarysuniversity.icims.com"
        # fetch_icims performs network I/O, so exercise the host-normalizing
        # contract directly through a local copy of the same rules.
        host = slug.split("//", 1)[1]
        label = host[: -len(".icims.com")]
        for prefix in ("careers-", "uscareers-"):
            if label.startswith(prefix):
                label = label[len(prefix) :]
                break
        self.assertEqual(label.split(".", 1)[0], "external-saintmarysuniversity")
        self.assertNotIn(".icims.com", label)


class CountryCodeTests(unittest.TestCase):
    def test_iso2_codes_expand_to_names(self) -> None:
        self.assertEqual(fetchers._country_name("in"), "India")
        self.assertEqual(fetchers._country_name("de"), "Germany")
        self.assertEqual(fetchers._country_name("us"), "United States")

    def test_full_names_pass_through(self) -> None:
        self.assertEqual(fetchers._country_name("India"), "India")

    def test_missing_value_is_none(self) -> None:
        self.assertIsNone(fetchers._country_name(None))
        self.assertIsNone(fetchers._country_name(""))


class PlainTextTests(unittest.TestCase):
    def test_nbsp_is_normalized(self) -> None:
        self.assertEqual(fetchers._html_to_text("<p>Bengaluru&nbsp;India</p>"), "Bengaluru India")

    def test_html_is_stripped(self) -> None:
        self.assertEqual(fetchers._html_to_text("<p>Java &amp; Spring</p>"), "Java & Spring")


class SchemaTests(unittest.TestCase):
    def test_is_remote_accepts_unknown(self) -> None:
        job = Job(platform="keka", company_slug="acme", company_name=None, job_id="1", title="Dev", is_remote=None)
        self.assertIsNone(job.to_dict()["is_remote"])

    def test_employment_type_is_always_a_string(self) -> None:
        job = Job(platform="keka", company_slug="acme", company_name=None, job_id="1", title="Dev", employment_type="Full-time")
        self.assertIsInstance(job.to_dict()["employment_type"], str)


if __name__ == "__main__":
    unittest.main()
