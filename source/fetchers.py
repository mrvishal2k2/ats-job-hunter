# Vendored copy of ats_jobs/fetchers.py for the standalone skill pack.
# Local change: fetch_join() parses Join's embedded page data because the old
# public JSON API now returns 404.
from __future__ import annotations

import html
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

from .schema import Job

UA = {"User-Agent": "ats-jobs-scraper/1.0 (public ATS job feeds)"}

WORKDAY_RELATIVE_RE = re.compile(r"Posted\s+(Today|Yesterday|\d+\s+Days?\s+Ago)", re.I)
WORKDAY_MULTI_RE = re.compile(r"^\d+\s+Locations$", re.I)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ms_to_iso(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _relative_to_iso(text: str | None) -> str | None:
    if not text:
        return None
    # Workday renders older postings as "Posted 30+ Days Ago"; treat the
    # lower-bound bucket as 31 days so age filters still see a real date.
    m_plus = re.search(r"(\d+)\+\s+Days?\s+Ago", text, re.I)
    if m_plus:
        days = int(m_plus.group(1)) + 1
        return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    m = WORKDAY_RELATIVE_RE.search(text)
    if not m:
        return None
    if m.group(1).lower().startswith("today"):
        days = 0
    elif m.group(1).lower().startswith("yesterday"):
        days = 1
    else:
        days = int(re.search(r"\d+", m.group(1)).group())
    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()


def _double_decode(text: str | None) -> str | None:
    if not text:
        return text
    return html.unescape(html.unescape(text))


def _detail_sleep():
    time.sleep(0.05)


def fetch_greenhouse(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    content = "true" if (fetch_details or with_descriptions) else "false"
    r = session.get(
        f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content={content}",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    raw_jobs = data.get("jobs", [])
    company = raw_jobs[0].get("company_name") if raw_jobs else None
    jobs = []
    for j in raw_jobs:
        loc_name = (j.get("location") or {}).get("name")
        offices = [o.get("name") for o in (j.get("offices") or []) if o.get("name")]
        locations = [loc_name] if loc_name else []
        if loc_name and loc_name.lower() in ("multiple locations", "remote"):
            locations = offices or locations
        departments = j.get("departments") or []
        jobs.append(
            Job(
                platform="greenhouse",
                company_slug=slug,
                company_name=company,
                job_id=str(j.get("id", "")),
                title=(j.get("title") or "").strip(),
                department=departments[0].get("name") if departments else None,
                locations=locations,
                is_remote=bool(loc_name and "remote" in loc_name.lower()),
                apply_url=j.get("absolute_url") or "",
                posted_at=j.get("first_published"),
                description=_double_decode(j.get("content")) if (fetch_details or with_descriptions) else None,
                scraped_at=_now(),
            )
        )
    return jobs


def greenhouse_job_detail(slug: str, job_id: str, session: requests.Session) -> str | None:
    r = session.get(
        f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?questions=false",
        headers=UA,
        timeout=30,
    )
    if r.status_code != 200:
        return None
    try:
        return _double_decode((r.json() or {}).get("content"))
    except ValueError:
        return None


def fetch_lever(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://api.lever.co/v0/postings/{slug}?mode=json",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        locs = [l for l in (cats.get("allLocations") or []) if l]
        if not locs and cats.get("location"):
            locs = [cats["location"]]
        workplace = (j.get("workplaceType") or "").lower()
        jobs.append(
            Job(
                platform="lever",
                company_slug=slug,
                company_name=None,
                job_id=j.get("id") or "",
                title=(j.get("text") or "").strip(),
                department=cats.get("department"),
                locations=locs,
                is_remote=workplace == "remote"
                or any("remote" in str(l).lower() for l in locs),
                employment_type=cats.get("commitment"),
                apply_url=j.get("applyUrl") or j.get("hostedUrl") or "",
                posted_at=_ms_to_iso(j.get("createdAt")),
                description=j.get("description") or None,
                scraped_at=_now(),
            )
        )
    if with_descriptions:
        for job in jobs:
            if not job.description:
                job.description = lever_job_detail(slug, job.job_id, session)
                _detail_sleep()
    return jobs


def lever_job_detail(slug: str, posting_id: str, session: requests.Session) -> str | None:
    if not posting_id:
        return None
    r = session.get(
        f"https://api.lever.co/v0/postings/{slug}/{posting_id}?mode=json",
        headers=UA,
        timeout=30,
    )
    if r.status_code != 200:
        return None
    try:
        return (r.json() or {}).get("description")
    except ValueError:
        return None


def smartrecruiters_job_detail(slug: str, posting_id: str, session: requests.Session) -> str | None:
    if not posting_id:
        return None
    r = session.get(
        f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}",
        headers=UA,
        timeout=30,
    )
    if r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except ValueError:
        return None
    sections = (data.get("jobAd") or {}).get("sections") or {}
    parts = [str(v.get("text") or "") for v in sections.values() if isinstance(v, dict)]
    body = "\n".join(p for p in parts if p)
    return body or None


def fetch_ashby(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    jobs = []
    for j in data.get("jobs", []):
        locs = [j["location"]] if j.get("location") else []
        locs += [l.get("location") for l in (j.get("secondaryLocations") or []) if l.get("location")]
        etype = j.get("employmentType") or ""
        jobs.append(
            Job(
                platform="ashby",
                company_slug=slug,
                company_name=None,
                job_id=j.get("id") or "",
                title=(j.get("title") or "").strip(),
                department=j.get("department"),
                locations=[l for l in locs if l],
                is_remote=bool(j.get("isRemote")) or (j.get("workplaceType") or "").lower() == "remote",
                employment_type=etype.replace("FullTime", "Full-time").replace("PartTime", "Part-time") or None,
                apply_url=j.get("applyUrl") or j.get("jobUrl") or "",
                posted_at=j.get("publishedAt"),
                description=j.get("descriptionHtml"),
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_workable(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    company = data.get("name")
    jobs = []
    for j in data.get("jobs", []):
        parts = [j.get("city"), j.get("state"), j.get("country")]
        jobs.append(
            Job(
                platform="workable",
                company_slug=slug,
                company_name=company,
                job_id=j.get("shortcode") or "",
                title=(j.get("title") or "").strip(),
                department=j.get("department"),
                locations=[p for p in parts if p],
                is_remote=bool(j.get("telecommuting")),
                employment_type=j.get("employment_type"),
                apply_url=j.get("application_url") or "",
                posted_at=j.get("published_on"),
                description=j.get("description"),
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_smartrecruiters(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs = []
    offset = 0
    limit = 100
    company = None
    while True:
        r = session.get(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
            params={"limit": limit, "offset": offset},
            headers=UA,
            timeout=30,
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        data = r.json()
        page = data.get("content", [])
        for j in page:
            company = (j.get("company") or {}).get("name") or company
            loc = j.get("location") or {}
            parts = [loc.get("city"), loc.get("region"), _country_name(loc.get("country"))]
            jobs.append(
                Job(
                    platform="smartrecruiters",
                    company_slug=slug,
                    company_name=company,
                    job_id=j.get("id") or "",
                    title=(j.get("name") or "").strip(),
                    department=(j.get("department") or {}).get("label"),
                    locations=[p for p in parts if p],
                    is_remote=bool(loc.get("remote")),
                    employment_type=(j.get("typeOfEmployment") or {}).get("label"),
                    apply_url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
                    posted_at=j.get("releasedDate"),
                    description=None,
                    scraped_at=_now(),
                )
            )
        offset += len(page)
        total = data.get("totalFound")
        if not page or (total is not None and offset >= total):
            break
    if with_descriptions:
        for job in jobs:
            try:
                job.description = smartrecruiters_job_detail(slug, job.job_id, session)
            except requests.RequestException:
                pass
            _detail_sleep()
    return jobs


def fetch_recruitee(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.recruitee.com/api/offers/",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    jobs = []
    for j in data.get("offers", []):
        loc_names = [l.get("name") for l in (j.get("locations") or []) if l.get("name")]
        if not loc_names and j.get("city"):
            loc_names = [j["city"]]
        etype = j.get("employment_type_code")
        jobs.append(
            Job(
                platform="recruitee",
                company_slug=slug,
                company_name=j.get("company_name") or None,
                job_id=str(j.get("id", "")),
                title=(j.get("title") or "").strip(),
                department=j.get("department"),
                locations=loc_names,
                is_remote=bool(j.get("remote")),
                employment_type={"fulltime": "Full-time", "parttime": "Part-time", "contract": "Contract"}.get(
                    etype, etype
                ),
                apply_url=j.get("careers_url") or "",
                posted_at=j.get("published_at"),
                description=_join_sections(
                    j.get("description"),
                    j.get("requirements"),
                ),
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_personio(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.jobs.personio.de/xml",
        headers=UA,
        timeout=30,
        allow_redirects=False,
    )
    if r.status_code in (301, 302, 303, 307, 308, 404):
        return None
    r.raise_for_status()
    root = ET.fromstring(r.content)
    jobs = []
    for pos in root.findall("position"):
        def txt(path: str) -> str | None:
            el = pos.find(path)
            return el.text if el is not None and el.text else None

        raw_offices = [txt("office") or ""] + [o.text or "" for o in pos.findall("additionalOffices/office")]
        locations = [
            part.strip()
            for office in raw_offices
            for part in office.split(",")
            if part.strip()
        ]
        # <jobDescriptions> holds <jobDescription><name/><value/></jobDescription>
        # sections; its own .text is just whitespace.
        sections = []
        for jd in pos.findall("jobDescriptions/jobDescription"):
            name = (jd.findtext("name") or "").strip()
            body = _html_to_text(jd.findtext("value"))
            if name or body:
                sections.append("\n".join(part for part in (name, body) if part))
        description = "\n\n".join(sections) or _html_to_text(txt("jobDescriptionCombined"))
        job_id = txt("id") or ""
        jobs.append(
            Job(
                platform="personio",
                company_slug=slug,
                company_name=txt("subcompany"),
                job_id=job_id,
                title=(txt("name") or "").strip(),
                department=txt("department"),
                locations=locations,
                is_remote=any("remote" in l.lower() for l in locations),
                employment_type=txt("employmentType"),
                apply_url=txt("applyUrl") or (f"https://{slug}.jobs.personio.de/job/{job_id}" if job_id else ""),
                posted_at=txt("createdAt"),
                description=description,
                scraped_at=_now(),
            )
        )
    return jobs


def _bamboohr_opening(slug: str, job_id: str, session: requests.Session) -> dict:
    """Fetch one BambooHR posting's detail payload (best effort)."""
    if not job_id:
        return {}
    try:
        dr = session.get(
            f"https://{slug}.bamboohr.com/careers/{job_id}/detail",
            headers=UA,
            timeout=30,
            allow_redirects=False,
        )
        if dr.status_code == 200:
            detail = dr.json()
    except (requests.RequestException, ValueError):
        return {}
    opening = ((detail or {}).get("result") or {}).get("jobOpening") or {}
    return opening if isinstance(opening, dict) else {}


def bamboohr_job_detail(
    slug: str, job_id: str, session: requests.Session
) -> tuple[str | None, str | None]:
    """Return (description HTML, posted date) for one BambooHR posting."""
    opening = _bamboohr_opening(slug, job_id, session)
    posted = str(opening.get("datePosted") or "")[:10] or None
    return opening.get("description"), posted


def fetch_bamboohr(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.bamboohr.com/careers/list",
        headers=UA,
        timeout=30,
        allow_redirects=False,
    )
    if r.status_code in (301, 302, 303, 307, 308, 404):
        return None
    r.raise_for_status()
    data = r.json()
    jobs = []
    load_detail = bool(fetch_details or with_descriptions)
    for j in data.get("result", []):
        job_id = str(j.get("id", ""))
        opening = _bamboohr_opening(slug, job_id, session) if load_detail else {}
        loc = opening.get("location") or j.get("location") or {}
        locations: list[str] = []
        if isinstance(loc, dict):
            locations = [
                p
                for p in (loc.get("city"), loc.get("state"), loc.get("addressCountry") or loc.get("country"))
                if p
            ]
        title = opening.get("jobOpeningName") or j.get("jobOpeningName") or ""
        posted = str(opening.get("datePosted") or "")[:10] or None
        etype = opening.get("employmentStatusLabel") or j.get("employmentStatusLabel") or opening.get("employmentType")
        jobs.append(
            Job(
                platform="bamboohr",
                company_slug=slug,
                company_name=None,
                job_id=job_id,
                title=title.strip(),
                department=j.get("departmentLabel"),
                locations=locations,
                is_remote=bool(opening.get("isRemote") or j.get("isRemote")),
                employment_type=etype,
                apply_url=f"https://{slug}.bamboohr.com/careers/{job_id}",
                posted_at=posted,
                description=opening.get("description"),
                scraped_at=_now(),
            )
        )
    return jobs


def _workday_location_strings(info: dict) -> list[str]:
    """Expand Workday's `location` + `additionalLocations` payload into strings."""
    raw: list[object] = []
    primary = info.get("location")
    if primary:
        raw.append(primary)
    extra = info.get("additionalLocations")
    if isinstance(extra, list):
        raw.extend(extra)
    req_loc = info.get("jobRequisitionLocation")
    if req_loc and req_loc not in raw:
        raw.append(req_loc)
    locations: list[str] = []
    countries: list[str] = []
    for loc in raw:
        if isinstance(loc, dict):
            country = loc.get("country")
            if isinstance(country, dict):
                country = country.get("descriptor") or country.get("name")
            if not loc.get("city") and not loc.get("name"):
                # `additionalLocations` mixes city objects with country-only
                # objects; keep the country as a fallback instead of emitting
                # the raw dict into the location string.
                descriptor = str(loc.get("descriptor") or country or "").strip()
                if descriptor and descriptor not in countries:
                    countries.append(descriptor)
                continue
            parts = [loc.get("city"), loc.get("state"), country, loc.get("name")]
            joined = ", ".join(str(p).strip() for p in parts if p)
        else:
            joined = str(loc).strip()
        if joined and joined not in locations:
            locations.append(joined)
    return locations or countries


def _workday_detail(session: requests.Session, base: str, external_path: str) -> dict | None:
    try:
        # externalPath already starts with /job/... on every tenant seen so far;
        # older tenants may omit it, so accept both forms.
        path = external_path if external_path.startswith("/job") else f"/job{external_path}"
        r = session.get(f"{base}{path}", headers=UA, timeout=30)
        if r.status_code != 200:
            return None
        info = (r.json() or {}).get("jobPostingInfo", {})
    except (requests.RequestException, ValueError):
        return None
    locations = _workday_location_strings(info)
    description = None
    for key in ("description", "descriptionHtml", "jobDescription"):
        if info.get(key):
            description = info[key]
            break
    start = info.get("startDate")
    if start and len(str(start)) >= 10:
        start = str(start)[:10]
    else:
        start = None
    return {"locations": locations, "description": description, "posted_at": start}


def workday_job_detail_full(
    slug: str, external_path: str, session: requests.Session
) -> tuple[str | None, str | None, list[str]]:
    """Return (description, startDate, expanded locations) for one Workday posting."""
    parts = slug.split(".", 2)
    if len(parts) < 3:
        return None, None, []
    tenant, shard, site = parts
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    detail = _workday_detail(session, base, external_path) or {}
    return detail.get("description"), detail.get("posted_at"), detail.get("locations") or []


def workday_job_detail_with_date(
    slug: str, external_path: str, session: requests.Session
) -> tuple[str | None, str | None]:
    """Return (description, startDate) for one Workday posting."""
    description, start, _locations = workday_job_detail_full(slug, external_path, session)
    return description, start


def workday_job_detail(slug: str, external_path: str, session: requests.Session) -> str | None:
    """Fetch one Workday posting's description (used for candidate hydration)."""
    parts = slug.split(".", 2)
    if len(parts) < 3:
        return None
    tenant, shard, site = parts
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    detail = _workday_detail(session, base, external_path)
    return (detail or {}).get("description")


def fetch_workday(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    # slug format: tenant.shard.site, e.g. intel.wd1.External
    parts = slug.split(".")
    if len(parts) < 3:
        raise ValueError("workday slug must be tenant.shard.site (e.g. intel.wd1.External)")
    tenant, shard, site = parts[0], parts[1], ".".join(parts[2:])
    base = f"https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    jobs: list[Job] = []
    captured_total = None
    offset = 0
    limit = 20
    while True:
        r = session.post(
            f"{base}/jobs",
            json={"limit": limit, "offset": offset, "searchText": ""},
            headers={**UA, "Content-Type": "application/json"},
            timeout=30,
        )
        if r.status_code in (404, 422):
            return None
        r.raise_for_status()
        data = r.json()
        page = data.get("jobPostings", [])
        if captured_total is None:
            captured_total = data.get("total")
        for jp in page:
            external_path = jp.get("externalPath", "")
            locations_text = jp.get("locationsText", "")
            locations: list[str] = []
            description = None
            if (fetch_details or with_descriptions) and external_path:
                # One detail request per posting: description, and the real
                # cities for "N Locations" postings.
                detail = _workday_detail(session, base, external_path)
                if detail:
                    if WORKDAY_MULTI_RE.match((locations_text or "").strip()):
                        locations = detail["locations"]
                    description = detail["description"]
                _detail_sleep()
            if not locations and locations_text:
                locations = [locations_text]
            jobs.append(
                Job(
                    platform="workday",
                    company_slug=tenant,
                    company_name=tenant,
                    job_id=external_path or jp.get("title", ""),
                    title=(jp.get("title") or "").strip(),
                    department=None,
                    locations=locations,
                    is_remote="remote" in (locations_text or "").lower(),
                    employment_type=None,
                    apply_url=f"https://{tenant}.{shard}.myworkdayjobs.com/{site}{external_path}",
                    posted_at=_relative_to_iso(jp.get("postedOn")),
                    description=description,
                    scraped_at=_now(),
                )
            )
        offset += len(page)
        if not page or (captured_total is not None and offset >= captured_total):
            break
    return jobs


# ---------------------------------------------------------------------------
# Wave-2 ATS platforms (Rippling, Breezy, Teamtailor, Softgarden, Recruiterbox,
# Pinpoint, Gem, Join.com, Cornerstone, Dayforce, HERP, Keka, JazzHR, Jobvite,
# iCIMS). Endpoints reverse-engineered from public career feeds.
# ---------------------------------------------------------------------------

_RFC822_DAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}

# SmartRecruiters exposes `location.country` as an ISO-3166 alpha-2 code.
# Map the codes that appear most often in the packaged board lists so location
# filters like "india" or "germany" work without requiring the user to know
# the two-letter form.
ISO2_COUNTRY_NAMES = {
    "ae": "United Arab Emirates", "ar": "Argentina", "at": "Austria",
    "au": "Australia", "be": "Belgium", "bg": "Bulgaria", "bh": "Bahrain",
    "br": "Brazil", "ca": "Canada", "ch": "Switzerland", "cl": "Chile",
    "cn": "China", "co": "Colombia", "cy": "Cyprus", "cz": "Czechia",
    "de": "Germany", "dk": "Denmark", "ee": "Estonia", "eg": "Egypt",
    "es": "Spain", "fi": "Finland", "fr": "France", "gb": "United Kingdom",
    "gr": "Greece", "hk": "Hong Kong", "hr": "Croatia", "hu": "Hungary",
    "id": "Indonesia", "ie": "Ireland", "il": "Israel", "in": "India",
    "it": "Italy", "jp": "Japan", "ke": "Kenya", "kr": "South Korea",
    "kw": "Kuwait", "lt": "Lithuania", "lu": "Luxembourg", "lv": "Latvia",
    "ma": "Morocco", "mx": "Mexico", "my": "Malaysia", "ng": "Nigeria",
    "nl": "Netherlands", "no": "Norway", "nz": "New Zealand", "om": "Oman",
    "pe": "Peru", "ph": "Philippines", "pk": "Pakistan", "pl": "Poland",
    "pt": "Portugal", "qa": "Qatar", "ro": "Romania", "rs": "Serbia",
    "sa": "Saudi Arabia", "se": "Sweden", "sg": "Singapore", "si": "Slovenia",
    "sk": "Slovakia", "th": "Thailand", "tr": "Turkey", "tw": "Taiwan",
    "ua": "Ukraine", "us": "United States", "uy": "Uruguay", "vn": "Vietnam",
    "za": "South Africa",
}


def _country_name(value: object) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 2:
        return ISO2_COUNTRY_NAMES.get(text.lower(), text.upper())
    return text


def _html_to_text(html_text: str | None) -> str | None:
    if not html_text:
        return None
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html_text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [ln.strip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return text[:100_000] if text else None


def _join_sections(*sections: str | None) -> str | None:
    """Concatenate optional feed sections (description + requirements)."""
    parts = [str(part).strip() for part in sections if part and str(part).strip()]
    return "\n".join(parts) if parts else None


def _rfc822_to_iso(text: str | None) -> str | None:
    if not text:
        return None
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        m = re.search(r"(\d{4})", text)
        return m.group(1) if m else None


def fetch_rippling(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    if isinstance(data, dict):
        if data.get("error_code"):
            return []
        items = data.get("items") or data.get("jobs") or []
    else:
        items = data if isinstance(data, list) else []
    jobs = []
    for j in items:
        title = (j.get("name") or j.get("title") or "").strip()
        loc = j.get("location") or j.get("workLocation")
        if isinstance(loc, dict):
            loc = loc.get("name") or loc.get("label") or loc.get("city")
        dept = j.get("department")
        if isinstance(dept, dict):
            dept = dept.get("label") or dept.get("name") or dept.get("id")
        remote_locs = [
            l for l in (j.get("locations") or [])
            if isinstance(l, dict) and l.get("isRemote")
        ]
        apply_url = j.get("url") or j.get("hostedUrl") or ""
        jobs.append(
            Job(
                platform="rippling",
                company_slug=slug,
                company_name=None,
                job_id=str(j.get("uuid") or j.get("id") or ""),
                title=title,
                department=dept,
                locations=[loc] if loc else [],
                is_remote=bool(remote_locs) or (isinstance(loc, str) and "remote" in loc.lower()),
                apply_url=apply_url,
                posted_at=j.get("postedAt") or j.get("createdAt") or j.get("publishDate"),
                description=None,
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_breezy(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.breezy.hr/json",
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    jobs = []
    for j in data:
        raw_loc = j.get("location")
        if isinstance(raw_loc, dict):
            loc_name = raw_loc.get("name")
            country = (raw_loc.get("country") or {}).get("name") if isinstance(raw_loc.get("country"), dict) else None
            is_remote = bool(raw_loc.get("is_remote"))
        else:
            loc_name, country, is_remote = (str(raw_loc) if raw_loc else None), None, False
        company = (j.get("company") or {}).get("name") if isinstance(j.get("company"), dict) else None
        etype = (j.get("type") or {}).get("name") if isinstance(j.get("type"), dict) else None
        jobs.append(
            Job(
                platform="breezy",
                company_slug=slug,
                company_name=company,
                job_id=str(j.get("id") or ""),
                title=(j.get("name") or "").strip(),
                department=j.get("department"),
                locations=[p for p in [loc_name, country] if p],
                is_remote=is_remote,
                employment_type=etype,
                apply_url=j.get("url") or "",
                posted_at=j.get("published_date"),
                description=None,
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_teamtailor(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.teamtailor.com/jobs.rss",
        headers=UA,
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        return []
    if root.tag.lower() != "rss" and root.find(".//channel") is None:
        return []
    channel = root.find(".//channel") or root
    company = (channel.findtext("title") or "").strip() or None
    tt = "{https://teamtailor.com/locations}"
    jobs = []
    seen = set()
    for item in channel.iter("item"):
        link = (item.findtext("link") or "").strip()
        if not link:
            continue
        m = re.search(r"/jobs/(\d+)", link)
        ats_id = m.group(1) if m else (item.findtext("guid") or "").strip()
        if not ats_id or ats_id in seen:
            continue
        seen.add(ats_id)
        title = (item.findtext("title") or "").strip() or "Untitled"
        desc = _html_to_text(item.findtext("description"))
        dept = (item.findtext(f"{tt}department") or "").strip() or None
        # Locations live in <tt:locations><tt:location><tt:name/><tt:city/><tt:country/>.
        locs: list[str] = []
        for loc_el in item.findall(f"{tt}locations/{tt}location"):
            city_country = ", ".join(
                (loc_el.findtext(f"{tt}{k}") or "").strip() for k in ("city", "country") if (loc_el.findtext(f"{tt}{k}") or "").strip()
            )
            name = city_country or (loc_el.findtext(f"{tt}name") or "").strip()
            if name and name not in locs:
                locs.append(name)
        remote_txt = (item.findtext("remoteStatus") or item.findtext(f"{tt}remote") or "").strip().lower()
        is_remote = None
        if remote_txt:
            is_remote = remote_txt in ("true", "yes", "1", "remote") or remote_txt.startswith("full")
        elif desc:
            is_remote = "remote" in desc.lower() and "on-site" not in desc.lower()
        jobs.append(
            Job(
                platform="teamtailor",
                company_slug=slug,
                company_name=company,
                job_id=ats_id,
                title=title,
                department=dept,
                locations=locs,
                is_remote=is_remote,
                apply_url=link,
                posted_at=_rfc822_to_iso(item.findtext("pubDate")),
                description=desc,
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_softgarden(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.career.softgarden.de/jobs.feed.json",
        headers=UA,
        timeout=30,
    )
    if r.status_code in (400, 404):
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    jobs = []
    seen = set()
    for el in data.get("dataFeedElement") or []:
        item = (el or {}).get("item") or {}
        ident = item.get("identifier") or {}
        job_id = str(ident.get("value") or el.get("id") or "")
        title = (item.get("title") or "").strip()
        if not job_id or not title or job_id in seen:
            continue
        seen.add(job_id)
        raw_loc = item.get("jobLocation")
        loc_str = None
        if isinstance(raw_loc, dict):
            addr = raw_loc.get("address")
            if isinstance(addr, dict):
                loc_str = ", ".join(
                    str(addr.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry") if addr.get(k)
                )
            if not loc_str and raw_loc.get("name"):
                loc_str = str(raw_loc["name"])
        org = item.get("hiringOrganization")
        org_name = org.get("name") if isinstance(org, dict) else None
        emp = str(item.get("employmentType") or "")
        jobs.append(
            Job(
                platform="softgarden",
                company_slug=slug,
                company_name=org_name,
                job_id=job_id,
                title=title,
                department=None,
                locations=[loc_str] if loc_str else [],
                is_remote="remote" in (emp + " " + title).lower(),
                employment_type=emp or None,
                apply_url=item.get("url") or "",
                posted_at=item.get("datePosted") or el.get("dateModified"),
                description=_html_to_text(item.get("description")),
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_recruiterbox(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs = []
    offset = 0
    company = None
    while True:
        r = session.get(
            "https://jsapi.recruiterbox.com/v1/openings",
            params={"client_name": slug, "offset": offset, "limit": 100},
            headers=UA,
            timeout=30,
        )
        if r.status_code in (400, 404):
            return None
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            break
        objects = data.get("objects") or []
        for j in objects:
            company = (j.get("client_name") or "").strip() or company or slug
            raw_loc = j.get("location")
            loc_str = None
            if isinstance(raw_loc, dict):
                loc_str = ", ".join(
                    str(raw_loc.get(k)) for k in ("city", "state", "country") if raw_loc.get(k)
                ) or (raw_loc.get("name") if raw_loc.get("name") else None)
            elif isinstance(raw_loc, str):
                loc_str = raw_loc
            jobs.append(
                Job(
                    platform="recruiterbox",
                    company_slug=slug,
                    company_name=company,
                    job_id=str(j.get("id") or ""),
                    title=(j.get("title") or "").strip(),
                    department=j.get("department") or j.get("team"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=bool(j.get("allows_remote")) if isinstance(j.get("allows_remote"), bool) else None,
                    employment_type=j.get("position_type"),
                    apply_url=j.get("hosted_url") or j.get("url") or "",
                    posted_at=j.get("created_on") or j.get("updated_on"),
                    description=_html_to_text(j.get("description")),
                    scraped_at=_now(),
                )
            )
        total = (data.get("meta") or {}).get("total")
        offset += len(objects)
        if not objects or (isinstance(total, int) and offset >= total):
            break
    return jobs


def fetch_pinpoint(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://{slug}.pinpointhq.com/postings.json",
        headers=UA,
        timeout=30,
        allow_redirects=False,
    )
    if r.status_code in (301, 302, 303, 307, 308, 404):
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    items = data.get("data") or [] if isinstance(data, dict) else []
    jobs = []
    seen = set()
    for j in items:
        job_meta = j.get("job") if isinstance(j.get("job"), dict) else {}
        dept = job_meta.get("department")
        if isinstance(dept, dict):
            dept = dept.get("name")
        raw_loc = j.get("location")
        loc_str = None
        if isinstance(raw_loc, dict):
            loc_str = ", ".join(
                str(raw_loc.get(k)) for k in ("city", "state", "country", "name") if raw_loc.get(k)
            ) or None
        elif isinstance(raw_loc, str):
            loc_str = raw_loc
        ats_id = str(j.get("id") or "")
        if not ats_id or ats_id in seen:
            continue
        seen.add(ats_id)
        wt = str(j.get("workplace_type") or "").lower()
        jobs.append(
            Job(
                platform="pinpoint",
                company_slug=slug,
                company_name=slug,
                job_id=ats_id,
                title=(j.get("title") or "").strip(),
                department=dept,
                locations=[loc_str] if loc_str else [],
                is_remote="remote" in wt or "remote" in str(j.get("employment_type") or "").lower(),
                employment_type=j.get("employment_type"),
                apply_url=j.get("url") or "",
                posted_at=j.get("first_published_at"),
                description=_html_to_text(j.get("description")),
                scraped_at=_now(),
            )
        )
    return jobs


GEM_JOB_BOARD_LIST_QUERY = """
query JobBoardList($boardId: String!) {
  oatsExternalJobPostings(boardId: $boardId) {
    jobPostings {
      id
      extId
      title
      locations { id name city isoCountry isRemote extId __typename }
      job {
        id
        department { id name extId __typename }
        locationType
        employmentType
        __typename
      }
      __typename
    }
    __typename
  }
}
"""


def fetch_gem(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    payload = [
        {
            "operationName": "JobBoardList",
            "variables": {"boardId": slug},
            "query": GEM_JOB_BOARD_LIST_QUERY,
        }
    ]
    r = session.post(
        "https://jobs.gem.com/api/public/graphql/batch",
        json=payload,
        headers={**UA, "Content-Type": "application/json"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        batch = r.json()
    except ValueError:
        return []
    if not isinstance(batch, list) or not batch:
        return []
    result = batch[0] or {}
    if result.get("errors"):
        return []
    postings = ((result.get("data") or {}).get("oatsExternalJobPostings") or {}).get("jobPostings") or []
    jobs = []
    seen = set()
    for p in postings:
        title = (p.get("title") or "").strip()
        locations = []
        is_remote = False
        for loc in p.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            name = loc.get("name") or loc.get("city")
            if name:
                locations.append(name)
            if loc.get("isRemote"):
                is_remote = True
        job_obj = p.get("job") if isinstance(p.get("job"), dict) else {}
        dept = job_obj.get("department") if isinstance(job_obj.get("department"), dict) else None
        ext_id = str(p.get("extId") or p.get("id") or "")
        if not ext_id or ext_id in seen:
            continue
        seen.add(ext_id)
        jobs.append(
            Job(
                platform="gem",
                company_slug=slug,
                company_name=None,
                job_id=ext_id,
                title=title,
                department=dept.get("name") if dept else None,
                locations=locations,
                is_remote=is_remote or job_obj.get("locationType") == "REMOTE",
                employment_type=job_obj.get("employmentType"),
                apply_url=f"https://jobs.gem.com/{slug}/{ext_id}",
                posted_at=None,
                description=None,
                scraped_at=_now(),
            )
        )
    return jobs


JOIN_PAGE_DATA_RE = re.compile(
    r'<script type="application/json" id="island-page-data">(?P<data>.*?)</script>',
    re.DOTALL,
)


def _join_page_data(html_text: str) -> dict | None:
    match = JOIN_PAGE_DATA_RE.search(html_text)
    if not match:
        return None
    try:
        payload = json.loads(match.group("data"))
    except ValueError:
        return None
    page = payload.get("pageData") or {}
    return page if isinstance(page, dict) else None


def _join_location(item: dict) -> str | None:
    city = item.get("city")
    if isinstance(city, dict):
        parts = [city.get("cityName"), city.get("countryName")]
        value = ", ".join(str(part) for part in parts if part)
        if value:
            return value
    location = item.get("location")
    if isinstance(location, dict):
        return location.get("name") or location.get("cityName")
    if isinstance(location, str) and location:
        return location
    return None


def _join_description(slug: str, id_param: str, session: requests.Session) -> str | None:
    r = session.get(
        f"https://join.com/companies/{slug}/jobs/{id_param}",
        headers=UA,
        timeout=30,
    )
    if r.status_code != 200:
        return None
    for posting in _jsonld_job_postings(r.text):
        description = posting.get("description")
        if description:
            return _html_to_text(description)
    return None


def fetch_join(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    jobs: list[Job] = []
    seen: set[str] = set()
    company_name = slug
    page = 1
    while True:
        # Join.com renders its job list server-side into an embedded JSON island
        # and paginates the company page with ?page=N. The old public JSON API is
        # gone (404), so parse the island instead of calling /api/... .
        r = session.get(
            f"https://join.com/companies/{slug}",
            params={"page": page} if page > 1 else None,
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            return None if page == 1 else jobs
        r.raise_for_status()
        data = _join_page_data(r.text)
        if not data:
            break
        company = data.get("company") or {}
        domain = (company.get("domain") or "").lower()
        if domain and domain != slug.lower():
            return [] if page == 1 else jobs
        company_name = company.get("name") or company_name
        jobs_data = data.get("jobs") or {}
        items = jobs_data.get("items") or []
        pagination = jobs_data.get("pagination") or {}
        for item in items:
            ats_id = str(item.get("id") or "")
            if not ats_id or ats_id in seen:
                continue
            seen.add(ats_id)
            id_param = item.get("idParam") or ats_id
            category = item.get("category") or {}
            occupation = item.get("occupationField") or {}
            department = category.get("name") if isinstance(category, dict) else None
            if not department and isinstance(occupation, dict):
                department = occupation.get("name")
            employment_type = item.get("employmentType")
            if isinstance(employment_type, dict):
                employment_type = employment_type.get("name")
            workplace = (item.get("workplaceType") or "").upper()
            remote_type = item.get("remoteType")
            if isinstance(remote_type, bool):
                is_remote = remote_type or workplace == "REMOTE"
            elif workplace:
                is_remote = workplace == "REMOTE"
            else:
                is_remote = None
            location = _join_location(item)
            jobs.append(
                Job(
                    platform="join",
                    company_slug=slug,
                    company_name=company_name,
                    job_id=ats_id,
                    title=(item.get("title") or "").strip(),
                    department=department,
                    locations=[location] if location else [],
                    is_remote=is_remote,
                    employment_type=employment_type,
                    apply_url=f"https://join.com/companies/{slug}/jobs/{id_param}",
                    posted_at=item.get("createdAt") or item.get("publishedAt"),
                    description=None,
                    scraped_at=_now(),
                )
            )
        page_count = pagination.get("pageCount") or 1
        if not items or page >= page_count:
            break
        page += 1
    if with_descriptions or fetch_details:
        for job in jobs:
            if not job.apply_url:
                continue
            job.description = _join_description(slug, job.apply_url.rsplit("/", 1)[-1], session)
            _detail_sleep()
    return jobs


_US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}
_US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
}


def _location_is_us(loc: str | None) -> bool:
    if not loc:
        return False
    low = loc.lower()
    if "united states" in low or "u.s." in low or re.search(r"\busa\b", low):
        return True
    if any(name in low for name in _US_STATE_NAMES):
        return True
    return any(re.search(rf"\b{code}\b", loc) for code in _US_STATE_CODES)


def _slash_date_to_iso(text: object, day_first: bool = False) -> str | None:
    """Normalize M/D/YYYY, D/M/YYYY and ISO dates to YYYY-MM-DD."""
    if not text:
        return None
    value = str(text).strip()
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", value)
    if m_iso:
        return m_iso.group(1)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", value)
    if not m:
        return None
    first, second, year = (int(part) for part in m.groups())
    if first > 12:
        month, day = second, first
    elif second > 12:
        month, day = first, second
    elif day_first:
        month, day = second, first
    else:
        month, day = first, second
    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return None


def fetch_cornerstone(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    from urllib.parse import urlparse

    site_id = 1
    if slug.startswith("http"):
        parsed = urlparse(slug)
        host = parsed.hostname or ""
        m = re.search(r"/careersite/(\d+)/", parsed.path)
        if m:
            site_id = int(m.group(1))
        slug = host.split(".")[0]
    career_url = f"https://{slug}.csod.com/ux/ats/careersite/{site_id}/home?c={slug}"
    r = session.get(
        career_url,
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    token_m = re.search(r'"token"\s*:\s*"([^"]+)"', r.text)
    if not token_m:
        return []
    token = token_m.group(1)
    host_m = re.search(r"(https?://[a-z0-9-]+\.api\.csod\.com)", r.text)
    api_host = host_m.group(1) if host_m else "https://na.api.csod.com"
    jobs = []
    seen = set()
    page = 1
    while True:
        r2 = session.post(
            f"{api_host}/rec-job-search/external/jobs",
            json={
                "careerSiteId": site_id,
                "careerSitePageId": site_id,
                "pageNumber": page,
                "pageSize": 25,
                "cultureId": 1,
                "cultureName": "en-US",
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": f"https://{slug}.csod.com",
                "User-Agent": "Mozilla/5.0",
            },
            timeout=30,
        )
        if r2.status_code != 200:
            break
        try:
            data = r2.json()
        except ValueError:
            break
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        reqs = payload.get("requisitions") or []
        for q in reqs:
            if not isinstance(q, dict):
                continue
            title = (q.get("displayJobTitle") or q.get("title") or q.get("jobTitle") or "").strip()
            raw_locs = q.get("locations") or []
            loc_str = None
            if isinstance(raw_locs, list) and raw_locs:
                if isinstance(raw_locs[0], dict):
                    loc_str = ", ".join(
                        str(raw_locs[0].get(k)) for k in ("city", "state", "country", "name") if raw_locs[0].get(k)
                    ) or None
                else:
                    loc_str = str(raw_locs[0])
            ats_id = str(q.get("requisitionId") or q.get("id") or "")
            if not ats_id or ats_id in seen:
                continue
            seen.add(ats_id)
            apply_url = f"https://{slug}.csod.com/ux/ats/careersite/{site_id}/job/{ats_id}"
            posted_at = _slash_date_to_iso(
                q.get("postingEffectiveDate"),
                day_first=bool(loc_str) and not _location_is_us(loc_str),
            )
            jobs.append(
                Job(
                    platform="cornerstone",
                    company_slug=slug,
                    company_name=slug,
                    job_id=ats_id,
                    title=title,
                    department=q.get("department") or q.get("jobCategory") or q.get("category"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=False,
                    apply_url=apply_url,
                    posted_at=posted_at,
                    description=_html_to_text(q.get("externalDescription") or q.get("description")),
                    scraped_at=_now(),
                )
            )
        total = payload.get("totalCount")
        if not reqs or (isinstance(total, int) and page * 25 >= total):
            break
        page += 1
    return jobs


def fetch_dayforce(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    if "/" in slug:
        tenant, board = slug.split("/", 1)
    else:
        tenant, board = slug, "CANDIDATEPORTAL"
    r = session.get(
        f"https://www.dayforcehcm.com/api/{tenant}/V1/JobFeeds",
        params={"includeActivePostingOnly": "true", "internalJobBoardCode": board},
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    jobs = []
    seen = set()
    for j in data:
        if not isinstance(j, dict):
            continue
        title = (j.get("Title") or "").strip()
        loc = ", ".join(
            dict.fromkeys(
                str(j.get(k)) for k in ("AddressLine1", "City", "State", "Country") if j.get(k)
            )
        ) or None
        remote = j.get("IsVirtualLocation")
        ref = j.get("ReferenceNumber")
        ats_id = f"{tenant}:{board}:{ref}" if ref else None
        if not ats_id or ats_id in seen:
            continue
        seen.add(ats_id)
        jobs.append(
            Job(
                platform="dayforce",
                company_slug=slug,
                company_name=j.get("CompanyName") or j.get("ParentCompanyName"),
                job_id=ats_id,
                title=title,
                department=j.get("Department") or j.get("JobFamily"),
                locations=[loc] if loc else [],
                is_remote=bool(remote) if isinstance(remote, bool) else (isinstance(loc, str) and "remote" in loc.lower()),
                employment_type=j.get("EmploymentIndicator"),
                apply_url=j.get("JobDetailsUrl") or "",
                posted_at=j.get("DatePosted") or None,
                description=_html_to_text(j.get("Description")),
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_herp(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    r = session.get(
        f"https://herp.careers/v1/{slug}",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(r.text, "html.parser")
    if soup.select_one(".requisition-list") is None:
        return []
    meta = soup.select_one('meta[property="og:site_name"]')
    company = (meta.get("content") or "").strip() if meta else None
    jobs = []
    seen = set()
    for card in soup.select(".requisition-list-card"):
        anchor = card.select_one(".requisition-list-card__header-anchor[href]")
        if not anchor:
            continue
        m = re.fullmatch(rf"/v1/{re.escape(slug)}/([^/?#]+)", anchor.get("href") or "")
        if not m:
            continue
        job_id = m.group(1)
        if job_id in seen:
            continue
        seen.add(job_id)
        h2 = card.select_one("h2")
        title = h2.get_text(" ", strip=True) if h2 else ""
        if not title:
            continue
        tags = [n.get_text(" ", strip=True) for n in card.select(".career-page-group-name-tag__text") if n.get_text(strip=True)]
        summary = card.select_one(".requisition-list-card__text")
        desc = summary.get_text("\n", strip=True) if summary else None
        if not tags and desc:
            loc_m = re.search(r"(?:勤務地|勤務場所|所在地)\s*[:：]\s*([^\n■]{2,40})", desc)
            if loc_m:
                tags = [loc_m.group(1).strip()]
        remote_text = " ".join([title, *(tags or []), (desc or "")[:2000]])
        is_remote = any(marker in remote_text.lower() for marker in ("remote", "リモート", "在宅"))
        jobs.append(
            Job(
                platform="herp",
                company_slug=slug,
                company_name=company or slug,
                job_id=job_id,
                title=title,
                department=None,
                locations=tags or [],
                is_remote=is_remote,
                apply_url=f"https://herp.careers/v1/{slug}/{job_id}",
                posted_at=None,
                description=desc,
                scraped_at=_now(),
            )
        )
    return jobs


KEKA_IDENT_RE = re.compile(
    r"/ats/documents/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})/careerportal/",
    re.IGNORECASE,
)
KEKA_SCRIPT_IDENT_RE = re.compile(
    r"/careers/api/embedjobs/js/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def fetch_keka(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    host = slug.split(".")[0].lower()
    r = session.get(
        f"https://{host}.keka.com/careers",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    m = KEKA_IDENT_RE.search(r.text) or KEKA_SCRIPT_IDENT_RE.search(r.text)
    if not m:
        return []
    identifier = m.group("id").lower()
    api_root = f"https://{host}.keka.com/careers/api"
    r2 = session.get(
        f"{api_root}/embedjobs/default/active/{identifier}",
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    if r2.status_code != 200:
        return []
    try:
        payload = r2.json()
    except ValueError:
        return []
    if not isinstance(payload, list):
        return []
    r3 = session.get(
        f"{api_root}/organization/default/careerportalinfo",
        headers={**UA, "Accept": "application/json"},
        timeout=30,
    )
    company = None
    try:
        info = r3.json() if r3.status_code == 200 else {}
        company = (info or {}).get("companyName") or (info or {}).get("name")
    except ValueError:
        pass
    jobs = []
    seen = set()
    for j in payload:
        if not isinstance(j, dict):
            continue
        ats_id = str(j.get("id") or j.get("jobNumber") or "")
        title = (j.get("title") or j.get("jobTitle") or j.get("name") or "").strip()
        if not ats_id or not title or ats_id in seen:
            continue
        seen.add(ats_id)
        raw_locs = j.get("jobLocations")
        locations = []
        if isinstance(raw_locs, list):
            for l in raw_locs:
                if isinstance(l, dict):
                    city_country = ", ".join(
                        p for p in (l.get("city"), l.get("countryName")) if p
                    )
                    locations.append(city_country or l.get("name") or l.get("location") or "")
                elif isinstance(l, str):
                    locations.append(l)
        locations = [x for x in locations if x]
        dept = j.get("departmentName") or j.get("departmentIdentifier")
        apply_url = (
            j.get("applyUrl")
            or j.get("url")
            or j.get("careerUrl")
            or f"https://{host}.keka.com/careers/jobdetails/{ats_id}"
        )
        raw_job_type = j.get("jobType")
        if isinstance(raw_job_type, int):
            employment_type = {1: "Part-time", 2: "Full-time"}.get(raw_job_type, str(raw_job_type))
        elif raw_job_type:
            employment_type = str(raw_job_type).strip() or None
        else:
            employment_type = None
        desc = j.get("description") or j.get("jobDescription") or j.get("excerpt")
        jobs.append(
            Job(
                platform="keka",
                company_slug=slug,
                company_name=company or slug,
                job_id=ats_id,
                title=title,
                department=dept,
                locations=locations,
                is_remote=bool(j.get("isRemote")) if isinstance(j.get("isRemote"), bool) else any("remote" in str(x).lower() for x in locations),
                employment_type=employment_type,
                apply_url=apply_url,
                posted_at=j.get("publishedOn"),
                description=_html_to_text(desc),
                scraped_at=_now(),
            )
        )
    return jobs


def _jsonld_job_postings(html_text: str) -> list[dict]:
    import json as json_mod

    postings = []
    for script in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
        html_text,
        re.IGNORECASE,
    ):
        try:
            payload = json_mod.loads(script.group(1))
        except ValueError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict) and item.get("@type") in ("JobPosting", "jobPosting"):
                postings.append(item)
            elif isinstance(item, dict):
                graph = item.get("@graph")
                if isinstance(graph, list):
                    postings.extend(g for g in graph if isinstance(g, dict) and str(g.get("@type", "")).lower() == "jobposting")
    return postings


def fetch_jazzhr(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    from bs4 import BeautifulSoup

    r = session.get(
        f"https://{slug}.applytojob.com/apply/jobs",
        headers={**UA, "User-Agent": "Mozilla/5.0"},
        timeout=30,
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    table = soup.select_one("#jobs_table") or soup.select_one("#job_listings")
    if table is None:
        return []
    jobs = []
    seen = set()
    for tr in table.select("tr"):
        a = tr.select_one("a.job_title_link[href]")
        if not a:
            continue
        href = a.get("href") or ""
        m = re.search(r"/details/([A-Za-z0-9]+)", href)
        ats_id = m.group(1) if m else ""
        title = a.get_text(" ", strip=True)
        if not ats_id or not title or ats_id in seen:
            continue
        seen.add(ats_id)
        tds = tr.select("td")
        loc_str = tds[1].get_text(" ", strip=True) if len(tds) > 1 else None
        jobs.append(
            Job(
                platform="jazzhr",
                company_slug=slug,
                company_name=slug,
                job_id=ats_id,
                title=title,
                department=None,
                locations=[loc_str] if loc_str else [],
                is_remote=bool(loc_str and "remote" in loc_str.lower()),
                apply_url=f"https://{slug}.applytojob.com{href}" if href.startswith("/") else href,
                posted_at=None,
                description=None,
                scraped_at=_now(),
            )
        )
    return jobs


def fetch_jobvite(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    from bs4 import BeautifulSoup

    base = f"https://jobs.jobvite.com/{slug}"
    jobs = []
    seen = set()
    page = 0
    while True:
        r = session.get(
            f"{base}/search?p={page}",
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            if page == 0:
                return None
            break
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        container = soup.select_one(".jv-job-list")
        if container is None:
            break
        page_new = 0
        for a in container.select('a[href*="/job/"]'):
            href = a.get("href") or ""
            m = re.search(r"/job/([A-Za-z0-9]+)", href)
            if not m:
                continue
            job_id = m.group(1)
            if job_id in seen:
                continue
            seen.add(job_id)
            title = a.get_text(" ", strip=True)
            if not title:
                title = (a.get("title") or a.get("aria-label") or "").strip()
            if not title:
                continue
            card = (
                a.find_parent("tr")
                or a.find_parent(class_=re.compile("jv-job-card|job-card|jv-listing"))
                or a.parent
            )
            loc_str = None
            if card is not None:
                loc_cell = card.select_one(
                    ".jv-job-list-location, [class*='jv-job-list-location'], [class*='job-location']"
                )
                if loc_cell is not None:
                    loc_str = re.sub(r"\s+", " ", loc_cell.get_text(" ", strip=True)).strip() or None
            if not loc_str:
                card_text = card.get_text(" ", strip=True) if card else ""
                loc_m = re.search(
                    r"\b([A-Z][A-Za-z.'-]+(?:[-\s][A-Z][A-Za-z.'-]+)*,\s*"
                    r"(?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEHINOPST]|"
                    r"N[CDEHJMVY]|O[HKR]|P[ARW]|RI|S[CD]|T[NX]|UT|V[AIT]|W[AIVY]|"
                    r"Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|"
                    r"Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|"
                    r"Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
                    r"Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|"
                    r"New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|"
                    r"Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|"
                    r"Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming))\b",
                    card_text,
                )
                loc_str = loc_m.group(1) if loc_m else None
            jobs.append(
                Job(
                    platform="jobvite",
                    company_slug=slug,
                    company_name=slug,
                    job_id=job_id,
                    title=title,
                    department=None,
                    locations=[loc_str] if loc_str else [],
                    is_remote=None,
                    apply_url=href if href.startswith("http") else f"https://jobs.jobvite.com{href}",
                    posted_at=None,
                    description=None,
                    scraped_at=_now(),
                )
            )
            page_new += 1
        if page_new == 0:
            break
        showing = soup.select_one(".jv-pagination, .pagination, [class*='pagination']")
        total_m = re.search(r"of\s+([\d,]+)", showing.get_text(" ", strip=True)) if showing else None
        if total_m:
            total = int(total_m.group(1).replace(",", ""))
            if len(jobs) >= total:
                break
        page += 1
        if page > 200:
            break
    return jobs


ICIMS_CARD_RE = re.compile(
    r'<li[^>]+class="[^"]*iCIMS_JobCardItem[^"]*"[^>]*>(?P<body>.*?)</li>',
    re.DOTALL | re.IGNORECASE,
)
ICIMS_ANCHOR_RE = re.compile(
    r'<a[^>]+href="(?P<href>https?://[^"]*?/jobs/(?P<id>\d+)/[^"]*?/job[^"]*)"[^>]*'
    r'class="[^"]*iCIMS_Anchor[^"]*"[^>]*>(?P<inner>.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)
ICIMS_TITLE_RE = re.compile(r"<h3[^>]*>(?P<title>.*?)</h3>", re.DOTALL | re.IGNORECASE)
ICIMS_LOCATION_RE = re.compile(
    r'<span[^>]+class="[^"]*sr-only[^"]*field-label[^"]*"[^>]*>\s*Job Locations\s*</span>'
    r"\s*<span[^>]*>\s*(?P<loc>[^<]*?)\s*</span>",
    re.DOTALL | re.IGNORECASE,
)
ICIMS_DATE_RE = re.compile(
    r'<span[^>]+title="(?P<date>\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)"',
    re.IGNORECASE,
)
ICIMS_HEADER_RE = re.compile(
    r"<dt[^>]*>(?P<label_html>.*?)</dt>\s*<dd[^>]*>\s*<span[^>]*>(?P<value>.*?)</span>",
    re.DOTALL | re.IGNORECASE,
)
ICIMS_DESC_RE = re.compile(
    r'<div[^>]+class="[^"]*col-xs-12[^"]*description[^"]*"[^>]*>(?P<desc>.*?)</div>',
    re.DOTALL | re.IGNORECASE,
)
ICIMS_TAG_RE = re.compile(r"<[^>]+>")


def _icims_strip(html_text: str) -> str:
    return html.unescape(ICIMS_TAG_RE.sub(" ", html_text)).strip()


def _icims_header_value(card_body: str, label: str) -> str | None:
    needle = label.lower()
    for tag in ICIMS_HEADER_RE.finditer(card_body):
        if _icims_strip(tag.group("label_html")).lower() == needle:
            return _icims_strip(tag.group("value")) or None
    return None


def fetch_icims(slug: str, session: requests.Session, fetch_details: bool = False, with_descriptions: bool = False) -> list[Job] | None:
    # Host rules: full URL -> used as is; a host label already containing
    # "careers-" (including `careers-`, `uscareers-` and regional variants like
    # `pilot-careers-acme`) is the host itself; any other slug gets "careers-"
    # prepended.
    from urllib.parse import urlparse

    if slug.startswith("http"):
        base = slug.rstrip("/")
        host = urlparse(base).hostname or ""
    elif slug.startswith(("careers-", "uscareers-")) or "-careers-" in slug:
        base = f"https://{slug}.icims.com"
        host = f"{slug}.icims.com"
    else:
        base = f"https://careers-{slug}.icims.com"
        host = f"careers-{slug}.icims.com"
    company = host[:-len(".icims.com")] if host.endswith(".icims.com") else host
    for prefix in ("careers-", "uscareers-"):
        if company.startswith(prefix):
            company = company[len(prefix):]
            break
    company = company.split(".", 1)[0]
    jobs = []
    seen = set()
    for page in range(200):
        r = session.get(
            f"{base}/jobs/search",
            params={"ss": "1", "pr": page, "in_iframe": "1"},
            headers={**UA, "User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        if r.status_code == 404:
            if page == 0:
                return None
            break
        r.raise_for_status()
        page_new = 0
        for card in ICIMS_CARD_RE.finditer(r.text):
            body = card.group("body")
            anchor = ICIMS_ANCHOR_RE.search(body)
            if not anchor:
                continue
            ats_id = anchor.group("id")
            if ats_id in seen:
                continue
            seen.add(ats_id)
            tm = ICIMS_TITLE_RE.search(anchor.group("inner"))
            if not tm:
                continue
            title = _icims_strip(tm.group("title"))
            if not title:
                continue
            loc_m = ICIMS_LOCATION_RE.search(body)
            loc_str = _icims_strip(loc_m.group("loc")) if loc_m else None
            if not loc_str:
                parts = {}
                for tag in ICIMS_HEADER_RE.finditer(body):
                    label = _icims_strip(tag.group("label_html")).lower()
                    value = _icims_strip(tag.group("value"))
                    if not value:
                        continue
                    if "city" in label:
                        parts["city"] = value
                    elif "state" in label or "province" in label:
                        parts["state"] = value
                    elif "country" in label:
                        parts["country"] = value
                if parts:
                    loc_str = ", ".join(parts.get(k) for k in ("city", "state", "country") if parts.get(k))
            date_m = ICIMS_DATE_RE.search(body)
            posted_at = None
            if date_m:
                try:
                    posted_at = datetime.strptime(
                        date_m.group("date").strip(), "%m/%d/%Y %I:%M %p"
                    ).date().isoformat()
                except ValueError:
                    pass
            desc_m = ICIMS_DESC_RE.search(body)
            jobs.append(
                Job(
                    platform="icims",
                    company_slug=slug,
                    company_name=company,
                    job_id=ats_id,
                    title=title,
                    department=_icims_header_value(body, "Category"),
                    locations=[loc_str] if loc_str else [],
                    is_remote=bool(loc_str and "remote" in loc_str.lower()),
                    apply_url=html.unescape(anchor.group("href")),
                    posted_at=posted_at,
                    description=_html_to_text(desc_m.group("desc")) if desc_m else None,
                    scraped_at=_now(),
                )
            )
            page_new += 1
        if page_new == 0:
            break
    return jobs
