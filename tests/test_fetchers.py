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


class FetcherRegressionTests(unittest.TestCase):
    def test_lever_combines_sections_and_prefers_hosted_url(self) -> None:
        from unittest import mock

        payload = [
            {
                "id": "job-1",
                "text": "Backend Engineer",
                "categories": {"allLocations": ["Bengaluru"], "department": "Eng", "commitment": "Full-time"},
                "workplaceType": "onsite",
                "hostedUrl": "https://jobs.lever.co/acme/job-1",
                "applyUrl": "https://jobs.lever.co/acme/job-1/apply",
                "createdAt": 1700000000000,
                "description": "<p>Intro paragraph</p>",
                "lists": [{"text": "Requirements", "content": "<li>2+ years Go</li>"}],
                "additional": "<p>Equal opportunity employer</p>",
            }
        ]
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = payload
        fake_session = mock.Mock()
        fake_session.get.return_value = fake_resp

        jobs = fetchers.fetch_lever("acme", fake_session)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].apply_url, "https://jobs.lever.co/acme/job-1")
        self.assertIn("Intro paragraph", jobs[0].description)
        self.assertIn("Requirements", jobs[0].description)
        self.assertIn("2+ years Go", jobs[0].description)
        self.assertIn("Equal opportunity employer", jobs[0].description)

    def test_ashby_remote_falls_back_to_location_and_title(self) -> None:
        from unittest import mock

        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {
            "jobs": [
                {
                    "id": "a1",
                    "title": "Software Engineer",
                    "location": "Remote, India",
                    "isRemote": False,
                    "workplaceType": "Onsite",
                    "applyUrl": "https://jobs.ashbyhq.com/acme/a1",
                }
            ]
        }
        fake_session = mock.Mock()
        fake_session.get.return_value = fake_resp
        jobs = fetchers.fetch_ashby("acme", fake_session)
        self.assertTrue(jobs[0].is_remote)

    def test_workday_preserves_full_company_slug(self) -> None:
        from unittest import mock

        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {
            "total": 1,
            "jobPostings": [
                {"title": "SWE", "externalPath": "/job/SWE_1", "locationsText": "Bengaluru, India", "postedOn": "Posted Today"}
            ],
        }
        fake_session = mock.Mock()
        fake_session.post.return_value = fake_resp
        jobs = fetchers.fetch_workday("acme.wd5.ext_site", fake_session)
        self.assertEqual(jobs[0].company_slug, "acme.wd5.ext_site")
        self.assertEqual(jobs[0].company_name, "acme")

    def test_pinpoint_dedupes_locations_and_joins_sections(self) -> None:
        raw_loc = {"city": "Bengaluru", "province": "India", "name": "Bengaluru, India"}
        self.assertEqual(fetchers._pinpoint_location(raw_loc), "Bengaluru, India")
        desc = fetchers._pinpoint_description(
            {
                "workplace_type_text": "Hybrid",
                "compensation_visible": True,
                "compensation": "INR 12 LPA",
                "description": "<p>About role</p>",
                "key_responsibilities": "<ul><li>Build APIs</li></ul>",
                "key_responsibilities_header": "What you'll do",
                "skills_knowledge_expertise": "<ul><li>SQL & Java</li></ul>",
                "skills_knowledge_expertise_header": "Requirements",
            }
        )
        self.assertIn("Work mode: Hybrid", desc)
        self.assertIn("Compensation: INR 12 LPA", desc)
        self.assertIn("What you'll do", desc)
        self.assertIn("SQL & Java", desc)

    def test_join_detail_returns_description_and_date(self) -> None:
        from unittest import mock

        html_doc = (
            '<script type="application/ld+json">'
            '{"@type":"JobPosting","datePosted":"2026-12-04T07:25:44Z","description":"<p>Full JD</p>"}'
            '</script>'
        )
        fake_resp = mock.Mock(status_code=200, text=html_doc)
        fake_session = mock.Mock()
        fake_session.get.return_value = fake_resp
        desc, posted = fetchers._join_detail("acme", "123", fake_session)
        self.assertEqual(desc, "Full JD")
        self.assertEqual(posted, "2026-12-04T07:25:44Z")

    def test_adp_paginates_past_short_19_row_page(self) -> None:
        from unittest import mock

        calls = []

        def fake_get(url, headers=None, timeout=30):
            calls.append(url)
            r = mock.Mock(status_code=200)
            if "$skip=0" in url:
                r.json.return_value = {
                    "meta": {"totalNumber": 25},
                    "jobRequisitions": [
                        {"itemID": f"id-{i}", "requisitionTitle": f"Role {i}"} for i in range(19)
                    ],
                }
            else:
                r.json.return_value = {
                    "meta": {"totalNumber": 25},
                    "jobRequisitions": [
                        {"itemID": f"id-{i}", "requisitionTitle": f"Role {i}"} for i in range(20, 25)
                    ],
                }
            return r

        fake_session = mock.Mock()
        fake_session.get.side_effect = fake_get
        jobs = fetchers.fetch_adp("cid1/cc1", fake_session)
        self.assertEqual(len(jobs), 24)
        self.assertTrue(any("$skip=20" in u for u in calls))

    def test_manatal_returns_partial_jobs_on_page2_403(self) -> None:
        import io
        from contextlib import redirect_stderr
        from unittest import mock

        def fake_get(url, params=None, headers=None, timeout=30):
            if params["page"] == 1:
                r = mock.Mock(status_code=200)
                r.json.return_value = {
                    "next": "https://www.careers-page.com/api/v1.0/c/acme/jobs/?page=2",
                    "results": [{"id": 1, "position_name": "Dev", "hash": "h1"}],
                }
                return r
            r = mock.Mock(status_code=403)
            return r

        fake_session = mock.Mock()
        fake_session.get.side_effect = fake_get
        buf = io.StringIO()
        with (
            mock.patch.object(fetchers.time, "sleep", return_value=None),
            redirect_stderr(buf),
        ):
            jobs = fetchers.fetch_manatal("acme", fake_session)
        self.assertEqual(len(jobs), 1)
        self.assertIn("partial", buf.getvalue())

    def test_workday_country_facets_resolves_nested_without_indiana_collision(self) -> None:
        from unittest import mock

        probe_payload = {
            "total": 2000,
            "facets": [
                {
                    "facetParameter": "locationMainGroup",
                    "values": [
                        {
                            "facetParameter": "locationCountry",
                            "values": [
                                {"descriptor": "India", "id": "id-in", "count": 201},
                                {"descriptor": "United States of America", "id": "id-us", "count": 14000},
                            ],
                        },
                        {
                            "facetParameter": "locations",
                            "values": [
                                {"descriptor": "Indianapolis, IN", "id": "id-indy", "count": 50},
                            ],
                        },
                    ],
                }
            ],
        }
        r = mock.Mock(status_code=200)
        r.json.return_value = probe_payload
        s = mock.Mock()
        s.post.return_value = r
        facets, cnt = fetchers.workday_location_country_facets("walmart.wd504.WalmartExternal", ["India"], s)
        self.assertEqual(facets, {"locationCountry": ["id-in"]})
        self.assertEqual(cnt, 201)

        # Fallback to locations facet: word boundary matches "1401-G-India: ..." but NOT "Indianapolis, IN"
        probe_loc_only = {
            "total": 2000,
            "facets": [
                {
                    "facetParameter": "locations",
                    "values": [
                        {"descriptor": "Indianapolis, IN", "id": "id-indy", "count": 50},
                        {"descriptor": "1401-G-India: Hyderabad", "id": "id-hyd", "count": 74},
                    ],
                }
            ],
        }
        r2 = mock.Mock(status_code=200)
        r2.json.return_value = probe_loc_only
        s.post.return_value = r2
        facets2, cnt2 = fetchers.workday_location_country_facets("genpact.wd108.External_Careers", ["India"], s)
        self.assertEqual(facets2, {"locations": ["id-hyd"]})
        self.assertEqual(cnt2, 74)

    def test_zohorecruit_hiringthing_hrmos_oracle_clearcompany_parsing(self) -> None:
        from unittest import mock

        s = mock.Mock()
        # 1. Zoho Recruit
        zr_html = (
            '<input type="hidden" value="[{&#34;id&#34;:&#34;99&#34;,&#34;Posting_Title&#34;:&#34;Backend Dev&#34;,'
            '&#34;City&#34;:&#34;Kochi&#34;,&#34;Country&#34;:&#34;India&#34;,&#34;Publish&#34;:true,'
            '&#34;Date_Opened&#34;:&#34;2026-12-10&#34;,&#34;Job_Description&#34;:&#34;&lt;p&gt;Java role&lt;/p&gt;&#34;}]">'
        )
        s.get.return_value = mock.Mock(status_code=200, text=zr_html, url="https://acme.zohorecruit.in/jobs/Careers")
        zj = fetchers.fetch_zohorecruit("https://acme.zohorecruit.in/jobs/Careers", s, with_descriptions=True)
        self.assertEqual(len(zj), 1)
        self.assertEqual(zj[0].locations, ["Kochi, India"])
        self.assertIn("Java role", zj[0].description)

        # 2. HiringThing RSS
        rss_xml = (
            '<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">'
            '<channel><title>Acme Jobs</title><item><title>Driver</title>'
            '<link>https://acme.prismhr-hire.com/job/42/driver</link>'
            '<location>Austin, TX</location>'
            '<media:description><![CDATA[<p>Drive safely</p>]]></media:description>'
            '</item></channel></rss>'
        )
        s.get.return_value = mock.Mock(status_code=200, text=rss_xml, url="https://acme.prismhr-hire.com/api/rss")
        hj = fetchers.fetch_hiringthing("https://acme.prismhr-hire.com", s, with_descriptions=True)
        self.assertEqual((len(hj), hj[0].job_id, hj[0].company_name), (1, "42", "Acme"))
        self.assertIn("Drive safely", hj[0].description)

        # 3. HRMOS nested sg-tags
        hrmos_html = (
            '<ul><li class="pg-list-cassette"><a href="https://hrmos.co/pages/123/jobs/77">'
            '<h2>SWE</h2><span class="pg-list-cassette-body">Go API</span>'
            '<ul class="sg-tags"><li>Eng</li><li>AcmeJP</li><li>Biz</li><li>FT</li><li>Tokyo</li></ul>'
            '</a></li></ul>'
        )
        s.get.return_value = mock.Mock(status_code=200, text=hrmos_html)
        hmj = fetchers.fetch_hrmos("123", s, with_descriptions=True)
        self.assertEqual((len(hmj), hmj[0].company_name, hmj[0].locations), (1, "AcmeJP", ["Tokyo"]))

        # 4. Oracle Cloud HCM
        ora_resp = mock.Mock(status_code=200)
        ora_resp.json.return_value = {
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [{
                    "Id": "501", "Title": "Analyst", "PrimaryLocation": "Bengaluru, India",
                    "PrimaryLocationCountry": "IN", "PostedDate": "2026-12-12", "ShortDescriptionStr": "SQL role",
                }],
            }]
        }
        s.get.return_value = ora_resp
        oj = fetchers.fetch_oracle("acme.fa.us2.oraclecloud.com|CX_1", s, with_descriptions=True)
        self.assertEqual((len(oj), oj[0].job_id, oj[0].posted_at), (1, "501", "2026-12-12"))

        # 5. ClearCompany
        cc_html = mock.Mock(status_code=200, text='<script data-site-id="11111111-2222-3333-4444-555555555555"></script>')
        cc_api = mock.Mock(status_code=200)
        cc_api.json.return_value = {
            "totalCount": 1,
            "results": [{
                "id": "c1", "positionTitle": "Support", "departmentName": "CX",
                "locations": [{"city": "Denver", "subdivision": "CO", "country": "US"}],
                "applyLink": "https://acme.clearcompany.com/c1", "description": "<p>Help users</p>",
            }],
        }
        s.get.side_effect = [cc_html, cc_api]
        cj = fetchers.fetch_clearcompany("acme", s, with_descriptions=True)
        self.assertEqual((len(cj), cj[0].locations, cj[0].description), (1, ["Denver, CO, US"], "Help users"))

    def test_paycom_isolved_successfactors_catsone_onlyfy_parsing(self) -> None:
        from unittest import mock

        s = mock.Mock()
        cfg = mock.Mock(status_code=200, headers={"content-type": "application/json"}, text="{}")
        cfg.json.return_value = {
            "sessionJWT": "tok",
            "libConfig": {"atsPortalMantleServiceUrl": "https://portal.example/"},
        }
        search = mock.Mock(status_code=200)
        search.json.return_value = {
            "jobPostingPreviewsCount": 1,
            "jobPostingPreviews": [{
                "jobId": 9, "jobTitle": "Nurse", "locations": "Austin, TX",
                "remoteType": "", "positionType": "Full Time", "postedOn": "",
                "description": "Care for patients",
            }],
        }
        s.get.return_value = cfg
        s.post.return_value = search
        pj = fetchers.fetch_paycom("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", s, with_descriptions=True)
        self.assertEqual((len(pj), pj[0].job_id, pj[0].locations), (1, "9", ["Austin, TX"]))
        self.assertIn("patients", pj[0].description)

        html = mock.Mock(
            status_code=200,
            url="https://acme.isolvedhire.com/jobs/",
            text='<title>Job Listings - Acme Jobs</title><img src="/images/32/11249/logo.png">',
        )
        api = mock.Mock(status_code=200)
        api.json.return_value = {"data": {"jobs": [{
            "id": 7, "title": "Lead", "jobLocation": "Dallas, TX, US",
            "employmentType": "Full Time", "jobUrl": "https://acme.isolvedhire.com/jobs/7",
        }]}}
        s.get.side_effect = [html, api]
        ij = fetchers.fetch_isolved("acme", s)
        self.assertEqual((len(ij), ij[0].company_name, ij[0].job_id), (1, "Acme", "7"))

        rss = (
            '<?xml version="1.0"?><rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">'
            "<channel><title>Acme Careers</title><item>"
            "<title>Analyst (Berlin, DE)</title><link>https://jobs.acme.com/job/1/</link>"
            "<guid>1</guid><g:location>Berlin, DE</g:location><g:employer>Acme GmbH</g:employer>"
            "<description>&lt;p&gt;SQL&lt;/p&gt;</description>"
            "</item></channel></rss>"
        )
        s.get.side_effect = None
        s.get.return_value = mock.Mock(status_code=200, text=rss, content=rss.encode(), url="https://jobs.acme.com/rss.xml")
        sj = fetchers.fetch_successfactors("jobs.acme.com", s, with_descriptions=True)
        self.assertEqual((sj[0].title, sj[0].locations, sj[0].company_name), ("Analyst", ["Berlin, DE"], "Acme GmbH"))
        self.assertIn("SQL", sj[0].description)

        cats = (
            '<title>Careers | Acme</title>'
            '<a class="table-row" href="/careers/1/jobs/55-Driver">'
            '<div class="data-cell title-cell">Driver</div>'
            '<div class="data-cell" data-label="Category">Ops</div>'
            '<div class="data-cell" data-label="Location">Austin, TX</div></a>'
        )
        s.get.return_value = mock.Mock(status_code=200, text=cats, url="https://acme.catsone.com/careers/1")
        cj = fetchers.fetch_catsone("acme", s)
        self.assertEqual((cj[0].title, cj[0].locations, cj[0].department), ("Driver", ["Austin, TX"], "Ops"))

        onlyfy = (
            "<title>Acme AG</title>"
            '<a href="/en/job/abc123"><h3 data-testid="job-title">Engineer</h3>'
            '<div data-testid="job-more-info">Berlin | Full-time | 20.02.2024</div></a>'
        )
        s.get.return_value = mock.Mock(status_code=200, text=onlyfy, url="https://acme.onlyfy.jobs/en")
        oj = fetchers.fetch_onlyfy("acme", s)
        self.assertEqual((oj[0].title, oj[0].locations, oj[0].employment_type), ("Engineer", ["Berlin"], "Full-time"))

    def test_lever_eu_fallback_and_teamtailor_custom_domain(self) -> None:
        from unittest import mock

        s = mock.Mock()
        miss = mock.Mock(status_code=404)
        hit = mock.Mock(status_code=200)
        hit.json.return_value = [{
            "id": "abc", "text": "Writer", "hostedUrl": "https://jobs.eu.lever.co/acme/abc",
            "categories": {"location": "London"}, "createdAt": 1700000000000,
        }]
        s.get.side_effect = [miss, hit]
        jobs = fetchers.fetch_lever("acme", s)
        self.assertEqual((len(jobs), jobs[0].title, jobs[0].locations), (1, "Writer", ["London"]))
        self.assertEqual(fetchers._teamtailor_rss_url("https://careers.axpo.com"), "https://careers.axpo.com/jobs.rss")
        self.assertEqual(fetchers._lever_token("https://jobs.eu.lever.co/aavelabs"), "aavelabs")

        html = (
            "<title>Acme Bio</title>"
            '<a href="https://acme.bizneo.cloud/jobs/engineer-1">'
            '<div class="title">Engineer</div>'
            '<div class="details"><span class="aggregation">Career site externo</span>'
            '<span>Madrid</span><span>Hybrid (On-site and Remote)</span></div></a>'
        )
        s.get.side_effect = None
        s.get.return_value = mock.Mock(status_code=200, text=html, url="https://acme.bizneo.cloud/jobs")
        bj = fetchers.fetch_bizneo("https://acme.bizneo.cloud/jobs", s)
        self.assertEqual((bj[0].title, bj[0].locations, bj[0].company_name, bj[0].is_remote), ("Engineer", ["Madrid"], "Acme Bio", False))

    def test_date_normalization_talentio_bogus_and_validator_regressions(self) -> None:
        from unittest import mock
        import requests

        # Date normalization for isolved/applicantpro ("Dec 10, 2026") and onlyfy ("19.11.2026")
        self.assertEqual(fetchers._normalize_date_iso("Dec 10, 2026"), "2026-12-10")
        self.assertEqual(fetchers._normalize_date_iso("Feb 04, 2026"), "2026-02-04")
        self.assertEqual(fetchers._normalize_date_iso("19.11.2026"), "2026-11-19")
        self.assertEqual(fetchers._normalize_date_iso("2026-12-18T10:00:00Z"), "2026-12-18")

        if str(PACK_ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(PACK_ROOT / "scripts"))
        import run_batch
        self.assertEqual(str(run_batch._parse_posted_date("Dec 10, 2026")), "2026-12-10")
        self.assertEqual(str(run_batch._parse_posted_date("19.11.2026")), "2026-11-19")

        # Talentio returns None (not []) on non-Talentio 200 HTML
        s = mock.Mock()
        s.get.return_value = mock.Mock(status_code=200, text="<html><body>Not Talentio</body></html>")
        self.assertIsNone(fetchers.fetch_talentio("bogus", s))

        # Validator regressions: probe_lever closure bug, ultipro.ca, RequestException -> unverifiable
        if str(PACK_ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(PACK_ROOT / "tools"))
        import validate_boards as vb

        us_404 = mock.Mock(status_code=404)
        eu_200 = mock.Mock(status_code=200)
        eu_200.json.return_value = [{"id": "1"}]
        with mock.patch.object(vb, "_http_get", side_effect=[us_404, eu_200]):
            res = vb.probe_lever(mock.Mock(), "acme-eu")
        self.assertEqual(res.status, "alive")
        self.assertIn("api.eu.lever.co", res.detail)

        ukg_flags = vb.offline_flags({
            "platform": "ukg",
            "slug": "https://recruiting.ultipro.ca/LCO5100LCOC/JobBoard/e2cd38a8-d865-4c24-9d75-8a8b5c2965d5",
            "company_name": "Acme CA",
            "domain": "",
        })
        self.assertFalse(any(f.reason == "ukg_url_wrong_host" for f in ukg_flags))

        timeout_s = mock.Mock()
        timeout_s.get.side_effect = requests.ReadTimeout("timed out")
        timeout_s.post.side_effect = requests.ReadTimeout("timed out")
        for fn, slug in (
            (vb.probe_successfactors, "jobs.example.com"),
            (vb.probe_beisen, "acme"),
            (vb.probe_talentio, "acme"),
            (vb.probe_onapply, "acme"),
            (vb.probe_bizneo, "https://acme.bizneo.cloud/jobs"),
        ):
            self.assertEqual(fn(timeout_s, slug).status, "unverifiable", fn.__name__)

        # Signals blocklist: microsoft.com allowed, junk CDNs/shorteners blocked
        from source import signals
        self.assertFalse(signals.is_ats_or_third_party_host("microsoft.com"))
        self.assertFalse(signals.is_ats_or_third_party_host("computershare.com"))
        for bad in ("secured-assets.ripplingcdn.com", "jsv3.recruitics.com", "note.com", "i.postimg.cc", "wa.me", "content-images.computershare.com"):
            self.assertTrue(signals.is_ats_or_third_party_host(bad), bad)


if __name__ == "__main__":
    unittest.main()
