"""NEOGOV (governmentjobs.com) public career-page adapter, partial-board.

Data source: the same unauthenticated HTML fragment endpoint the NEOGOV
career pages load their job list from:

    GET https://www.governmentjobs.com/careers/home/index
        ?agency=<slug>&keyword=<q>&sort=PostingDate&isDescendingSort=true&page=<n>

It returns 10 postings per page (title, department, job type and salary,
description snippet, job id and URL) plus the total count. The list carries
no location or posting date, so an optional detail GET of the public posting
page (capped like Workday) reads the schema.org JobPosting JSON-LD block
(datePosted, jobLocation, full description). The documented RSS/XML feed
paths (/careers/<agency>/jobs/feed, /rss) return 404 on current NEOGOV, so
they are not used.

Safety posture is the same as WorkdayAdapter: a per-agency per-poll request
ceiling enforced by a counter, jitter between requests, no retries, and the
whole agency is aborted (AtsFetchError) on HTTP 403/429 or on a response
that lacks the expected NEOGOV markup where it was required. The poller
routes AtsFetchError through its existing per-endpoint backoff.

PARTIAL-BOARD source: keyword-scoped slices (newest first), so the matching
source entry MUST set "partial_board": true.

Endpoint config (under the "neogov" key):
    agency: NEOGOV agency slug, e.g. "examplecounty"
    queries: list of keyword strings (empty list = one unscoped query)
    default_location: location used when no detail page was fetched
    max_pages: list pages per query (default 2)
    max_detail_fetches: cap on detail GETs per run (default 15)
    min_poll_interval_hours: enforced by the poller (default 12)
"""
from __future__ import annotations

import html as html_lib
import http.client
import json
import random
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

try:
    from ats_adapters import (
        WORKDAY_USER_AGENT,
        AtsFetchError,
        Job,
        _SSL_CTX,
        as_text,
        normalize_iso_date,
        strip_html,
    )
except ModuleNotFoundError:
    from .ats_adapters import (
        WORKDAY_USER_AGENT,
        AtsFetchError,
        Job,
        _SSL_CTX,
        as_text,
        normalize_iso_date,
        strip_html,
    )

NEOGOV_BASE = "https://www.governmentjobs.com"
NEOGOV_JITTER_RANGE: tuple[float, float] = (1.0, 3.0)


def _neogov_jitter_sleep() -> None:
    time.sleep(random.uniform(*NEOGOV_JITTER_RANGE))


_ITEM_RE = re.compile(r'<li class="list-item" data-job-id="(\d+)">(.*?)(?=<li class="list-item"|</ul>\s*<!-- Form the grid)', re.S)
_LINK_RE = re.compile(
    r'<a[^>]*class="item-details-link"([^>]*)href="([^"]+)"[^>]*>(.*?)</a>', re.S
)
_DEPT_RE = re.compile(r'data-department-name="([^"]*)"')
_META_RE = re.compile(r'<ul class="list-meta">(.*?)</ul>', re.S)
_ENTRY_RE = re.compile(r'<div class="list-entry">(.*?)</div>', re.S)
_TOTAL_RE = re.compile(r'id="job-postings-number">\s*(\d+)')
_LD_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(strip_html(value))).strip()


def parse_list_page(markup: str) -> tuple[list[dict[str, str]], int | None]:
    """Parse one list fragment into posting dicts and the reported total."""
    total_match = _TOTAL_RE.search(markup)
    total = int(total_match.group(1)) if total_match else None
    items: list[dict[str, str]] = []
    for job_id, block in _ITEM_RE.findall(markup):
        link = _LINK_RE.search(block)
        if not link:
            continue
        dept = _DEPT_RE.search(block)
        meta = _META_RE.search(block)
        entry = _ENTRY_RE.search(block)
        items.append(
            {
                "id": job_id,
                "path": html_lib.unescape(link.group(2)),
                "title": _clean(link.group(3)),
                "department": _clean(dept.group(1)) if dept else "",
                "meta": _clean(meta.group(1)) if meta else "",
                "snippet": _clean(entry.group(1)) if entry else "",
            }
        )
    return items, total


def parse_detail_page(markup: str) -> dict[str, str]:
    """Read the JobPosting JSON-LD block from a public posting page."""
    for raw in _LD_RE.findall(markup):
        try:
            data = json.loads(raw, strict=False)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            address = ((data.get("jobLocation") or {}).get("address")) or {}
            if isinstance(data.get("jobLocation"), list) and data["jobLocation"]:
                address = (data["jobLocation"][0] or {}).get("address") or {}
            location = as_text(address.get("addressLocality"))
            return {
                "date": normalize_iso_date(data.get("datePosted")),
                "location": location,
                "description": _clean(html_lib.unescape(as_text(data.get("description")))),
            }
    return {}


class NeogovAdapter:
    DEFAULT_PAGE_SIZE = 10

    def __init__(self, endpoint: dict[str, Any]) -> None:
        self.endpoint = endpoint
        cfg = endpoint.get("neogov") or {}
        self.cfg = cfg
        self.agency = str(cfg.get("agency") or "").strip()
        self.company = str(endpoint.get("company") or "")
        self.default_location = str(cfg.get("default_location") or "")
        self.queries = [str(q).strip() for q in (cfg.get("queries") or []) if str(q).strip()] or [""]
        self.max_pages = max(1, int(cfg.get("max_pages", 2)))
        self.max_detail_fetches = max(0, int(cfg.get("max_detail_fetches", 15)))
        self.max_requests = len(self.queries) * self.max_pages + self.max_detail_fetches
        self.request_count = 0

    def _budget_left(self) -> bool:
        return self.request_count < self.max_requests

    def list_url(self, keyword: str, page: int) -> str:
        kw = f"&keyword={quote_plus(keyword)}" if keyword else ""
        return (
            f"{NEOGOV_BASE}/careers/home/index?agency={quote_plus(self.agency)}{kw}"
            f"&sort=PostingDate&isDescendingSort=true&page={page}"
        )

    def _request(self, url: str, *, ajax: bool, timeout: int = 20) -> str:
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": WORKDAY_USER_AGENT,
        }
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        request = Request(url, method="GET", headers=headers)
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
        finally:
            self.request_count += 1

    def fetch(self, *, timeout: int) -> list[Job]:
        if not self.agency:
            raise AtsFetchError("NEOGOV endpoint missing agency configuration")

        postings: dict[str, dict[str, str]] = {}
        order: list[str] = []
        for query in self.queries:
            for page in range(1, self.max_pages + 1):
                if not self._budget_left():
                    break
                markup = self._request(self.list_url(query, page), ajax=True, timeout=timeout)
                _neogov_jitter_sleep()
                # A real list or empty-result fragment always carries this
                # marker; anything else is a challenge or error page.
                if "listing-title" not in markup:
                    raise AtsFetchError(
                        f"Unexpected non-NEOGOV list response for agency {self.agency}"
                    )
                items, _total = parse_list_page(markup)
                for item in items:
                    if item["id"] not in postings:
                        postings[item["id"]] = item
                        order.append(item["id"])
                if len(items) < self.DEFAULT_PAGE_SIZE:
                    break

        jobs: list[Job] = []
        detail_fetches = 0
        for job_id in order:
            item = postings[job_id]
            url = f"{NEOGOV_BASE}{item['path']}" if item["path"].startswith("/") else item["path"]
            location = self.default_location
            published_at = ""
            description = item["snippet"]
            if self._budget_left() and detail_fetches < self.max_detail_fetches:
                detail_fetches += 1
                markup = self._request(url, ajax=False, timeout=timeout)
                _neogov_jitter_sleep()
                if "<html" not in markup.lower():
                    raise AtsFetchError(f"Unexpected detail response for {url}")
                detail = parse_detail_page(markup)
                location = detail.get("location") or location
                published_at = detail.get("date") or ""
                description = detail.get("description") or description
            jobs.append(
                Job(
                    id=f"{self.agency}:{job_id}",
                    title=item["title"],
                    company=self.company,
                    location=location,
                    url=url,
                    published_at=published_at,
                    updated_at=published_at,
                    timestamp_source="neogov_date_posted" if published_at else "",
                    department=item["department"],
                    description=description,
                    ats="neogov",
                    board_slug=self.agency,
                )
            )
        return jobs
