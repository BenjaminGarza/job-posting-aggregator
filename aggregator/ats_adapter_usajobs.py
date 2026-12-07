"""USAJOBS (federal) Search API adapter, partial-board.

Data source: the official USAJOBS Search API (developer.usajobs.gov):

    GET https://data.usajobs.gov/api/search
        ?Keyword=<q>&LocationName=<loc>&Radius=<mi>&DatePosted=<days>
        &ResultsPerPage=<n>&Page=<p>&WhoMayApply=public[&RemoteIndicator=True]

Required headers: Host, User-Agent (the registered email) and
Authorization-Key (the API key).

Credentials are read from the environment first (USAJOBS_API_KEY and
USAJOBS_USER_AGENT), else from aggregator/usajobs.local.env (KEY=VALUE lines,
git-ignored). If either value is missing the adapter raises AtsFetchError so
the poller reports a stuck endpoint. Neither value is ever placed in an
exception message, log line, or URL.

Safety posture matches the other adapters: a per-poll request ceiling
enforced by a counter, jitter between requests, no retries, and the whole
poll is aborted (AtsFetchError) on HTTP 401/403/429.

PARTIAL-BOARD source: keyword-scoped slices, so the matching source entry
MUST set "partial_board": true.

Endpoint config (under the "usajobs" key):
    queries: list of keyword strings (empty list = one unscoped query)
    location: LocationName, e.g. "Denver, Colorado"
    radius: miles around the location (default 50)
    include_remote: also run every query with RemoteIndicator=True and no
        location (default true)
    date_posted_days: DatePosted window, API maximum 60 (default 21)
    results_per_page: API maximum 500 (default 100)
    max_pages: pages per query (default 2)
    min_poll_interval_hours: enforced by the poller
"""
from __future__ import annotations

import http.client
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from ats_adapters import (
        AtsFetchError,
        Job,
        _SSL_CTX,
        as_text,
        normalize_iso_date,
        strip_html,
    )
except ModuleNotFoundError:
    from .ats_adapters import (
        AtsFetchError,
        Job,
        _SSL_CTX,
        as_text,
        normalize_iso_date,
        strip_html,
    )

USAJOBS_HOST = "data.usajobs.gov"
USAJOBS_SEARCH_URL = f"https://{USAJOBS_HOST}/api/search"
USAJOBS_JITTER_RANGE: tuple[float, float] = (1.0, 3.0)
USAJOBS_ENV_FILE = Path(__file__).resolve().parent / "usajobs.local.env"
ABORT_STATUSES = {401, 403, 429}


def _usajobs_jitter_sleep() -> None:
    time.sleep(random.uniform(*USAJOBS_JITTER_RANGE))


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        if value:
            values[key.strip()] = value
    return values


def load_credentials(env_file: Path | None = None) -> tuple[str, str]:
    """Return (api_key, user_agent). Environment wins over the env file."""
    file_values: dict[str, str] | None = None
    resolved: dict[str, str] = {}
    for name in ("USAJOBS_API_KEY", "USAJOBS_USER_AGENT"):
        value = os.environ.get(name, "").strip()
        if not value:
            if file_values is None:
                file_values = _read_env_file(env_file or USAJOBS_ENV_FILE)
            value = file_values.get(name, "")
        resolved[name] = value
    missing = [name for name, value in resolved.items() if not value]
    if missing:
        raise AtsFetchError(
            "USAJOBS credentials missing: set " + ", ".join(missing)
            + " in the environment or aggregator/usajobs.local.env"
        )
    return resolved["USAJOBS_API_KEY"], resolved["USAJOBS_USER_AGENT"]


def _money(value: Any) -> str:
    try:
        number = float(str(value).replace(",", "").replace("$", ""))
    except ValueError:
        return ""
    return f"${number:,.0f}" if number == int(number) else f"${number:,.2f}"


_INTERVALS = {
    "PA": "per year",
    "PH": "per hour",
    "PW": "per week",
    "BW": "per biweekly pay period",
    "SM": "per month",
    "PD": "per day",
}


def pay_text(descriptor: dict[str, Any]) -> str:
    """Render PositionRemuneration as 'Pay: $X to $Y per year'."""
    parts: list[str] = []
    for rem in descriptor.get("PositionRemuneration") or []:
        if not isinstance(rem, dict):
            continue
        low = _money(rem.get("MinimumRange"))
        high = _money(rem.get("MaximumRange"))
        interval = _INTERVALS.get(
            str(rem.get("RateIntervalCode") or "").upper(),
            as_text(rem.get("Description")).lower(),
        )
        if low and high and low != high:
            amount = f"{low} to {high}"
        else:
            amount = low or high
        if amount:
            parts.append(f"{amount} {interval}".strip())
    return f"Pay: {'; '.join(parts)}" if parts else ""


def _text(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(t for t in (_text(v) for v in value) if t)
    return re.sub(r"[ \t]+", " ", strip_html(as_text(value))).strip()


def map_descriptor(descriptor: dict[str, Any]) -> Job | None:
    position_id = as_text(descriptor.get("PositionID"))
    title = as_text(descriptor.get("PositionTitle"))
    if not position_id or not title:
        return None
    org = as_text(descriptor.get("OrganizationName"))
    dept = as_text(descriptor.get("DepartmentName"))
    details = ((descriptor.get("UserArea") or {}).get("Details")) or {}
    apply_uris = descriptor.get("ApplyURI") or []
    apply_url = as_text(apply_uris[0]) if isinstance(apply_uris, list) and apply_uris else ""
    url = as_text(descriptor.get("PositionURI")) or apply_url
    location = as_text(descriptor.get("PositionLocationDisplay"))
    if not location:
        locs = descriptor.get("PositionLocation") or []
        location = "; ".join(
            as_text(loc.get("LocationName")) for loc in locs if isinstance(loc, dict)
        ).strip("; ")
    published = normalize_iso_date(descriptor.get("PublicationStartDate"))

    header = [f"Agency: {org}" + (f" ({dept})" if dept and dept != org else "")]
    pay = pay_text(descriptor)
    if pay:
        header.append(pay)
    closing = normalize_iso_date(descriptor.get("ApplicationCloseDate"))
    if closing:
        header.append(f"Closes: {closing}")
    sections = ["\n".join(header)]
    for label, key in (
        ("Summary", "JobSummary"),
        ("Major duties", "MajorDuties"),
        ("Qualifications", "QualificationSummary"),
    ):
        body = _text(details.get(key))
        if body:
            sections.append(f"{label}: {body}")

    return Job(
        id=position_id,
        title=title,
        company=org,
        location=location,
        url=url,
        published_at=published,
        updated_at=published,
        timestamp_source="usajobs_publication_start_date" if published else "",
        department=dept,
        description="\n\n".join(sections),
        ats="usajobs",
        board_slug="usajobs",
        canonical_apply_url=apply_url,
    )


class UsajobsAdapter:
    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        cfg = endpoint.get("usajobs") or {}
        self.cfg = cfg
        self.queries = [str(q).strip() for q in (cfg.get("queries") or []) if str(q).strip()] or [""]
        self.location = str(cfg.get("location") or "").strip()
        self.radius = int(cfg.get("radius", 50))
        self.include_remote = bool(cfg.get("include_remote", True))
        self.date_posted_days = max(1, min(60, int(cfg.get("date_posted_days", 21))))
        self.results_per_page = max(1, min(500, int(cfg.get("results_per_page", 100))))
        self.max_pages = max(1, int(cfg.get("max_pages", 2)))
        scopes = 1 + (1 if self.include_remote and self.location else 0)
        self.max_requests = len(self.queries) * self.max_pages * scopes
        self.request_count = 0

    def _scopes(self) -> list[dict[str, str]]:
        scopes: list[dict[str, str]] = []
        if self.location:
            scopes.append({"LocationName": self.location, "Radius": str(self.radius)})
            if self.include_remote:
                scopes.append({"RemoteIndicator": "True"})
        else:
            scopes.append({"RemoteIndicator": "True"} if self.include_remote else {})
        return scopes

    def search_url(self, keyword: str, scope: dict[str, str], page: int) -> str:
        params: dict[str, str] = {}
        if keyword:
            params["Keyword"] = keyword
        params.update(scope)
        params.update(
            {
                "DatePosted": str(self.date_posted_days),
                "ResultsPerPage": str(self.results_per_page),
                "Page": str(page),
                "WhoMayApply": "public",
            }
        )
        return f"{USAJOBS_SEARCH_URL}?{urlencode(params)}"

    def _request(self, url: str, *, api_key: str, user_agent: str, timeout: int) -> Any:
        request = Request(
            url,
            method="GET",
            headers={
                "Host": USAJOBS_HOST,
                "User-Agent": user_agent,
                "Authorization-Key": api_key,
                "Accept": "application/json",
            },
        )
        self.request_count += 1
        # Messages below never include the request headers or the URL query.
        try:
            with urlopen(request, timeout=timeout, context=_SSL_CTX) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                body = response.read().decode(charset, errors="replace")
        except HTTPError as exc:
            raise AtsFetchError(
                f"HTTP {exc.code} from USAJOBS search API", http_status=exc.code
            ) from None
        except URLError as exc:
            raise AtsFetchError(f"{exc.reason} from USAJOBS search API") from None
        except TimeoutError:
            raise AtsFetchError("Timeout fetching USAJOBS search API") from None
        except (http.client.HTTPException, ConnectionError, OSError) as exc:
            raise AtsFetchError(
                f"Read error from USAJOBS search API: {type(exc).__name__}"
            ) from None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            raise AtsFetchError("Non-JSON response from USAJOBS search API") from None

    def fetch(self, *, timeout: int) -> list[Job]:
        api_key, user_agent = load_credentials()
        jobs: dict[str, Job] = {}
        for query in self.queries:
            for scope in self._scopes():
                for page in range(1, self.max_pages + 1):
                    if self.request_count >= self.max_requests:
                        break
                    payload = self._request(
                        self.search_url(query, scope, page),
                        api_key=api_key,
                        user_agent=user_agent,
                        timeout=timeout,
                    )
                    _usajobs_jitter_sleep()
                    result = payload.get("SearchResult") if isinstance(payload, dict) else None
                    if not isinstance(result, dict) or not isinstance(
                        result.get("SearchResultItems"), list
                    ):
                        raise AtsFetchError("Unexpected USAJOBS response shape")
                    items = result["SearchResultItems"]
                    for item in items:
                        descriptor = (item or {}).get("MatchedObjectDescriptor")
                        if not isinstance(descriptor, dict):
                            continue
                        job = map_descriptor(descriptor)
                        if job and job.id not in jobs:
                            jobs[job.id] = job
                    if len(items) < self.results_per_page:
                        break
        return list(jobs.values())
