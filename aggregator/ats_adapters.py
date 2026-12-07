from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
import hashlib
import http.client
import http.cookiejar
import json
import os
import random
import re
import ssl
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener, urlopen

import certifi

USER_AGENT = os.environ.get(
    "AGGREGATOR_USER_AGENT", "job-posting-aggregator/1.0 (+https://github.com/)"
)

_SSL_CTX = ssl.create_default_context(cafile=certifi.where())


class AtsFetchError(Exception):
    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


@dataclass
class Job:
    id: str
    title: str
    company: str
    location: str
    url: str
    published_at: str
    updated_at: str
    timestamp_source: str
    department: str
    description: str
    ats: str
    board_slug: str = ""
    canonical_apply_url: str = ""


def fetch_json(url: str, *, method: str = "GET", timeout: int = 20) -> Any:
    request = Request(
        url,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urlopen(request, timeout=timeout, context=_SSL_CTX) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            body = response.read().decode(charset, errors="replace")
    except HTTPError as exc:
        raise AtsFetchError(f"HTTP {exc.code} for {url}", http_status=exc.code) from exc
    except URLError as exc:
        raise AtsFetchError(f"{exc.reason} for {url}") from exc
    except TimeoutError as exc:
        raise AtsFetchError(f"Timeout fetching {url}") from exc
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        raise AtsFetchError(f"Read error for {url}: {exc}") from exc

    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise AtsFetchError(f"Non-JSON response from {url}") from exc


def fetch_text(url: str, *, method: str = "GET", timeout: int = 20) -> str:
    """Fetch a URL and return the raw response body as text.

    Mirrors fetch_json (headers, error mapping) but for
    HTML/text endpoints such as server-rendered career sites that do not
    expose a JSON API. Used by the TalentBrew adapter.
    """
    request = Request(
        url,
        method=method,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urlopen(request, timeout=timeout, context=_SSL_CTX) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(charset, errors="replace")
    except HTTPError as exc:
        raise AtsFetchError(f"HTTP {exc.code} for {url}", http_status=exc.code) from exc
    except URLError as exc:
        raise AtsFetchError(f"{exc.reason} for {url}") from exc
    except TimeoutError as exc:
        raise AtsFetchError(f"Timeout fetching {url}") from exc
    except (http.client.HTTPException, ConnectionError, OSError) as exc:
        raise AtsFetchError(f"Read error for {url}: {exc}") from exc


def normalize_iso_date(value: Any) -> str:
    """Normalize a date string to a zero-padded ISO date (YYYY-MM-DD).

    Handles full ISO datetimes, trailing Z, and non-padded forms such as
    '2026-6-9' that TalentBrew JSON-LD emits, which datetime.fromisoformat
    cannot parse directly. Returns '' if unparseable.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(candidate).date().isoformat()
    except ValueError:
        pass
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        try:
            return datetime(
                int(match.group(1)), int(match.group(2)), int(match.group(3))
            ).date().isoformat()
        except ValueError:
            return ""
    return ""


AGGREGATOR_ATS: set[str] = {"remotive"}


def is_aggregator_endpoint(endpoint: dict[str, Any]) -> bool:
    if endpoint.get("is_aggregator") is True:
        return True
    if str(endpoint.get("ats", "")).lower() in AGGREGATOR_ATS:
        return True
    return False


def fetch_jobs(endpoint: dict[str, Any], *, timeout: int = 20) -> list[Job]:
    ats = str(endpoint.get("ats", "")).lower()
    if ats == "greenhouse":
        return GreenhouseAdapter(endpoint).fetch(timeout=timeout)
    if ats == "lever":
        return LeverAdapter(endpoint).fetch(timeout=timeout)
    if ats == "ashby":
        return AshbyAdapter(endpoint).fetch(timeout=timeout)
    if ats == "remotive":
        return RemotiveAdapter(endpoint).fetch(timeout=timeout)
    if ats == "smartrecruiters":
        return SmartRecruitersAdapter(endpoint).fetch(timeout=timeout)
    if ats in {"talentbrew", "phenom"}:
        return TalentBrewAdapter(endpoint).fetch(timeout=timeout)
    if ats == "workday":
        return WorkdayAdapter(endpoint).fetch(timeout=timeout)
    if ats == "neogov":
        from ats_adapter_neogov import NeogovAdapter  # lazy: avoids circular import
        return NeogovAdapter(endpoint).fetch(timeout=timeout)
    if ats == "usajobs":
        from ats_adapter_usajobs import UsajobsAdapter  # lazy: avoids circular import
        return UsajobsAdapter(endpoint).fetch(timeout=timeout)
    if ats in {"oracle_hcm", "oracle"}:
        return OracleHcmAdapter(endpoint).fetch(timeout=timeout)
    raise AtsFetchError(f"Unsupported ATS: {endpoint.get('ats')}")


def strip_html(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<br\s*/?>", "\n", text)
    text = re.sub(r"(?s)</p\s*>", "\n", text)
    text = re.sub(r"(?s)<.*?>", " ", text)
    text = unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("name", "text", "title", "label"):
            if value.get(key):
                return str(value[key]).strip()
        return " ".join(as_text(v) for v in value.values() if as_text(v)).strip()
    if isinstance(value, list):
        return "; ".join(as_text(item) for item in value if as_text(item)).strip()
    return str(value).strip()


def join_unique(parts: list[Any]) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        text = as_text(part)
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return "; ".join(out)


def epoch_ms_to_iso(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        seconds = int(value) / 1000
    except (TypeError, ValueError):
        return ""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def add_query_param(url: str, key: str, value: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query[key] = value
    return urlunparse(parsed._replace(query=urlencode(query)))


class GreenhouseAdapter:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint

    def fetch(self, *, timeout: int) -> list[Job]:
        url = add_query_param(str(self.endpoint["api_url"]), "content", "true")
        data = fetch_json(
            url, method=str(self.endpoint.get("method", "GET")), timeout=timeout
        )
        jobs = data.get("jobs", []) if isinstance(data, dict) else []
        return [self._normalize(job) for job in jobs if isinstance(job, dict)]

    def _normalize(self, job: dict[str, Any]) -> Job:
        location = as_text(job.get("location"))
        department = join_unique(job.get("departments", []))
        slug = str(self.endpoint.get("slug", ""))
        job_id = str(
            job.get("id")
            or job.get("internal_job_id")
            or job.get("absolute_url")
            or ""
        )
        canonical_url = as_text(job.get("absolute_url"))
        if not canonical_url and slug and job_id:
            # Fallback only: Greenhouse migrated many boards from
            # boards.greenhouse.io to job-boards.greenhouse.io. absolute_url
            # reflects the live domain; this hardcoded legacy pattern caused
            # a URL mismatch downstream because the constructed URL no
            # longer matched the page the browser actually landed on.
            canonical_url = f"https://boards.greenhouse.io/{slug}/jobs/{job_id}"
        return Job(
            id=job_id,
            title=as_text(job.get("title")),
            company=as_text(job.get("company_name"))
            or str(self.endpoint.get("company", "")),
            location=location,
            url=as_text(job.get("absolute_url")),
            published_at=as_text(job.get("first_published")),
            updated_at=as_text(job.get("updated_at")),
            timestamp_source="first_published" if job.get("first_published") else "",
            department=department,
            description=strip_html(job.get("content")),
            ats="greenhouse",
            board_slug=slug,
            canonical_apply_url=canonical_url,
        )


class LeverAdapter:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint

    def fetch(self, *, timeout: int) -> list[Job]:
        data = fetch_json(
            str(self.endpoint["api_url"]),
            method=str(self.endpoint.get("method", "GET")),
            timeout=timeout,
        )
        jobs = data if isinstance(data, list) else []
        return [self._normalize(job) for job in jobs if isinstance(job, dict)]

    def _normalize(self, job: dict[str, Any]) -> Job:
        categories = (
            job.get("categories") if isinstance(job.get("categories"), dict) else {}
        )
        location_parts = [
            categories.get("location"),
            categories.get("allLocations"),
            job.get("country"),
            job.get("workplaceType"),
        ]
        description = join_unique(
            [
                job.get("descriptionPlain"),
                job.get("descriptionBodyPlain"),
                job.get("additionalPlain"),
                strip_html(job.get("description")),
                strip_html(job.get("descriptionBody")),
                strip_html(job.get("additional")),
            ]
        )
        created_at = epoch_ms_to_iso(job.get("createdAt"))
        updated_at = epoch_ms_to_iso(job.get("updatedAt"))
        return Job(
            id=str(job.get("id") or job.get("hostedUrl") or ""),
            title=as_text(job.get("text")),
            company=str(self.endpoint.get("company", "")),
            location=join_unique(location_parts),
            url=as_text(job.get("hostedUrl") or job.get("applyUrl")),
            published_at=created_at,
            updated_at=updated_at,
            timestamp_source="createdAt" if created_at else "",
            department=as_text(categories.get("team")),
            description=description,
            ats="lever",
        )


class AshbyAdapter:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint

    def fetch(self, *, timeout: int) -> list[Job]:
        data = fetch_json(
            str(self.endpoint["api_url"]),
            method=str(self.endpoint.get("method", "GET")),
            timeout=timeout,
        )
        jobs = data.get("jobs", []) if isinstance(data, dict) else []
        return [self._normalize(job) for job in jobs if isinstance(job, dict)]

    def _normalize(self, job: dict[str, Any]) -> Job:
        location_parts = [
            job.get("location"),
            job.get("secondaryLocations"),
            "Remote" if job.get("isRemote") else "",
            job.get("workplaceType"),
        ]
        description = as_text(job.get("descriptionPlain")) or strip_html(
            job.get("descriptionHtml")
        )
        department = join_unique([job.get("department"), job.get("team")])
        return Job(
            id=str(job.get("id") or job.get("jobUrl") or ""),
            title=as_text(job.get("title")),
            company=str(self.endpoint.get("company", "")),
            location=join_unique(location_parts),
            url=as_text(job.get("jobUrl") or job.get("applyUrl")),
            published_at=as_text(job.get("publishedAt")),
            updated_at=as_text(job.get("updatedAt")),
            timestamp_source="publishedAt" if job.get("publishedAt") else "",
            department=department,
            description=description,
            ats="ashby",
        )


class SmartRecruitersAdapter:
    API_BASE = "https://api.smartrecruiters.com/v1/companies"

    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        self.slug = str(endpoint.get("slug") or endpoint.get("company", ""))

    def fetch(self, *, timeout: int) -> list[Job]:
        all_jobs: list[dict[str, Any]] = []
        offset = 0
        page_limit = 100
        max_pages = 50
        max_total = 2500
        for _ in range(max_pages):
            url = f"{self.API_BASE}/{self.slug}/postings?offset={offset}&limit={page_limit}"
            data = fetch_json(url, timeout=timeout)
            content = data.get("content", [])
            if not content:
                break
            all_jobs.extend(content)
            total = int(data.get("totalFound") or 0)
            offset += len(content)
            if offset >= total or offset >= max_total:
                break
        return [self._normalize(job) for job in all_jobs if isinstance(job, dict)]

    def _normalize(self, job: dict[str, Any]) -> Job:
        location_data = (
            job.get("location") if isinstance(job.get("location"), dict) else {}
        )
        location_parts = [
            as_text(location_data.get("city")),
            as_text(location_data.get("region")),
            as_text(location_data.get("country")),
        ]
        remote_tag = ""
        if location_data.get("remote"):
            remote_tag = "Remote"
        elif location_data.get("hybrid"):
            remote_tag = "Hybrid"
        location_parts.append(remote_tag)

        company_data = (
            job.get("company") if isinstance(job.get("company"), dict) else {}
        )
        company_name = as_text(company_data.get("name")) or str(
            self.endpoint.get("company", "")
        )

        department_data = (
            job.get("department") if isinstance(job.get("department"), dict) else {}
        )
        department = as_text(department_data.get("label"))

        employment_type = ""
        emp_data = (
            job.get("typeOfEmployment")
            if isinstance(job.get("typeOfEmployment"), dict)
            else {}
        )
        if emp_data.get("label"):
            employment_type = as_text(emp_data.get("label"))

        job_id = str(job.get("id") or job.get("uuid") or "")
        posting_url = as_text(job.get("postingUrl") or job.get("applyUrl") or "")
        if not posting_url and job_id:
            title_slug = re.sub(
                r"[^a-z0-9]+", "-", str(job.get("name", "")).lower()
            ).strip("-")
            posting_url = (
                f"https://jobs.smartrecruiters.com/{self.slug}/{job_id}-{title_slug}"
            )

        published_at = as_text(job.get("releasedDate"))

        exp_data = (
            job.get("experienceLevel")
            if isinstance(job.get("experienceLevel"), dict)
            else {}
        )
        experience = as_text(exp_data.get("label"))

        func_data = job.get("function") if isinstance(job.get("function"), dict) else {}
        function_label = as_text(func_data.get("label"))

        ind_data = job.get("industry") if isinstance(job.get("industry"), dict) else {}
        industry_label = as_text(ind_data.get("label"))

        desc_parts = [employment_type, experience, function_label, industry_label]
        description = join_unique([p for p in desc_parts if p])

        return Job(
            id=job_id,
            title=as_text(job.get("name")),
            company=company_name,
            location=join_unique(location_parts),
            url=posting_url,
            published_at=published_at,
            updated_at=published_at,
            timestamp_source="releasedDate" if published_at else "",
            department=department,
            description=description,
            ats="smartrecruiters",
        )


class RemotiveAdapter:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint

    def fetch(self, *, timeout: int) -> list[Job]:
        data = fetch_json(
            str(self.endpoint["api_url"]),
            method=str(self.endpoint.get("method", "GET")),
            timeout=timeout,
        )
        jobs = data.get("jobs", []) if isinstance(data, dict) else []
        return [self._normalize(job) for job in jobs if isinstance(job, dict)]

    def _normalize(self, job: dict[str, Any]) -> Job:
        location = as_text(job.get("candidate_required_location"))
        published = as_text(job.get("publication_date"))
        return Job(
            id=str(job.get("id") or job.get("url") or ""),
            title=as_text(job.get("title")),
            company=as_text(job.get("company_name"))
            or str(self.endpoint.get("company", "")),
            location=location,
            url=as_text(job.get("url")),
            published_at=published,
            updated_at=published,
            timestamp_source="publication_date" if published else "",
            department=as_text(job.get("category")),
            description=strip_html(job.get("description")),
            ats="remotive",
        )


# International location tokens. Used ONLY to avoid spending the detail-fetch
# budget on listings that are obviously outside the US. This is a politeness /
# request-budget guard, NOT the authoritative location filter -- ats_filters.py
# (driven by config/filters.yaml) remains the source of truth for ALLOW/SKIP.
DEFAULT_INTL_TOKENS: tuple[str, ...] = (
    "philippines", "manila", "metro manila", "cebu", "makati", "quezon",
    "muntinlupa", "muntinglupa", "taguig", "pasig", "mandaluyong", "visayas",
    "calabarzon", "hyderabad", "bengaluru", "bangalore", "gurgaon",
    "gurugram", "noida", "chennai", "pune", "telangana", "karnataka",
    "haryana", "uttar pradesh", "brazil", "sao paulo", "costa rica",
)


class TalentBrewAdapter:
    """Radancy TalentBrew career sites (e.g. UnitedHealth Group / Optum).

    Unlike the JSON ATS adapters, TalentBrew serves server-rendered HTML. The
    search page lists jobs (title, 7-digit req, location, detail href); each
    detail page embeds a JSON-LD ``JobPosting`` with datePosted, description,
    and baseSalary. So this adapter works in two phases: a cheap listing scrape
    across the configured keyword queries, then a budgeted detail-page
    enrichment pass for the survivors to obtain posting date and description.

    This is a PARTIAL-BOARD source: it pulls keyword-scoped recent slices, not
    the company's entire board. The matching endpoint MUST set
    ``"partial_board": true`` so the poller opts it out of board-absence
    removal/expiry and lets these leads age out via the normal 21-day stale
    rule instead.

    Endpoint config (under the ``talentbrew`` key):
        queries: list of {"keywords": str, "location": str}
        max_pages: pages to pull per query (default 1, 15 listings/page)
        max_detail_fetches: cap on detail-page fetches per run (default 30)
        sort: TalentBrew sort param (default "date")
        enrich: whether to fetch detail pages for dates/descriptions (default True)
        request_delay_seconds: politeness delay between requests (default 0.5)
        skip_location_tokens: override the international skip list
    """

    DEFAULT_BASE = "https://careers.unitedhealthgroup.com"
    DEFAULT_SEARCH = "https://careers.unitedhealthgroup.com/search-jobs"

    _ANCHOR_RE = re.compile(
        r'<a\b[^>]*href="(?P<href>/job/[^"]+)"[^>]*>(?P<inner>.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    _TITLE_RE = re.compile(r"<h2\b[^>]*>(?P<t>.*?)</h2>", re.IGNORECASE | re.DOTALL)
    _REQ_RE = re.compile(
        r'class="[^"]*\bjob-id\b[^"]*"[^>]*>\s*(?P<r>\d{6,9})', re.IGNORECASE
    )
    _LOC_RE = re.compile(
        r'class="[^"]*\bjob-location\b[^"]*"[^>]*>(?P<l>.*?)</span>',
        re.IGNORECASE | re.DOTALL,
    )
    _LD_RE = re.compile(
        r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
        re.IGNORECASE | re.DOTALL,
    )
    # Simpler Radancy TalentBrew list variant seen on Mayo Clinic and
    # CommonSpirit: no job-id span (their job ids run 11 digits, outside the
    # 6-9 digit range _REQ_RE expects), so the primary UHG-style parse below
    # yields nothing. The job id lives in the href itself
    # (/job/{location-slug}/{title-slug}/{orgId}/{jobId}). Two sub-shapes
    # are both real: Mayo nests an <h2> title and a <span class="job-location">
    # inside the anchor (same as UHG, just without the job-id span);
    # CommonSpirit's anchor is plain title text with no nested markup at
    # all. _parse_listings_simple below handles both.
    _SIMPLE_JOB_HREF_RE = re.compile(
        r'^/job/(?P<loc_slug>[^/]+)/(?P<title_slug>[^/]+)/(?P<org_id>\d{4,6})'
        r'/(?P<job_id>\d{8,})(?:[/?#].*)?$',
        re.IGNORECASE,
    )
    # Radancy renders a personalized "Jobs for you" / "Top Matches for You"
    # recommendations module further down the search-results page, using
    # the same /job/ href shape but unrelated to the query keywords. Cut
    # the page off at this marker before scanning for listings so those
    # recommendations don't get parsed in as if they matched the search.
    _RECOMMENDED_MODULE_MARKER = 'data-personalized="true"'

    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        cfg = endpoint.get("talentbrew") or {}
        self.cfg = cfg
        self.base = str(endpoint.get("base_url") or self.DEFAULT_BASE).rstrip("/")
        self.search_url = str(endpoint.get("api_url") or self.DEFAULT_SEARCH)
        self.company = str(endpoint.get("company") or "")
        self.queries = cfg.get("queries") or [
            {"keywords": "tech support", "location": "United States"}
        ]
        self.max_pages = max(1, int(cfg.get("max_pages", 1)))
        self.max_detail_fetches = int(cfg.get("max_detail_fetches", 30))
        self.sort = str(cfg.get("sort", "date"))
        self.enrich = bool(cfg.get("enrich", True))
        self.request_delay = float(cfg.get("request_delay_seconds", 0.5))
        self.skip_location_tokens = tuple(
            str(t).lower()
            for t in (cfg.get("skip_location_tokens") or DEFAULT_INTL_TOKENS)
        )

    def _listing_url(self, keywords: str, location: str, page: int) -> str:
        params = {"k": keywords, "l": location, "sort": self.sort}
        if page > 1:
            params["p"] = str(page)
        separator = "&" if urlparse(self.search_url).query else "?"
        return f"{self.search_url}{separator}{urlencode(params)}"

    def _looks_international(self, location: str) -> bool:
        loc = (location or "").lower()
        return any(token in loc for token in self.skip_location_tokens)

    def _parse_listings(self, html_text: str) -> list[dict[str, str]]:
        """Parse a TalentBrew search-results page into listing items.

        Tries the UnitedHealth Group markup variant first (job-id span + h2
        title inside each /job/ anchor). If that yields nothing, falls back
        to the simpler variant used by Mayo Clinic and CommonSpirit, where
        the anchor carries only plain title text and the job id is embedded
        in the href.
        """
        items = self._parse_listings_uhg(html_text)
        if items:
            return items
        return self._parse_listings_simple(html_text)

    def _parse_listings_uhg(self, html_text: str) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        for match in self._ANCHOR_RE.finditer(html_text):
            inner = match.group("inner")
            req_match = self._REQ_RE.search(inner)
            title_match = self._TITLE_RE.search(inner)
            if not req_match or not title_match:
                continue
            title = strip_html(title_match.group("t"))
            if not title:
                continue
            loc_match = self._LOC_RE.search(inner)
            location = strip_html(loc_match.group("l")) if loc_match else ""
            href = match.group("href")
            url = href if href.startswith("http") else self.base + href
            items.append(
                {
                    "req": req_match.group("r"),
                    "title": title,
                    "location": location,
                    "url": url,
                }
            )
        return items

    def _parse_listings_simple(self, html_text: str) -> list[dict[str, str]]:
        marker_pos = html_text.find(self._RECOMMENDED_MODULE_MARKER)
        scoped_html = html_text[:marker_pos] if marker_pos != -1 else html_text
        items: list[dict[str, str]] = []
        for match in self._ANCHOR_RE.finditer(scoped_html):
            href = match.group("href")
            href_match = self._SIMPLE_JOB_HREF_RE.match(href)
            if not href_match:
                continue
            inner = match.group("inner")
            # Mayo nests an <h2> title inside the anchor; CommonSpirit's
            # anchor inner text IS the title with nothing else nested.
            title_match = self._TITLE_RE.search(inner)
            title = strip_html(title_match.group("t")) if title_match else strip_html(inner)
            if not title:
                continue
            # Mayo also nests a job-location span alongside the h2; when
            # it's absent (CommonSpirit), fall back to the href's
            # location-slug as a lowercase hint (enrichment fills in the
            # precise location for survivors).
            loc_match = self._LOC_RE.search(inner)
            if loc_match:
                location = strip_html(loc_match.group("l"))
            else:
                location = href_match.group("loc_slug").replace("-", " ").lower()
            url = href if href.startswith("http") else self.base + href
            items.append(
                {
                    "req": href_match.group("job_id"),
                    "title": title,
                    "location": location,
                    "url": url,
                }
            )
        return items

    def _salary_text(self, base_salary: Any) -> str:
        if not isinstance(base_salary, dict):
            return ""
        value = base_salary.get("value")
        if not isinstance(value, dict):
            return ""
        low = value.get("minValue") or value.get("value")
        high = value.get("maxValue") or value.get("value")
        unit = str(value.get("unitText") or "").upper()
        currency = str(base_salary.get("currency") or "").strip()
        try:
            low_f = float(low) if low not in (None, "") else None
            high_f = float(high) if high not in (None, "") else None
        except (TypeError, ValueError):
            return ""
        if low_f is None and high_f is None:
            return ""
        # Normalize hourly to an approximate annual band so the comp parser and
        # stepping-stone scorer can reason about it (2080 work hours/year).
        if unit == "HOUR":
            if low_f is not None:
                low_f *= 2080
            if high_f is not None:
                high_f *= 2080
        if low_f is not None and high_f is not None and high_f >= low_f:
            return f"Compensation: ${low_f:,.0f} - ${high_f:,.0f} per year"
        single = low_f if low_f is not None else high_f
        return f"Compensation: ${single:,.0f} per year"

    def _parse_detail(self, html_text: str) -> tuple[str, str]:
        for block in self._LD_RE.findall(html_text):
            data = self._safe_json(block)
            if data is None:
                continue
            for obj in data if isinstance(data, list) else [data]:
                if not isinstance(obj, dict) or obj.get("@type") != "JobPosting":
                    continue
                published_at = normalize_iso_date(obj.get("datePosted"))
                description = strip_html(obj.get("description"))
                salary = self._salary_text(obj.get("baseSalary"))
                if salary:
                    description = (description + "\n\n" + salary).strip()
                return published_at, description
        return "", ""

    @staticmethod
    def _safe_json(block: str) -> Any:
        try:
            return json.loads(block)
        except (json.JSONDecodeError, ValueError):
            return None

    def fetch(self, *, timeout: int) -> list[Job]:
        listings: dict[str, dict[str, str]] = {}
        order: list[str] = []
        for query in self.queries:
            keywords = str(query.get("keywords", "")).strip()
            location = str(query.get("location", "United States")).strip()
            if not keywords:
                continue
            for page in range(1, self.max_pages + 1):
                url = self._listing_url(keywords, location, page)
                try:
                    html_text = fetch_text(url, timeout=timeout)
                except AtsFetchError:
                    break
                page_items = self._parse_listings(html_text)
                if not page_items:
                    break
                for item in page_items:
                    req = item["req"]
                    if req and req not in listings:
                        listings[req] = item
                        order.append(req)
                if self.request_delay:
                    time.sleep(self.request_delay)

        jobs: list[Job] = []
        detail_fetches = 0
        for req in order:
            item = listings[req]
            published_at = ""
            description = ""
            should_enrich = (
                self.enrich
                and detail_fetches < self.max_detail_fetches
                and not self._looks_international(item["location"])
            )
            if should_enrich:
                detail_fetches += 1
                try:
                    detail_html = fetch_text(item["url"], timeout=timeout)
                    published_at, description = self._parse_detail(detail_html)
                except AtsFetchError:
                    pass
                if self.request_delay:
                    time.sleep(self.request_delay)
            jobs.append(
                Job(
                    id=req,
                    title=item["title"],
                    company=self.company,
                    location=item["location"],
                    url=item["url"],
                    published_at=published_at,
                    updated_at=published_at,
                    timestamp_source="datePosted" if published_at else "",
                    department="",
                    description=description,
                    ats="talentbrew",
                )
            )
        return jobs


# Workday exposes a "current real browser User-Agent" as normal traffic per
# the API mechanics this adapter follows; it is a fixed, non-rotating value,
# not evasion (hard safety rule 6 forbids rotation/evasion, not a realistic
# static header).
WORKDAY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Politeness jitter between consecutive requests to the same Workday tenant
# (hard safety rule 2). This is a fixed range, not a per-tenant tuning knob,
# so it lives as a module constant rather than source config. Tests
# monkeypatch _workday_jitter_sleep to a no-op.
WORKDAY_JITTER_RANGE: tuple[float, float] = (1.0, 4.0)


def _workday_jitter_sleep() -> None:
    time.sleep(random.uniform(*WORKDAY_JITTER_RANGE))


def _stable_hash(text: str) -> str:
    """Deterministic short id for a piece of text, stable across processes.

    Used as a job-id fallback when a Workday posting has neither a
    jobReqId (detail) nor a bulletFields req id (list); Python's built-in
    hash() is randomized per process (PYTHONHASHSEED) so it cannot be used
    for a dedupe key that must stay stable across polls.
    """
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


_WORKDAY_DAYS_AGO_RE = re.compile(r"posted\s+(\d+)(\+)?\s+days?\s+ago", re.IGNORECASE)


def parse_workday_relative_date(text: Any, *, now: datetime | None = None) -> str:
    """Convert a Workday relative posting-date string to an approximate ISO date.

    Handles "Posted Today", "Posted Yesterday", "Posted N Days Ago", and the
    open-ended "Posted 30+ Days Ago" (mapped to 31 days, since Workday stops
    counting precisely past that point). Returns "" if the text does not
    match a recognized pattern.
    """
    value = as_text(text).lower()
    if not value:
        return ""
    now = now or datetime.now(timezone.utc)
    if "today" in value:
        return now.date().isoformat()
    if "yesterday" in value:
        return (now - timedelta(days=1)).date().isoformat()
    match = _WORKDAY_DAYS_AGO_RE.search(value)
    if match:
        days = int(match.group(1))
        if match.group(2):  # open-ended "30+" form
            days += 1
        return (now - timedelta(days=days)).date().isoformat()
    return ""


class WorkdayAdapter:
    """Workday CXS JSON API, a discovery-only partial-board adapter.

    Workday (myworkdayjobs.com) exposes the unauthenticated JSON API its own
    career pages use: a POST search endpoint returning a page of postings,
    and a GET detail endpoint per posting. Some tenants gate the search POST
    behind a session cookie obtained from a plain GET of the career site
    landing page first, so this adapter keeps a per-fetch cookie jar seeded
    by one landing GET and discards it when the fetch call returns.

    Safety is the point of this adapter, not a nicety: commercial bot
    mitigation shares reputation across sites, so a runaway Workday poll can
    get the polling IP challenged everywhere. Every request this adapter
    makes counts against a per-tenant per-poll ceiling, is jittered, and on
    any sign of a bot challenge (403, 429, or a non-JSON response where JSON
    was expected) the whole tenant is aborted for that run rather than
    retried. Aborting raises AtsFetchError, which the poller already routes
    through its existing per-endpoint backoff machinery like every other
    adapter; this adapter adds no retry logic of its own.

    This is a PARTIAL-BOARD source like TalentBrewAdapter: it pulls
    keyword-scoped recent slices via the configured queries, never the
    tenant's full board, so the matching source entry MUST set
    "partial_board": true so the poller skips board-absence removal/expiry
    for it; such leads age out via the normal 21-day stale rule instead.

    Endpoint config (under the "workday" key):
        tenant: Workday tenant slug, e.g. "bannerhealth"
        host: Workday pod host, e.g. "wd1", "wd5", "wd108"
        site: career site slug, e.g. "Careers"
        queries: list of search strings, e.g. ["support", "help desk"]
        applied_facets: optional dict passed through as appliedFacets
        max_pages: list pages to pull per query (default 2)
        max_detail_fetches: cap on detail-page fetches per run (default 15)
        min_poll_interval_hours: minimum hours between polls of this tenant
            (default 12). Enforced by ats_poller.py, not by this
            adapter, since it needs state that persists across separate
            fetch() calls (poller_state.json); this class only reads
            min_poll_interval_hours indirectly through the endpoint dict
            the poller passes it.
        skip_location_tokens: override the international pre-screen list
    """

    LIST_PAGE_SIZE = 20

    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        cfg = endpoint.get("workday") or {}
        self.cfg = cfg
        self.tenant = str(cfg.get("tenant") or "").strip()
        self.host = str(cfg.get("host") or "").strip()
        self.site = str(cfg.get("site") or "").strip()
        self.company = str(endpoint.get("company") or "")
        self.base = f"https://{self.tenant}.{self.host}.myworkdayjobs.com"
        self.landing_url = f"{self.base}/{self.site}"
        self.list_url = f"https://{self.tenant}.{self.host}.myworkdayjobs.com/wday/cxs/{self.tenant}/{self.site}/jobs"
        self.queries = [str(q).strip() for q in (cfg.get("queries") or []) if str(q).strip()]
        self.applied_facets = cfg.get("applied_facets") or {}
        self.max_pages = max(1, int(cfg.get("max_pages", 2)))
        self.max_detail_fetches = max(0, int(cfg.get("max_detail_fetches", 15)))
        self.skip_location_tokens = tuple(
            str(t).lower()
            for t in (cfg.get("skip_location_tokens") or DEFAULT_INTL_TOKENS)
        )
        # Hard safety rule 1: 1 landing GET + (queries x max_pages) list
        # POSTs + max_detail_fetches detail GETs, enforced with a counter.
        self.max_requests = 1 + len(self.queries) * self.max_pages + self.max_detail_fetches
        self.request_count = 0
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = build_opener(
            HTTPCookieProcessor(self._cookie_jar), HTTPSHandler(context=_SSL_CTX)
        )

    def _budget_left(self) -> bool:
        return self.request_count < self.max_requests

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
        expect_json: bool = True,
        timeout: int = 20,
    ) -> Any:
        """Issue one HTTP request for this tenant's session.

        Mirrors fetch_json/fetch_text (SSL context, header
        shape, error mapping) but adds the cookie-jar session and JSON POST
        body Workday needs. On HTTP 403/429 (HTTPError) or a non-JSON body
        where JSON was expected, raises AtsFetchError -- the caller must not
        catch this and retry; hard safety rule 3 is "no retry loops of any
        kind" and this is the only place that rule can be enforced.
        """
        data = None
        headers = {
            "Accept": (
                "application/json"
                if expect_json
                else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": WORKDAY_USER_AGENT,
        }
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                body = response.read().decode(charset, errors="replace")
        except HTTPError as exc:
            raise AtsFetchError(f"HTTP {exc.code} for {url}", http_status=exc.code) from exc
        except URLError as exc:
            raise AtsFetchError(f"{exc.reason} for {url}") from exc
        except TimeoutError as exc:
            raise AtsFetchError(f"Timeout fetching {url}") from exc
        except (http.client.HTTPException, ConnectionError, OSError) as exc:
            raise AtsFetchError(f"Read error for {url}: {exc}") from exc
        finally:
            self.request_count += 1
        if not expect_json:
            return body
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise AtsFetchError(f"Non-JSON response from {url}") from exc

    def _list_req_id(self, posting: dict[str, Any]) -> str:
        bullet_fields = posting.get("bulletFields")
        if isinstance(bullet_fields, list):
            for field in bullet_fields:
                text = as_text(field)
                if text:
                    return text
        return ""

    def _posting_key(self, posting: dict[str, Any]) -> str:
        req = self._list_req_id(posting)
        if req:
            return f"{self.tenant}:{req}"
        external_path = as_text(posting.get("externalPath"))
        if external_path:
            return f"{self.tenant}:{_stable_hash(external_path)}"
        return ""

    def _looks_international(self, location: str) -> bool:
        loc = (location or "").lower()
        return any(token in loc for token in self.skip_location_tokens)

    def _resolve_published_at(
        self, list_posted_on: str, detail_start_date: Any, detail_posted_on: Any
    ) -> str:
        start_date_iso = normalize_iso_date(detail_start_date)
        if start_date_iso:
            return start_date_iso
        detail_relative = parse_workday_relative_date(detail_posted_on)
        if detail_relative:
            return detail_relative
        return parse_workday_relative_date(list_posted_on)

    def fetch(self, *, timeout: int) -> list[Job]:
        if not (self.tenant and self.host and self.site):
            raise AtsFetchError(
                "Workday endpoint missing tenant/host/site configuration"
            )
        if not self.queries:
            return []

        # One landing GET per tenant per poll for the session cookie some
        # tenants require before the search POST will succeed.
        if self._budget_left():
            self._request(self.landing_url, expect_json=False, timeout=timeout)
            _workday_jitter_sleep()

        postings: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for query in self.queries:
            if not self._budget_left():
                break
            for page in range(self.max_pages):
                if not self._budget_left():
                    break
                body = {
                    "appliedFacets": self.applied_facets,
                    "limit": self.LIST_PAGE_SIZE,
                    "offset": page * self.LIST_PAGE_SIZE,
                    "searchText": query,
                }
                data = self._request(
                    self.list_url, method="POST", json_body=body, timeout=timeout
                )
                _workday_jitter_sleep()
                job_postings = data.get("jobPostings") if isinstance(data, dict) else None
                if not job_postings:
                    break
                for posting in job_postings:
                    if not isinstance(posting, dict):
                        continue
                    key = self._posting_key(posting)
                    if key and key not in postings:
                        postings[key] = posting
                        order.append(key)

        jobs: list[Job] = []
        detail_fetches = 0
        for key in order:
            posting = postings[key]
            title = as_text(posting.get("title"))
            external_path = as_text(posting.get("externalPath"))
            location = as_text(posting.get("locationsText"))
            list_posted_on = as_text(posting.get("postedOn"))
            job_req_id = self._list_req_id(posting)
            url = f"{self.base}{external_path}" if external_path else self.landing_url

            published_at = ""
            description = ""
            should_enrich = (
                self._budget_left()
                and detail_fetches < self.max_detail_fetches
                and bool(external_path)
                and not self._looks_international(location)
            )
            if should_enrich:
                detail_fetches += 1
                detail_url = (
                    f"https://{self.tenant}.{self.host}.myworkdayjobs.com"
                    f"/wday/cxs/{self.tenant}/{self.site}{external_path}"
                )
                detail = self._request(detail_url, timeout=timeout)
                _workday_jitter_sleep()
                info = detail.get("jobPostingInfo") if isinstance(detail, dict) else None
                if isinstance(info, dict):
                    detail_req = as_text(info.get("jobReqId"))
                    if detail_req:
                        job_req_id = detail_req
                    description = strip_html(info.get("jobDescription"))
                    published_at = self._resolve_published_at(
                        list_posted_on, info.get("startDate"), info.get("postedOn")
                    )
            if not published_at:
                published_at = parse_workday_relative_date(list_posted_on)

            job_id = f"{self.tenant}:{job_req_id}" if job_req_id else key
            jobs.append(
                Job(
                    id=job_id,
                    title=title,
                    company=self.company,
                    location=location,
                    url=url,
                    published_at=published_at,
                    updated_at=published_at,
                    timestamp_source="workday_posted_on" if published_at else "",
                    department="",
                    description=description,
                    ats="workday",
                )
            )
        return jobs


# Politeness jitter between consecutive requests to the same Oracle HCM host.
# Tests monkeypatch _oracle_jitter_sleep to a no-op.
ORACLE_JITTER_RANGE: tuple[float, float] = (1.0, 3.0)


def _oracle_jitter_sleep() -> None:
    time.sleep(random.uniform(*ORACLE_JITTER_RANGE))


class OracleHcmAdapter:
    """Oracle Cloud HCM Candidate Experience public REST, partial-board adapter.

    Oracle career sites (https://<host>/hcmUI/CandidateExperience/en/sites/
    <SITE>/...) are backed by an unauthenticated REST resource the career
    page itself calls: recruitingCEJobRequisitions (list, finder findReqs)
    and recruitingCEJobRequisitionDetails (detail, finder ById).

    Same safety posture as WorkdayAdapter: a per-host per-poll request
    ceiling enforced by a counter, jitter between requests, no retries, and
    the whole host is aborted (AtsFetchError) on HTTP 403/429 or a non-JSON
    body where JSON was expected. Read-only GETs only.

    PARTIAL-BOARD source: keyword-scoped recent slices only (sorted by
    posting date, newest first), so the source entry MUST set
    "partial_board": true.

    Endpoint config (under the "oracle_hcm" key):
        host: e.g. "eewl.fa.us6.oraclecloud.com"
        site: site number, e.g. "CX"
        queries: list of keyword strings
        max_pages: list pages per query (default 2)
        page_size: list page size (default 25)
        max_detail_fetches: cap on detail fetches per run (default 15)
        min_poll_interval_hours: enforced by the poller (default 12)
        skip_location_tokens: override the international pre-screen list
    """

    DEFAULT_PAGE_SIZE = 25

    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        cfg = endpoint.get("oracle_hcm") or {}
        self.cfg = cfg
        self.host = str(cfg.get("host") or "").strip()
        self.site = str(cfg.get("site") or "").strip()
        self.company = str(endpoint.get("company") or "")
        self.key = self.host.split(".")[0] if self.host else ""
        self.base = f"https://{self.host}"
        self.api_base = f"{self.base}/hcmRestApi/resources/latest"
        self.queries = [str(q).strip() for q in (cfg.get("queries") or []) if str(q).strip()]
        self.max_pages = max(1, int(cfg.get("max_pages", 2)))
        self.page_size = max(1, min(25, int(cfg.get("page_size", self.DEFAULT_PAGE_SIZE))))
        self.max_detail_fetches = max(0, int(cfg.get("max_detail_fetches", 15)))
        self.skip_location_tokens = tuple(
            str(t).lower()
            for t in (cfg.get("skip_location_tokens") or DEFAULT_INTL_TOKENS)
        )
        self.max_requests = len(self.queries) * self.max_pages + self.max_detail_fetches
        self.request_count = 0

    def _budget_left(self) -> bool:
        return self.request_count < self.max_requests

    def _request(self, url: str, *, timeout: int = 20) -> Any:
        request = Request(
            url,
            method="GET",
            headers={
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": WORKDAY_USER_AGENT,
            },
        )
        try:
            with urlopen(request, timeout=timeout, context=_SSL_CTX) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                body = response.read().decode(charset, errors="replace")
        except HTTPError as exc:
            raise AtsFetchError(f"HTTP {exc.code} for {url}", http_status=exc.code) from exc
        except URLError as exc:
            raise AtsFetchError(f"{exc.reason} for {url}") from exc
        except TimeoutError as exc:
            raise AtsFetchError(f"Timeout fetching {url}") from exc
        except (http.client.HTTPException, ConnectionError, OSError) as exc:
            raise AtsFetchError(f"Read error for {url}: {exc}") from exc
        finally:
            self.request_count += 1
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise AtsFetchError(f"Non-JSON response from {url}") from exc

    def list_url(self, keyword: str, offset: int) -> str:
        safe_kw = keyword.replace('"', "")
        finder = (
            f"findReqs;siteNumber={self.site},limit={self.page_size},"
            f'offset={offset},keyword="{safe_kw}",sortBy=POSTING_DATES_DESC'
        )
        return (
            f"{self.api_base}/recruitingCEJobRequisitions?onlyData=true"
            f"&expand=requisitionList.secondaryLocations"
            f"&finder={quote(finder, safe=';=,')}"
        )

    def detail_url(self, req_id: str) -> str:
        finder = f'ById;Id="{req_id}",siteNumber={self.site}'
        return (
            f"{self.api_base}/recruitingCEJobRequisitionDetails?expand=all"
            f"&onlyData=true&finder={quote(finder, safe=';=,')}"
        )

    def job_url(self, req_id: str) -> str:
        return f"{self.base}/hcmUI/CandidateExperience/en/sites/{self.site}/job/{req_id}"

    def _looks_international(self, location: str) -> bool:
        loc = (location or "").lower()
        return any(token in loc for token in self.skip_location_tokens)

    def fetch(self, *, timeout: int) -> list[Job]:
        if not (self.host and self.site):
            raise AtsFetchError("Oracle HCM endpoint missing host/site configuration")
        if not self.queries:
            return []

        reqs: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for query in self.queries:
            for page in range(self.max_pages):
                if not self._budget_left():
                    break
                data = self._request(self.list_url(query, page * self.page_size), timeout=timeout)
                _oracle_jitter_sleep()
                items = data.get("items") if isinstance(data, dict) else None
                first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
                req_list = first.get("requisitionList") or []
                for req in req_list:
                    if not isinstance(req, dict):
                        continue
                    req_id = as_text(req.get("Id"))
                    if req_id and req_id not in reqs:
                        reqs[req_id] = req
                        order.append(req_id)
                if len(req_list) < self.page_size:
                    break

        jobs: list[Job] = []
        detail_fetches = 0
        for req_id in order:
            req = reqs[req_id]
            location = as_text(req.get("PrimaryLocation"))
            published_at = normalize_iso_date(req.get("PostedDate"))
            description = ""
            if (
                self._budget_left()
                and detail_fetches < self.max_detail_fetches
                and not self._looks_international(location)
            ):
                detail_fetches += 1
                detail = self._request(self.detail_url(req_id), timeout=timeout)
                _oracle_jitter_sleep()
                d_items = detail.get("items") if isinstance(detail, dict) else None
                info = d_items[0] if isinstance(d_items, list) and d_items and isinstance(d_items[0], dict) else {}
                description = strip_html(
                    join_unique(
                        [
                            info.get("ExternalDescriptionStr"),
                            info.get("ExternalResponsibilitiesStr"),
                            info.get("ExternalQualificationsStr"),
                        ]
                    )
                )
                published_at = normalize_iso_date(info.get("ExternalPostedStartDate")) or published_at
            jobs.append(
                Job(
                    id=f"{self.key}:{req_id}",
                    title=as_text(req.get("Title")),
                    company=self.company,
                    location=location,
                    url=self.job_url(req_id),
                    published_at=published_at,
                    updated_at=published_at,
                    timestamp_source="oracle_hcm_posted_date" if published_at else "",
                    department=as_text(req.get("JobFunction")),
                    description=description,
                    ats="oracle_hcm",
                )
            )
        return jobs
