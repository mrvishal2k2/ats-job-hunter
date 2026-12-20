"""Shared offline signals helpers: description support, domain normalization, geo inference."""
from __future__ import annotations

import html
import re
from urllib.parse import urlparse

# Platforms whose feeds expose full job descriptions (either in the list feed
# or via run_batch --hydrate-details / scraper --details).
DESCRIPTION_PLATFORMS: frozenset[str] = frozenset(
    {
        "ashby",
        "bamboohr",
        "beisen",
        "careerplug",
        "clearcompany",
        "cornerstone",
        "dayforce",
        "greenhouse",
        "hiringthing",
        "hrmos",
        "join",
        "keka",
        "lever",
        "manatal",
        "oracle",
        "paycom",
        "paylocity",
        "successfactors",
        "personio",
        "pinpoint",
        "recruitee",
        "recruiterbox",
        "smartrecruiters",
        "softgarden",
        "teamtailor",
        "ukg",
        "workable",
        "workday",
        "zohorecruit",
    }
)

# Hosts belonging to ATS vendors, job boards, analytics, or social CDNs rather
# than the employer's own domain.
ATS_HOST_SUFFIXES: tuple[str, ...] = (
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "ashbyhq.com",
    "ashbyprd.com",
    "myworkdayjobs.com",
    "myworkdaysite.com",
    "workday.com",
    "workable.com",
    "bamboohr.com",
    "smartrecruiters.com",
    "icims.com",
    "dayforcehcm.com",
    "ceridian.com",
    "csod.com",
    "jobvite.com",
    "join.com",
    "keka.com",
    "kekahire.com",
    "personio.de",
    "personio.com",
    "pinpointhq.com",
    "recruitee.com",
    "recruitee-cdn.com",
    "recruiterbox.com",
    "trakstar.com",
    "rippling.com",
    "rippling-ats.com",
    "softgarden.io",
    "teamtailor.com",
    "teamtailor-cdn.com",
    "breezy.hr",
    "jazz.co",
    "applytojob.com",
    "gem.com",
    "herp.cloud",
    "herp.jp",
    "herp.careers",
    "careerplug.com",
    "paylocity.com",
    "hireology.com",
    "gupy.io",
    "adp.com",
    "ultipro.com",
    "ukg.com",
    "careers-page.com",
    "manatal.com",
    "recruiteecdn.com",
    "zohorecruit.com",
    "zohorecruit.in",
    "zohorecruit.eu",
    "zohorecruit.com.au",
    "zohorecruit.jp",
    "zohorecruit.sa",
    "zohorecruit.ca",
    "prismhr-hire.com",
    "hiringthing.com",
    "oasisrecruit.com",
    "verahr-hiring.com",
    "gnahiring.com",
    "primepay-recruit.com",
    "hireonthego.com",
    "apply-now.us",
    "exponentats.com",
    "hrmos.co",
    "oraclecloud.com",
    "clearcompany.com",
    "paycomonline.net",
    "paycom.com",
    "isolvedhire.com",
    "applicantpro.com",
    "jobs2web.com",
    "catsone.com",
    "onlyfy.jobs",
    "bizneo.cloud",
    "bizneo.com",
    "zhiye.com",
    "talentio.com",
    "onapply.de",
    "beisen.com",
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "wellfound.com",
    "angel.co",
    "otta.com",
    "builtin.com",
    "ycombinator.com",
    "google.com",
    "googletagmanager.com",
    "googleapis.com",
    "storage.googleapis.com",
    "gstatic.com",
    "cloudflare.com",
    "cloudfront.net",
    "amazonaws.com",
    "azureedge.net",
    "b-cdn.net",
    "fastly.net",
    "w3.org",
    "schema.org",
    "facebook.com",
    "fb.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "github.com",
    "apple.com",
    "cookiebot.com",
    "onetrust.com",
    "sentry.io",
    "datadoghq.com",
    "segment.com",
    "intercom.io",
    "zendesk.com",
    "hubspot.com",
    "hsforms.com",
    "typeform.com",
    "jsdelivr.net",
    "unpkg.com",
    "bootstrapcdn.com",
    "fontawesome.com",
    "gravatar.com",
    "wp.com",
    "vimeo.com",
    "tiktok.com",
    "vercel.app",
    "netlify.app",
    "pages.dev",
    "herokuapp.com",
    "github.io",
    "webflow.io",
    "framer.website",
    "notion.site",
    "zohocdn.com",
    "zoho.com",
    "zoho.eu",
    "zoho.in",
    "typekit.net",
    "applicant-tracking.com",
    "onlyfy.dev",
    "onlyfy.com",
    "onlyfy.net",
    "prescreen.io",
    "ultipro.ca",
    "ultiproservices.com",
    "bstatics.com",
    "arcgis.com",
    "mozilla.org",
    "appspot.com",
    "srcspot.com",
    "appdocs.com",
    "hotjar.com",
    "newrelic.com",
    "sentry-cdn.com",
    "facebook.net",
    "google-analytics.com",
    "grafana.net",
    "windows.net",
    "website-files.com",
    "googlecode.com",
    "datadoghq-browser-agent.com",
    "jinjer.co.jp",
    "box.com",
    "miit.gov.cn",
    "ripplingcdn.com",
    "recruitics.com",
    "note.com",
    "wantedly.com",
    "enable-javascript.com",
    "postimg.cc",
    "phenompeople.com",
    "careerpuck.com",
    "wikimedia.org",
    "wa.me",
    "whatsapp.com",
    "speakerdeck.com",
    "talentbrew.com",
    "ibb.co",
    "imgur.com",
    "zurl.to",
    "i-myrefer.jp",
    "licdn.com",
    "ctfassets.net",
    "amplience.net",
    "acrobat.adobe.com",
    "prtimes.jp",
    "calendly.com",
    "forms.gle",
    "m.me",
    "bit.ly",
    "tinyurl.com",
    "notion.so",
    "zoom.us",
    "googleusercontent.com",
    "imagekit.io",
    "image2url.com",
    "jibecdn.com",
    "q4cdn.com",
    "ldscdn.org",
    "digitaloceanspaces.com",
    "squarespace-cdn.com",
    "wixstatic.com",
    "wpengine.com",
    "sharepoint.com",
    "my.salesforce.com",
    "youtube-nocookie.com",
    "pinterest.com",
    "content-images.computershare.com",
)

_CAREER_SUBDOMAINS: frozenset[str] = frozenset(
    {
        "www",
        "jobs",
        "job",
        "careers",
        "career",
        "apply",
        "hire",
        "hiring",
        "talent",
        "boards",
        "board",
        "join",
        "work",
        "recruiting",
        "recruitment",
    }
)

_MULTI_PART_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.in",
        "org.in",
        "net.in",
        "ac.in",
        "co.jp",
        "ne.jp",
        "or.jp",
        "com.br",
        "com.sg",
        "co.nz",
        "co.za",
        "com.mx",
        "co.il",
        "com.tr",
        "com.hk",
        "com.tw",
        "com.cn",
        "co.kr",
        "com.ar",
        "com.co",
        "com.pl",
        "com.es",
        "com.my",
        "com.ph",
        "com.vn",
    }
)


def is_ats_or_third_party_host(host: str) -> bool:
    h = host.lower().strip(".")
    if not h or "." not in h:
        return True
    return any(h == suffix or h.endswith("." + suffix) for suffix in ATS_HOST_SUFFIXES)


def normalize_domain(raw: str | None) -> str:
    """Return a clean employer domain from a URL or hostname, or '' if ATS/invalid."""
    if not raw:
        return ""
    val = raw.strip()
    if "://" in val:
        host = urlparse(val).hostname or ""
    else:
        host = val.split("/", 1)[0].split(":", 1)[0]
    host = host.lower().strip(".")
    if not host or "." not in host or " " in host:
        return ""
    if is_ats_or_third_party_host(host):
        return ""

    parts = host.split(".")
    if len(parts) >= 3 and parts[0] in _CAREER_SUBDOMAINS:
        tail = ".".join(parts[1:])
        # Never strip down to a bare multi-part public suffix (e.g. jobs.co.uk -> co.uk).
        if tail not in _MULTI_PART_PUBLIC_SUFFIXES and "." in tail:
            host = tail
    return host


def extract_domain_from_jobs(jobs: list) -> str:
    """Infer an employer domain from custom apply_url values when not hosted on an ATS."""
    for job in jobs:
        apply_url = getattr(job, "apply_url", None) or (
            job.get("apply_url") if isinstance(job, dict) else ""
        )
        dom = normalize_domain(apply_url)
        if dom:
            return dom
    return ""


_HREF_RE = re.compile(r'href\s*=\s*["\'](https?://[^"\'\s>]+)["\']', re.I)


def extract_domain_from_html(page_html: str) -> str:
    """Find the first non-ATS external employer website domain in a board HTML page."""
    if not page_html:
        return ""
    for raw_url in _HREF_RE.findall(page_html):
        dom = normalize_domain(html.unescape(raw_url))
        if dom:
            return dom
    return ""


# ---------------------------------------------------------------------------
# Country inference from job location strings
# ---------------------------------------------------------------------------

_EXPLICIT_COUNTRY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("US", re.compile(r"\b(?:united states(?: of america)?|u\.s\.a?\.?|usa)\b", re.I)),
    ("IN", re.compile(r"\bindia\b", re.I)),
    ("GB", re.compile(r"\b(?:united kingdom|u\.k\.?|uk|great britain|england|scotland|wales|northern ireland)\b", re.I)),
    ("DE", re.compile(r"\b(?:germany|deutschland)\b", re.I)),
    ("CA", re.compile(r"\bcanada\b", re.I)),
    ("FR", re.compile(r"\bfrance\b", re.I)),
    ("NL", re.compile(r"\b(?:netherlands|the netherlands|holland|nederland)\b", re.I)),
    ("AU", re.compile(r"\baustralia\b", re.I)),
    ("SG", re.compile(r"\bsingapore\b", re.I)),
    ("JP", re.compile(r"\b(?:japan|日本)\b", re.I)),
    ("IE", re.compile(r"\b(?:ireland|republic of ireland)\b", re.I)),
    ("AE", re.compile(r"\b(?:united arab emirates|u\.a\.e\.?|uae)\b", re.I)),
    ("BR", re.compile(r"\b(?:brazil|brasil)\b", re.I)),
    ("PL", re.compile(r"\b(?:poland|polska)\b", re.I)),
    ("ES", re.compile(r"\b(?:spain|españa|espana)\b", re.I)),
    ("IT", re.compile(r"\b(?:italy|italia)\b", re.I)),
    ("SE", re.compile(r"\b(?:sweden|sverige)\b", re.I)),
    ("CH", re.compile(r"\b(?:switzerland|schweiz|suisse|svizzera)\b", re.I)),
    ("IL", re.compile(r"\bisrael\b", re.I)),
    ("MX", re.compile(r"\b(?:mexico|méxico)\b", re.I)),
    ("PH", re.compile(r"\bphilippines\b", re.I)),
    ("ID", re.compile(r"\bindonesia\b", re.I)),
    ("KR", re.compile(r"\b(?:south korea|republic of korea|korea)\b", re.I)),
    ("CZ", re.compile(r"\b(?:czech republic|czechia)\b", re.I)),
    ("PT", re.compile(r"\bportugal\b", re.I)),
    ("AT", re.compile(r"\b(?:austria|österreich|osterreich)\b", re.I)),
    ("BE", re.compile(r"\b(?:belgium|belgië|belgie|belgique)\b", re.I)),
    ("DK", re.compile(r"\b(?:denmark|danmark)\b", re.I)),
    ("FI", re.compile(r"\b(?:finland|suomi)\b", re.I)),
    ("NO", re.compile(r"\b(?:norway|norge)\b", re.I)),
    ("NZ", re.compile(r"\bnew zealand\b", re.I)),
    ("ZA", re.compile(r"\bsouth africa\b", re.I)),
    ("TW", re.compile(r"\btaiwan\b", re.I)),
    ("HK", re.compile(r"\bhong kong\b", re.I)),
    ("MY", re.compile(r"\bmalaysia\b", re.I)),
    ("TH", re.compile(r"\bthailand\b", re.I)),
    ("VN", re.compile(r"\b(?:vietnam|viet nam)\b", re.I)),
    ("RO", re.compile(r"\bromania\b", re.I)),
    ("UA", re.compile(r"\bukraine\b", re.I)),
    ("CO", re.compile(r"\bcolombia\b", re.I)),
    ("AR", re.compile(r"\bargentina\b", re.I)),
    ("CL", re.compile(r"\bchile\b", re.I)),
    ("TR", re.compile(r"\b(?:turkey|türkiye|turkiye)\b", re.I)),
    ("SA", re.compile(r"\bsaudi arabia\b", re.I)),
    ("LU", re.compile(r"\bluxembourg\b", re.I)),
    ("EE", re.compile(r"\bestonia\b", re.I)),
    ("LT", re.compile(r"\blithuania\b", re.I)),
    ("LV", re.compile(r"\blatvia\b", re.I)),
    ("GR", re.compile(r"\bgreece\b", re.I)),
    ("HU", re.compile(r"\bhungary\b", re.I)),
    ("CN", re.compile(r"\bchina\b", re.I)),
    ("PK", re.compile(r"\bpakistan\b", re.I)),
    ("BD", re.compile(r"\bbangladesh\b", re.I)),
    ("LK", re.compile(r"\bsri lanka\b", re.I)),
    ("NP", re.compile(r"\bnepal\b", re.I)),
    ("NG", re.compile(r"\bnigeria\b", re.I)),
    ("KE", re.compile(r"\bkenya\b", re.I)),
    ("GH", re.compile(r"\bghana\b", re.I)),
    ("EG", re.compile(r"\begypt\b", re.I)),
    ("QA", re.compile(r"\bqatar\b", re.I)),
    ("OM", re.compile(r"\boman\b", re.I)),
    ("BH", re.compile(r"\bbahrain\b", re.I)),
    ("KW", re.compile(r"\bkuwait\b", re.I)),
    ("JO", re.compile(r"\bjordan\b", re.I)),
    ("MU", re.compile(r"\bmauritius\b", re.I)),
    ("BG", re.compile(r"\bbulgaria\b", re.I)),
    ("HR", re.compile(r"\bcroatia\b", re.I)),
    ("SK", re.compile(r"\bslovakia\b", re.I)),
    ("SI", re.compile(r"\bslovenia\b", re.I)),
    ("RS", re.compile(r"\bserbia\b", re.I)),
    ("CY", re.compile(r"\bcyprus\b", re.I)),
    ("MT", re.compile(r"\bmalta\b", re.I)),
    ("IS", re.compile(r"\biceland\b", re.I)),
    ("PE", re.compile(r"\bperu\b", re.I)),
    ("EC", re.compile(r"\becuador\b", re.I)),
    ("UY", re.compile(r"\buruguay\b", re.I)),
    ("CR", re.compile(r"\bcosta rica\b", re.I)),
    ("PA", re.compile(r"\bpanama\b", re.I)),
    ("MA", re.compile(r"\bmorocco\b", re.I)),
    ("TN", re.compile(r"\btunisia\b", re.I)),
]

_US_STATES_FULL_RE = re.compile(
    r"\b(?:alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|"
    r"florida|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|"
    r"maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|"
    r"nebraska|nevada|new hampshire|new jersey|new mexico|new york|north carolina|"
    r"north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|"
    r"south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
    r"wisconsin|wyoming|district of columbia)\b",
    re.I,
)

# Unambiguous US 2-letter state codes when preceded by a comma/space.
# Deliberately excludes codes that collide with country/province codes (CA, IN, DE, CO, ID, PA, etc. handled carefully).
_US_UNAMBIGUOUS_STATE_ABBR_RE = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CT|DC|FL|GA|HI|IA|KS|KY|LA|MA|MD|ME|MI|MN|MO|MS|MT|"
    r"NC|ND|NE|NH|NJ|NM|NV|NY|OH|OK|OR|RI|SC|SD|TN|TX|UT|VA|VT|WA|WI|WV|WY)\b"
)

_CITY_TO_COUNTRY: list[tuple[str, re.Pattern[str]]] = [
    ("IN", re.compile(r"\b(?:bengaluru|bangalore|hyderabad|pune|mumbai|gurugram|gurgaon|noida|chennai|kolkata|new delhi|ahmedabad|kochi|jaipur|chandigarh|indore|coimbatore|thiruvananthapuram|trivandrum|bhubaneswar)\b", re.I)),
    ("US", re.compile(r"\b(?:san francisco|new york|nyc|seattle|austin|boston|chicago|los angeles|san jose|san diego|palo alto|mountain view|sunnyvale|santa clara|menlo park|redwood city|denver|atlanta|boulder|indianapolis|miami|dallas|houston|philadelphia|phoenix|portland|salt lake city|raleigh|durham|minneapolis|detroit|pittsburgh|washington,?\s*d\.?c\.?)\b", re.I)),
    ("GB", re.compile(r"\b(?:edinburgh|bristol|leeds|glasgow|belfast|cardiff)\b", re.I)),
    ("DE", re.compile(r"\b(?:berlin|munich|münchen|munchen|hamburg|frankfurt|köln|koln|cologne|stuttgart|düsseldorf|dusseldorf|leipzig|karlsruhe)\b", re.I)),
    ("CA", re.compile(r"\b(?:toronto|montreal|montréal|waterloo|ottawa|calgary|edmonton|kitchener)\b", re.I)),
    ("JP", re.compile(r"\b(?:tokyo|osaka|kyoto|yokohama|fukuoka|sapporo)\b", re.I)),
    ("IE", re.compile(r"\b(?:cork|galway)\b", re.I)),
    ("NL", re.compile(r"\b(?:amsterdam|rotterdam|utrecht|eindhoven|the hague)\b", re.I)),
    ("AU", re.compile(r"\b(?:sydney|brisbane|perth|adelaide|canberra)\b", re.I)),
    ("CH", re.compile(r"\b(?:zurich|zürich|geneva|genève|basel|lausanne|bern)\b", re.I)),
    ("IL", re.compile(r"\b(?:tel aviv|jerusalem|haifa|herzliya)\b", re.I)),
    ("PL", re.compile(r"\b(?:warsaw|warszawa|krakow|kraków|wroclaw|wrocław|gdansk|gdańsk|poznan|poznań)\b", re.I)),
    ("ES", re.compile(r"\b(?:madrid|barcelona|valencia|seville|sevilla|malaga|málaga)\b", re.I)),
    ("FR", re.compile(r"\b(?:lyon|marseille|toulouse|nice|nantes|bordeaux)\b", re.I)),
    ("IT", re.compile(r"\b(?:milan|milano|rome|roma|turin|torino)\b", re.I)),
    ("SE", re.compile(r"\b(?:stockholm|gothenburg|malmö|malmo)\b", re.I)),
    ("DK", re.compile(r"\bcopenhagen\b", re.I)),
    ("NO", re.compile(r"\boslo\b", re.I)),
    ("FI", re.compile(r"\bhelsinki\b", re.I)),
    ("AT", re.compile(r"\bvienna\b", re.I)),
    ("BE", re.compile(r"\b(?:brussels|antwerp|ghent)\b", re.I)),
    ("PT", re.compile(r"\b(?:lisbon|lisboa|porto)\b", re.I)),
    ("CZ", re.compile(r"\bprague\b", re.I)),
    ("AE", re.compile(r"\b(?:dubai|abu dhabi)\b", re.I)),
    ("BR", re.compile(r"\b(?:são paulo|sao paulo|rio de janeiro|belo horizonte)\b", re.I)),
    ("MX", re.compile(r"\b(?:mexico city|ciudad de méxico|monterrey|guadalajara)\b", re.I)),
    ("AR", re.compile(r"\bbuenos aires\b", re.I)),
    ("CO", re.compile(r"\b(?:bogotá|bogota|medellín|medellin)\b", re.I)),
    ("PH", re.compile(r"\b(?:manila|cebu|makati|taguig)\b", re.I)),
    ("ID", re.compile(r"\bjakarta\b", re.I)),
    ("KR", re.compile(r"\bseoul\b", re.I)),
    ("MY", re.compile(r"\bkuala lumpur\b", re.I)),
    ("VN", re.compile(r"\b(?:ho chi minh|hanoi)\b", re.I)),
    ("TW", re.compile(r"\btaipei\b", re.I)),
    ("NZ", re.compile(r"\b(?:auckland|wellington)\b", re.I)),
    ("ZA", re.compile(r"\b(?:cape town|johannesburg)\b", re.I)),
    ("RO", re.compile(r"\bbucharest\b", re.I)),
]

_LONDON_RE = re.compile(r"\blondon\b", re.I)
_PARIS_RE = re.compile(r"\bparis\b", re.I)
_DUBLIN_RE = re.compile(r"\bdublin\b", re.I)
_MANCHESTER_RE = re.compile(r"\bmanchester\b", re.I)
_BIRMINGHAM_RE = re.compile(r"\bbirmingham\b", re.I)
_MELBOURNE_RE = re.compile(r"\bmelbourne\b", re.I)
_VANCOUVER_RE = re.compile(r"\bvancouver\b", re.I)
_CA_PROVINCE_RE = re.compile(r",\s*(?:ON|BC|QC|AB|MB|SK|NS|NB)\b")
_IND_ISO3_RE = re.compile(r"(?:^|,\s*)IND(?:\s*,|$)")
_US_EXPLICIT_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s+-\s+)(?:us|usa|u\.s\.a?\.?|united states(?: of america)?)\s*$",
    re.I,
)
_US_IN_STATE_RE = re.compile(r",\s*IN,\s*(?:us|usa|u\.s\.a?\.?|united states(?: of america)?)\s*$", re.I)
_MULTI_OFFICE_SPLIT_RE = re.compile(r"\s*[/;|]\s*")


def _infer_countries_from_segment(seg: str) -> set[str]:
    seg = seg.strip()
    if not seg:
        return set()
    has_us_state = bool(
        _US_STATES_FULL_RE.search(seg)
        or _US_UNAMBIGUOUS_STATE_ABBR_RE.search(seg)
        or _US_IN_STATE_RE.search(seg)
    )
    has_us_suffix = bool(_US_EXPLICIT_SUFFIX_RE.search(seg))
    # Explicit single-country US addresses like "Brazil, IN, US", "Peru, NY, US",
    # "New Delhi, NY, US", or "Dublin, OH, US" contain US towns named after
    # foreign countries or cities; do not emit non-US codes for them.
    if has_us_suffix and has_us_state:
        return {"US"}

    hits: set[str] = set()
    for code, pat in _EXPLICIT_COUNTRY_PATTERNS:
        if pat.search(seg):
            hits.add(code)
    if _IND_ISO3_RE.search(seg):
        hits.add("IN")

    if has_us_state or has_us_suffix:
        hits.add("US")

    is_ca = "CA" in hits or bool(_CA_PROVINCE_RE.search(seg))
    is_us = "US" in hits

    for code, pat in _CITY_TO_COUNTRY:
        if pat.search(seg):
            hits.add(code)

    if _LONDON_RE.search(seg) and not (is_ca or is_us):
        hits.add("GB")
    if _PARIS_RE.search(seg) and not is_us:
        hits.add("FR")
    if _DUBLIN_RE.search(seg) and not is_us:
        hits.add("IE")
    if _MANCHESTER_RE.search(seg) and not is_us:
        hits.add("GB")
    if _BIRMINGHAM_RE.search(seg) and not is_us:
        hits.add("GB")
    if _MELBOURNE_RE.search(seg) and not is_us:
        hits.add("AU")
    if _VANCOUVER_RE.search(seg) and not is_us:
        hits.add("CA")

    return hits


def infer_countries_from_location(loc: str) -> set[str]:
    """Infer ISO-3166 alpha-2 country codes from a single location string."""
    if not loc:
        return set()
    hits: set[str] = set()
    for seg in _MULTI_OFFICE_SPLIT_RE.split(loc):
        hits.update(_infer_countries_from_segment(seg))
    return hits


def infer_countries(locations: list[str]) -> list[str]:
    """Return sorted unique inferred ISO-2 country codes across a list of locations."""
    found: set[str] = set()
    for loc in locations:
        found.update(infer_countries_from_location(loc))
    return sorted(found)
