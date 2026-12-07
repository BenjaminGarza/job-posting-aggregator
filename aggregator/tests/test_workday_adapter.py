"""Pytest tests for the Workday CXS adapter, discovery wiring, and the
min_poll_interval scheduling gate.

No network: WorkdayAdapter._request is monkeypatched per test with fixture
responses shaped like the real Workday CXS list/detail JSON. Nothing in this
file makes an HTTP call.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import ats_adapters
from ats_adapters import (
    AtsFetchError,
    Job,
    WorkdayAdapter,
    fetch_jobs,
    parse_workday_relative_date,
)


# ── Fixtures / helpers ──────────────────────────────────────────────────────

def make_endpoint(**workday_overrides: Any) -> dict[str, Any]:
    workday_cfg = {
        "tenant": "acmehealth",
        "host": "wd5",
        "site": "Careers",
        "queries": ["support", "software engineer"],
        "max_pages": 2,
        "max_detail_fetches": 15,
        "min_poll_interval_hours": 12,
    }
    workday_cfg.update(workday_overrides)
    return {
        "company": "AcmeHealth",
        "ats": "workday",
        "workday": workday_cfg,
    }


def list_posting(
    *,
    req: str,
    title: str,
    location: str,
    external_path: str,
    posted_on: str = "Posted 3 Days Ago",
) -> dict[str, Any]:
    return {
        "title": title,
        "externalPath": external_path,
        "locationsText": location,
        "postedOn": posted_on,
        "bulletFields": [req],
    }


def list_response(postings: list[dict[str, Any]]) -> dict[str, Any]:
    return {"total": len(postings), "jobPostings": postings}


def detail_response(
    *,
    job_req_id: str,
    description_html: str,
    start_date: str | None = None,
    posted_on: str | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "jobReqId": job_req_id,
        "jobDescription": description_html,
    }
    if start_date is not None:
        info["startDate"] = start_date
    if posted_on is not None:
        info["postedOn"] = posted_on
    return {"jobPostingInfo": info}


class FakeRequester:
    """Stand-in for WorkdayAdapter._request that mirrors its counting and
    error-raising behavior without touching the network.

    list_pages: {query: [page0_response, page1_response, ...]}
    details: {external_path: response_dict}
    fail_after: if set, raise AtsFetchError on the Nth call (1-indexed).
    """

    def __init__(
        self,
        *,
        list_pages: dict[str, list[dict[str, Any]]] | None = None,
        details: dict[str, dict[str, Any]] | None = None,
        fail_on_call: int | None = None,
        fail_error: AtsFetchError | None = None,
    ) -> None:
        self.list_pages = list_pages or {}
        self.details = details or {}
        self.fail_on_call = fail_on_call
        self.fail_error = fail_error or AtsFetchError("HTTP 403 for x", http_status=403)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        adapter: WorkdayAdapter,
        url: str,
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
        expect_json: bool = True,
        timeout: int = 20,
    ) -> Any:
        self.calls.append({"url": url, "method": method, "json_body": json_body})
        adapter.request_count += 1
        call_number = len(self.calls)
        if self.fail_on_call is not None and call_number == self.fail_on_call:
            raise self.fail_error

        if not expect_json:
            return "<html>landing page</html>"

        if method == "POST":
            query = str((json_body or {}).get("searchText", ""))
            offset = int((json_body or {}).get("offset", 0))
            page_index = offset // WorkdayAdapter.LIST_PAGE_SIZE
            pages = self.list_pages.get(query, [])
            if page_index < len(pages):
                return pages[page_index]
            return {"total": 0, "jobPostings": []}

        # Detail GET: keyed by the externalPath suffix of the URL. Default
        # filler has a non-empty description so tests can tell "detail was
        # fetched" apart from "job only has the cheap list-level fields".
        for path, response in self.details.items():
            if url.endswith(path):
                return response
        return {"jobPostingInfo": {"jobDescription": "<p>filler description</p>"}}


def patch_requester(monkeypatch: pytest.MonkeyPatch, requester: FakeRequester) -> None:
    # FakeRequester is a plain callable object, not a function, so it is not
    # a descriptor and would not auto-bind `self` if assigned directly as a
    # class attribute. Wrap it in a real function so `self._request(...)`
    # binds normally and `self` reaches the fake as `adapter`.
    def _bound(self: WorkdayAdapter, url: str, **kwargs: Any) -> Any:
        return requester(self, url, **kwargs)

    monkeypatch.setattr(WorkdayAdapter, "_request", _bound)
    monkeypatch.setattr(ats_adapters, "_workday_jitter_sleep", lambda: None)


# ── Relative date conversion ────────────────────────────────────────────────

class TestRelativeDateConversion:
    NOW = datetime(2026, 7, 7, 12, 0, tzinfo=timezone.utc)

    def test_today(self):
        assert parse_workday_relative_date("Posted Today", now=self.NOW) == "2026-07-07"

    def test_yesterday(self):
        assert parse_workday_relative_date("Posted Yesterday", now=self.NOW) == "2026-07-06"

    def test_n_days_ago(self):
        assert parse_workday_relative_date("Posted 3 Days Ago", now=self.NOW) == "2026-07-04"

    def test_one_day_ago_singular(self):
        assert parse_workday_relative_date("Posted 1 Day Ago", now=self.NOW) == "2026-07-06"

    def test_open_ended_30_plus_maps_to_31_days(self):
        assert parse_workday_relative_date("Posted 30+ Days Ago", now=self.NOW) == "2026-06-06"

    def test_case_insensitive(self):
        assert parse_workday_relative_date("posted today", now=self.NOW) == "2026-07-07"

    def test_empty_string(self):
        assert parse_workday_relative_date("", now=self.NOW) == ""

    def test_unrecognized_text(self):
        assert parse_workday_relative_date("Open until filled", now=self.NOW) == ""


# ── List response parsing ───────────────────────────────────────────────────

class TestListParsing:
    def test_jobPostings_normalized_to_jobs(self, monkeypatch):
        postings = [
            list_posting(
                req="R-0001",
                title="IT Support Specialist",
                location="Phoenix, AZ",
                external_path="/job/Phoenix-AZ/IT-Support-Specialist_R-0001",
            ),
            list_posting(
                req="R-0002",
                title="Software Engineer",
                location="Remote - United States",
                external_path="/job/Remote/Software-Engineer_R-0002",
            ),
        ]
        requester = FakeRequester(
            list_pages={
                "support": [list_response(postings[:1])],
                "software engineer": [list_response(postings[1:])],
            },
            details={},
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint(max_detail_fetches=0)
        jobs = WorkdayAdapter(endpoint).fetch(timeout=10)

        assert len(jobs) == 2
        by_title = {j.title: j for j in jobs}
        assert "IT Support Specialist" in by_title
        assert by_title["IT Support Specialist"].id == "acmehealth:R-0001"
        assert by_title["IT Support Specialist"].location == "Phoenix, AZ"
        assert by_title["IT Support Specialist"].url == (
            "https://acmehealth.wd5.myworkdayjobs.com/job/Phoenix-AZ/IT-Support-Specialist_R-0001"
        )
        assert all(j.ats == "workday" for j in jobs)
        assert all(j.company == "AcmeHealth" for j in jobs)

    def test_dedupes_postings_seen_across_multiple_queries(self, monkeypatch):
        shared = list_posting(
            req="R-9000",
            title="Support Engineer",
            location="Remote - United States",
            external_path="/job/Remote/Support-Engineer_R-9000",
        )
        requester = FakeRequester(
            list_pages={
                "support": [list_response([shared])],
                "software engineer": [list_response([shared])],
            },
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint(max_detail_fetches=0)
        jobs = WorkdayAdapter(endpoint).fetch(timeout=10)
        assert len(jobs) == 1

    def test_id_falls_back_to_externalPath_hash_when_no_req(self, monkeypatch):
        posting = {
            "title": "Mystery Role",
            "externalPath": "/job/Remote/Mystery-Role_XYZ",
            "locationsText": "Remote - United States",
            "postedOn": "Posted Today",
            "bulletFields": [],
        }
        requester = FakeRequester(
            list_pages={"support": [list_response([posting])], "software engineer": [list_response([])]},
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint(max_detail_fetches=0)
        jobs = WorkdayAdapter(endpoint).fetch(timeout=10)
        assert len(jobs) == 1
        assert jobs[0].id.startswith("acmehealth:")
        assert jobs[0].id != "acmehealth:"
        # Stable across repeated parses of the same externalPath.
        jobs2 = WorkdayAdapter(endpoint).fetch(timeout=10)
        assert jobs[0].id == jobs2[0].id


# ── Detail response parsing ─────────────────────────────────────────────────

class TestDetailParsing:
    def test_description_stripped_and_jobReqId_preferred(self, monkeypatch):
        posting = list_posting(
            req="R-LIST-ID",
            title="Software Engineer",
            location="Remote - United States",
            external_path="/job/Remote/Software-Engineer_R-DETAIL",
        )
        requester = FakeRequester(
            list_pages={"support": [list_response([])], "software engineer": [list_response([posting])]},
            details={
                "/job/Remote/Software-Engineer_R-DETAIL": detail_response(
                    job_req_id="R-DETAIL-ID",
                    description_html="<p>Build <b>scalable</b> services.</p>",
                    start_date="2026-07-01",
                ),
            },
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint(max_detail_fetches=15)
        jobs = WorkdayAdapter(endpoint).fetch(timeout=10)
        assert len(jobs) == 1
        job = jobs[0]
        # Detail jobReqId wins over the list-phase bulletFields req.
        assert job.id == "acmehealth:R-DETAIL-ID"
        assert job.description == "Build scalable services."
        assert "<" not in job.description

    def test_date_preference_startDate_over_detail_postedOn_over_list_postedOn(self, monkeypatch):
        posting = list_posting(
            req="R-1",
            title="Software Engineer",
            location="Remote - United States",
            external_path="/job/x/R-1",
            posted_on="Posted 10 Days Ago",
        )
        requester = FakeRequester(
            list_pages={"support": [list_response([])], "software engineer": [list_response([posting])]},
            details={
                "/job/x/R-1": detail_response(
                    job_req_id="R-1",
                    description_html="<p>x</p>",
                    start_date="2026-07-02",
                    posted_on="Posted 5 Days Ago",
                ),
            },
        )
        patch_requester(monkeypatch, requester)
        jobs = WorkdayAdapter(make_endpoint()).fetch(timeout=10)
        assert jobs[0].published_at == "2026-07-02"

    def test_date_falls_back_to_detail_postedOn_when_no_startDate(self, monkeypatch):
        posting = list_posting(
            req="R-2", title="Software Engineer", location="Remote - United States",
            external_path="/job/x/R-2", posted_on="Posted 10 Days Ago",
        )
        requester = FakeRequester(
            list_pages={"support": [list_response([])], "software engineer": [list_response([posting])]},
            details={
                "/job/x/R-2": detail_response(
                    job_req_id="R-2", description_html="<p>x</p>", posted_on="Posted Yesterday",
                ),
            },
        )
        patch_requester(monkeypatch, requester)
        jobs = WorkdayAdapter(make_endpoint()).fetch(timeout=10)
        expected = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
        assert jobs[0].published_at == expected

    def test_date_falls_back_to_list_postedOn_when_no_detail_dates(self, monkeypatch):
        posting = list_posting(
            req="R-3", title="Software Engineer", location="Remote - United States",
            external_path="/job/x/R-3", posted_on="Posted Today",
        )
        requester = FakeRequester(
            list_pages={"support": [list_response([])], "software engineer": [list_response([posting])]},
            details={"/job/x/R-3": detail_response(job_req_id="R-3", description_html="<p>x</p>")},
        )
        patch_requester(monkeypatch, requester)
        jobs = WorkdayAdapter(make_endpoint()).fetch(timeout=10)
        expected = datetime.now(timezone.utc).date().isoformat()
        assert jobs[0].published_at == expected


# ── Budget enforcement + international pre-screen ──────────────────────────

class TestBudgetEnforcement:
    def test_request_counter_stops_at_ceiling(self, monkeypatch):
        # Two queries, max_pages=3, never-empty pages so pagination never
        # naturally stops on its own; the shared budget ceiling must be the
        # only thing that halts requests.
        def full_page(n: int) -> dict[str, Any]:
            postings = [
                list_posting(
                    req=f"R-{n}-{i}",
                    title="Support Engineer",
                    location="Remote - United States",
                    external_path=f"/job/x/R-{n}-{i}",
                )
                for i in range(20)
            ]
            return list_response(postings)

        requester = FakeRequester(
            list_pages={
                "support": [full_page(1), full_page(2), full_page(3)],
                "software engineer": [full_page(4), full_page(5), full_page(6)],
            },
            details={},  # any detail GET returns {} via default branch
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint(max_pages=3, max_detail_fetches=2)
        adapter = WorkdayAdapter(endpoint)
        expected_ceiling = 1 + 2 * 3 + 2  # landing + queries*pages + details
        assert adapter.max_requests == expected_ceiling

        jobs = adapter.fetch(timeout=10)
        assert adapter.request_count == expected_ceiling
        # Detail fetches are capped even though far more than 2 unique
        # postings were collected.
        enriched = [j for j in jobs if j.description]
        assert len(enriched) == adapter.max_detail_fetches

    def test_international_postings_skip_detail_budget(self, monkeypatch):
        domestic = list_posting(
            req="R-US", title="Support Engineer", location="Phoenix, AZ",
            external_path="/job/x/R-US",
        )
        intl = list_posting(
            req="R-IN", title="Support Engineer", location="Hyderabad, Telangana",
            external_path="/job/x/R-IN",
        )
        domestic2 = list_posting(
            req="R-US2", title="Support Engineer", location="Remote - United States",
            external_path="/job/x/R-US2",
        )
        requester = FakeRequester(
            list_pages={
                "support": [list_response([intl, domestic, domestic2])],
                "software engineer": [list_response([])],
            },
            details={
                "/job/x/R-US": detail_response(job_req_id="R-US", description_html="<p>US role</p>"),
                "/job/x/R-US2": detail_response(job_req_id="R-US2", description_html="<p>US role 2</p>"),
                "/job/x/R-IN": detail_response(job_req_id="R-IN", description_html="<p>should not fetch</p>"),
            },
        )
        patch_requester(monkeypatch, requester)

        # Budget for exactly 2 detail fetches: proves the intl posting was
        # never charged against the budget (both domestic postings still
        # get enriched despite appearing after the international one, which
        # would not fit if the intl posting had consumed a detail slot).
        endpoint = make_endpoint(max_pages=1, max_detail_fetches=2)
        jobs = WorkdayAdapter(endpoint).fetch(timeout=10)
        by_id = {j.id: j for j in jobs}
        # Never enriched: no detail GET spent on it, so no description. It
        # still carries a published_at because that comes for free from the
        # list response's own postedOn text, not from a detail fetch.
        assert by_id["acmehealth:R-IN"].description == ""
        assert by_id["acmehealth:R-US"].description == "US role"
        assert by_id["acmehealth:R-US2"].description == "US role 2"


# ── Abort behavior (403 / 429 / non-JSON) ───────────────────────────────────

class TestAbortBehavior:
    def test_403_aborts_tenant_immediately_no_retry(self, monkeypatch):
        requester = FakeRequester(
            fail_on_call=1,  # fails on the landing GET itself
            fail_error=AtsFetchError("HTTP 403 for landing", http_status=403),
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint()
        with pytest.raises(AtsFetchError) as excinfo:
            WorkdayAdapter(endpoint).fetch(timeout=10)
        assert excinfo.value.http_status == 403
        # No retry loop: exactly one request was attempted.
        assert len(requester.calls) == 1

    def test_429_on_list_post_aborts_tenant(self, monkeypatch):
        requester = FakeRequester(
            fail_on_call=2,  # landing GET succeeds, first list POST 429s
            fail_error=AtsFetchError("HTTP 429 for list", http_status=429),
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint()
        with pytest.raises(AtsFetchError) as excinfo:
            WorkdayAdapter(endpoint).fetch(timeout=10)
        assert excinfo.value.http_status == 429
        assert len(requester.calls) == 2

    def test_non_json_response_aborts_tenant(self, monkeypatch):
        requester = FakeRequester(
            fail_on_call=2,
            fail_error=AtsFetchError("Non-JSON response from x"),
        )
        patch_requester(monkeypatch, requester)

        endpoint = make_endpoint()
        with pytest.raises(AtsFetchError) as excinfo:
            WorkdayAdapter(endpoint).fetch(timeout=10)
        assert excinfo.value.http_status is None
        assert len(requester.calls) == 2

    def test_abort_propagates_through_fetch_jobs_dispatch(self, monkeypatch):
        requester = FakeRequester(fail_on_call=1)
        patch_requester(monkeypatch, requester)
        endpoint = make_endpoint()
        with pytest.raises(AtsFetchError):
            fetch_jobs(endpoint, timeout=10)

    def test_abort_records_exactly_one_endpoint_failure(self, monkeypatch):
        """Mirrors ats_poller.run()'s try/except: a raised AtsFetchError from
        fetch_jobs is routed through the existing backoff machinery
        (update_endpoint_failure), same as every other adapter.
        """
        from ats_poller import update_endpoint_failure

        requester = FakeRequester(fail_on_call=1)
        patch_requester(monkeypatch, requester)
        endpoint = make_endpoint()
        endpoint["consecutive_failures"] = 0

        try:
            fetch_jobs(endpoint, timeout=10)
            pytest.fail("expected AtsFetchError")
        except AtsFetchError as exc:
            update_endpoint_failure(endpoint, exc, "2026-07-07T12:00:00-07:00")

        assert endpoint["consecutive_failures"] == 1
        assert endpoint["status"] in {"error", "failing"}


# ── Discovery URL parsing ───────────────────────────────────────────────────

class TestDiscoveryUrlParsing:
    def test_bare_career_site_url(self):
        import ats_discovery

        result = ats_discovery.parse_workday_career_url(
            "https://bannerhealth.wd108.myworkdayjobs.com/Careers"
        )
        assert result == {"tenant": "bannerhealth", "host": "wd108", "site": "Careers"}

    def test_locale_prefixed_job_url(self):
        import ats_discovery

        result = ats_discovery.parse_workday_career_url(
            "https://elevancehealth.wd1.myworkdayjobs.com/en-US/ANT/job/Community-Health-Worker_JR192386"
        )
        assert result == {"tenant": "elevancehealth", "host": "wd1", "site": "ANT"}

    def test_cigna_style_url(self):
        import ats_discovery

        result = ats_discovery.parse_workday_career_url(
            "https://cigna.wd5.myworkdayjobs.com/cignacareers/"
        )
        assert result == {"tenant": "cigna", "host": "wd5", "site": "cignacareers"}

    def test_non_workday_url_returns_empty(self):
        import ats_discovery

        assert ats_discovery.parse_workday_career_url(
            "https://careers.unitedhealthgroup.com/search-jobs"
        ) == {}

    def test_empty_url_returns_empty(self):
        import ats_discovery

        assert ats_discovery.parse_workday_career_url("") == {}

    def test_endpoint_from_source_wires_pilot_configs(self):
        import ats_discovery

        sources = {e["company"]: e for e in ats_discovery.load_sources()}
        for company, tenant in (
            ("Banner Health", "bannerhealth"),
            ("Elevance Health", "elevancehealth"),
            ("The Cigna Group", "cigna"),
        ):
            endpoint = ats_discovery.endpoint_from_source(sources[company])
            assert endpoint["ats"] == "workday"
            assert endpoint["partial_board"] is True
            assert endpoint["workday"]["tenant"] == tenant
            assert endpoint["workday"]["queries"]
            assert endpoint["api_url"].startswith(
                f"https://{tenant}."
            ) and endpoint["api_url"].endswith("/jobs")
            assert endpoint["status"] != "unsupported"

            from ats_poller import endpoint_is_pollable

            endpoint["status"] = "pending"
            assert endpoint_is_pollable(endpoint) is True


# ── min_poll_interval skip logic ────────────────────────────────────────────

class TestMinPollInterval:
    def test_due_when_never_polled(self):
        from ats_poller import workday_tenant_due

        endpoint = make_endpoint()
        state: dict[str, Any] = {}
        run_at_dt = datetime.now(timezone.utc)
        assert workday_tenant_due(endpoint, state, run_at_dt) is True

    def test_not_due_when_polled_recently(self):
        from ats_poller import workday_tenant_due, workday_tenant_key

        endpoint = make_endpoint(min_poll_interval_hours=12)
        run_at_dt = datetime.now(timezone.utc)
        last_polled = (run_at_dt - timedelta(hours=1)).isoformat()
        state = {"workday_tenant_polls": {workday_tenant_key(endpoint): last_polled}}
        assert workday_tenant_due(endpoint, state, run_at_dt) is False

    def test_due_after_interval_elapses(self):
        from ats_poller import workday_tenant_due, workday_tenant_key

        endpoint = make_endpoint(min_poll_interval_hours=12)
        run_at_dt = datetime.now(timezone.utc)
        last_polled = (run_at_dt - timedelta(hours=13)).isoformat()
        state = {"workday_tenant_polls": {workday_tenant_key(endpoint): last_polled}}
        assert workday_tenant_due(endpoint, state, run_at_dt) is True

    def test_respects_custom_interval(self):
        from ats_poller import workday_tenant_due, workday_tenant_key

        endpoint = make_endpoint(min_poll_interval_hours=1)
        run_at_dt = datetime.now(timezone.utc)
        last_polled = (run_at_dt - timedelta(hours=2)).isoformat()
        state = {"workday_tenant_polls": {workday_tenant_key(endpoint): last_polled}}
        assert workday_tenant_due(endpoint, state, run_at_dt) is True

    def test_tenant_key_format(self):
        from ats_poller import workday_tenant_key

        endpoint = make_endpoint()
        assert workday_tenant_key(endpoint) == "acmehealth.wd5.careers"
