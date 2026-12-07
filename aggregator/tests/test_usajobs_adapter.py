"""Offline tests for the USAJOBS adapter using fixtures built from the documented API shape."""
from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest

import ats_adapter_usajobs as uj
from ats_adapter_usajobs import UsajobsAdapter, load_credentials, map_descriptor, pay_text
from ats_adapters import AtsFetchError, fetch_jobs

SECRET_KEY = "SECRETKEY123"
SECRET_UA = "someone@example.com"


def descriptor(pid="VA-26-001", title="IT Specialist (Customer Support)", **over):
    d = {
        "PositionID": pid,
        "PositionTitle": title,
        "PositionURI": f"https://www.usajobs.gov/job/{pid[-3:]}",
        "ApplyURI": [f"https://www.usajobs.gov/job/{pid[-3:]}/apply"],
        "PositionLocationDisplay": "Phoenix, Arizona",
        "PositionLocation": [{"LocationName": "Phoenix, Arizona"}],
        "OrganizationName": "Veterans Health Administration",
        "DepartmentName": "Department of Veterans Affairs",
        "PublicationStartDate": "2026-12-01T00:00:00.0000",
        "ApplicationCloseDate": "2026-12-20T23:59:59.9970",
        "PositionRemuneration": [
            {"MinimumRange": "52921.0", "MaximumRange": "68797.0", "RateIntervalCode": "PA"}
        ],
        "UserArea": {
            "Details": {
                "JobSummary": "Provides <b>help desk</b> support.",
                "MajorDuties": ["Resolve tickets.", "Image laptops."],
                "QualificationSummary": "One year of IT experience.",
            }
        },
    }
    d.update(over)
    return d


def payload(*descs):
    return {
        "SearchResult": {
            "SearchResultCount": len(descs),
            "SearchResultItems": [{"MatchedObjectId": d["PositionID"], "MatchedObjectDescriptor": d} for d in descs],
        }
    }


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(uj, "_usajobs_jitter_sleep", lambda: None)
    monkeypatch.setenv("USAJOBS_API_KEY", SECRET_KEY)
    monkeypatch.setenv("USAJOBS_USER_AGENT", SECRET_UA)
    monkeypatch.setattr(uj, "USAJOBS_ENV_FILE", uj.Path("does-not-exist.env"))


def endpoint(**cfg):
    base = {"queries": ["help desk"], "location": "Phoenix, Arizona", "radius": 50,
            "include_remote": True, "date_posted_days": 21, "results_per_page": 100, "max_pages": 2}
    base.update(cfg)
    return {"company": "USAJOBS", "ats": "usajobs", "usajobs": base}


class FakeResponse:
    def __init__(self, body):
        self._b = json.dumps(body).encode()
        self.headers = type("H", (), {"get_content_charset": lambda s: "utf-8"})()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def install(monkeypatch, responder):
    calls = []

    def fake(request, timeout=None, context=None):
        calls.append(request)
        out = responder(request, len(calls))
        if isinstance(out, Exception):
            raise out
        return FakeResponse(out)

    monkeypatch.setattr(uj, "urlopen", fake)
    return calls


def test_map_descriptor_fields_and_pay_header():
    job = map_descriptor(descriptor())
    assert job.id == "VA-26-001"
    assert job.company == "Veterans Health Administration"
    assert job.department == "Department of Veterans Affairs"
    assert job.location == "Phoenix, Arizona"
    assert job.url == "https://www.usajobs.gov/job/001"
    assert job.canonical_apply_url == "https://www.usajobs.gov/job/001/apply"
    assert job.published_at == "2026-12-01"
    assert job.ats == "usajobs"
    assert "Pay: $52,921 to $68,797 per year" in job.description
    assert "Department of Veterans Affairs" in job.description
    assert "Resolve tickets." in job.description and "Image laptops." in job.description
    assert "One year of IT experience." in job.description
    assert "<b>" not in job.description


def test_pay_text_hourly_and_missing():
    d = descriptor(PositionRemuneration=[{"MinimumRange": "20.5", "MaximumRange": "20.5", "RateIntervalCode": "PH"}])
    assert pay_text(d) == "Pay: $20.50 per hour"
    assert pay_text(descriptor(PositionRemuneration=[])) == ""


def test_map_descriptor_requires_id_and_title():
    assert map_descriptor(descriptor(PositionID="")) is None


def test_fetch_dedupes_across_queries_and_runs_remote_scope(monkeypatch):
    calls = install(monkeypatch, lambda r, n: payload(descriptor()))
    jobs = UsajobsAdapter(endpoint(queries=["a", "b"])).fetch(timeout=5)
    assert [j.id for j in jobs] == ["VA-26-001"]
    assert len(calls) == 4  # 2 queries x (location + remote), page 1 only (short page)
    urls = [c.full_url for c in calls]
    assert any("LocationName=Phoenix%2C+Arizona" in u and "Radius=50" in u for u in urls)
    assert any("RemoteIndicator=True" in u for u in urls)
    assert all("WhoMayApply=public" in u and "DatePosted=21" in u for u in urls)


def test_headers_sent_but_never_in_urls(monkeypatch):
    calls = install(monkeypatch, lambda r, n: payload(descriptor()))
    UsajobsAdapter(endpoint(include_remote=False)).fetch(timeout=5)
    req = calls[0]
    assert req.get_header("Authorization-key") == SECRET_KEY
    assert req.get_header("User-agent") == SECRET_UA
    assert SECRET_KEY not in req.full_url and SECRET_UA not in req.full_url


def test_pagination_stops_on_short_page(monkeypatch):
    descs = [descriptor(pid=f"X-{i:03d}") for i in range(2)]
    calls = install(monkeypatch, lambda r, n: payload(*descs))
    jobs = UsajobsAdapter(endpoint(include_remote=False, results_per_page=2, max_pages=2)).fetch(timeout=5)
    assert len(calls) == 2 and len(jobs) == 2


def test_request_ceiling(monkeypatch):
    descs = [descriptor(pid=f"X-{i:03d}") for i in range(2)]
    calls = install(monkeypatch, lambda r, n: payload(*descs))
    UsajobsAdapter(endpoint(queries=["a"], include_remote=True, results_per_page=2, max_pages=2)).fetch(timeout=5)
    assert len(calls) == 4


@pytest.mark.parametrize("code", [401, 403, 429])
def test_abort_on_auth_and_rate_limit(monkeypatch, code):
    def responder(r, n):
        return HTTPError(r.full_url, code, "x", {}, io.BytesIO(b""))

    calls = install(monkeypatch, responder)
    with pytest.raises(AtsFetchError) as info:
        UsajobsAdapter(endpoint(queries=["a", "b"])).fetch(timeout=5)
    assert info.value.http_status == code
    assert len(calls) == 1
    assert SECRET_KEY not in str(info.value) and SECRET_UA not in str(info.value)


def test_bad_shape_raises(monkeypatch):
    install(monkeypatch, lambda r, n: {"nope": 1})
    with pytest.raises(AtsFetchError):
        UsajobsAdapter(endpoint()).fetch(timeout=5)


def test_missing_credentials_raise_without_request(monkeypatch):
    monkeypatch.delenv("USAJOBS_USER_AGENT")
    calls = install(monkeypatch, lambda r, n: payload())
    with pytest.raises(AtsFetchError) as info:
        UsajobsAdapter(endpoint()).fetch(timeout=5)
    msg = str(info.value)
    assert "USAJOBS credentials missing: set USAJOBS_USER_AGENT" in msg
    assert SECRET_KEY not in msg
    assert calls == []


def test_credentials_from_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("USAJOBS_API_KEY")
    monkeypatch.delenv("USAJOBS_USER_AGENT")
    f = tmp_path / "u.env"
    f.write_text("# c\nUSAJOBS_API_KEY=filekey\nUSAJOBS_USER_AGENT=me@example.com\n", encoding="utf8")
    assert load_credentials(f) == ("filekey", "me@example.com")


def test_env_beats_file(monkeypatch, tmp_path):
    f = tmp_path / "u.env"
    f.write_text("USAJOBS_API_KEY=filekey\nUSAJOBS_USER_AGENT=file@example.com\n", encoding="utf8")
    assert load_credentials(f) == (SECRET_KEY, SECRET_UA)


def test_fetch_jobs_dispatch(monkeypatch):
    install(monkeypatch, lambda r, n: payload(descriptor()))
    jobs = fetch_jobs(endpoint(include_remote=False), timeout=5)
    assert jobs and jobs[0].ats == "usajobs"
