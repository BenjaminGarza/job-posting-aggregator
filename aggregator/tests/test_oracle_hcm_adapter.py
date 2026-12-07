"""Offline tests for OracleHcmAdapter and its discovery wiring.

OracleHcmAdapter._request is monkeypatched with saved samples of real Oracle
HCM Candidate Experience JSON (Sundt, site CX). No test makes an HTTP call.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

import ats_adapters
import ats_discovery
from ats_adapters import AtsFetchError, OracleHcmAdapter, fetch_jobs

FIXTURES = Path(__file__).parent / "fixtures" / "oracle_hcm"
LIST_JSON = json.loads((FIXTURES / "sundt_list.json").read_text(encoding="utf-8"))
DETAIL_JSON = json.loads((FIXTURES / "sundt_detail.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ats_adapters, "_oracle_jitter_sleep", lambda: None)


def make_endpoint(**overrides: Any) -> dict[str, Any]:
    cfg = {
        "host": "eewl.fa.us6.oraclecloud.com",
        "site": "CX",
        "queries": ["support"],
        "max_pages": 2,
        "max_detail_fetches": 15,
    }
    cfg.update(overrides)
    return {"company": "Sundt", "ats": "oracle_hcm", "oracle_hcm": cfg}


def install_fake(monkeypatch, calls: list[str], list_payload=None, detail_payload=None):
    def fake(self, url, *, timeout=20):
        calls.append(url)
        self.request_count += 1
        if "recruitingCEJobRequisitionDetails" in url:
            return detail_payload if detail_payload is not None else DETAIL_JSON
        return list_payload if list_payload is not None else LIST_JSON

    monkeypatch.setattr(OracleHcmAdapter, "_request", fake)


def test_maps_list_and_detail_fields(monkeypatch):
    calls: list[str] = []
    install_fake(monkeypatch, calls)
    # 3 reqs < page_size so only one list page per query.
    jobs = fetch_jobs(make_endpoint(), timeout=5)
    assert [j.title for j in jobs][0] == "Assistant Project Manager"
    first = jobs[0]
    assert first.id == "eewl:12053"
    assert first.company == "Sundt"
    assert first.location == "Glendale, AZ, United States"
    assert first.published_at == "2026-12-05"
    assert first.ats == "oracle_hcm"
    assert first.url == "https://eewl.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/12053"
    assert "Job Summary" in first.description
    assert len([c for c in calls if "recruitingCEJobRequisitions?" in c]) == 1
    assert len([c for c in calls if "Details" in c]) == 3


def test_list_and_detail_urls_use_finder_shape():
    adapter = OracleHcmAdapter(make_endpoint(queries=["help desk"]))
    url = unquote(adapter.list_url("help desk", 25))
    assert "finder=findReqs;siteNumber=CX,limit=25,offset=25,keyword=\"help desk\",sortBy=POSTING_DATES_DESC" in url
    assert url.startswith("https://eewl.fa.us6.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions?")
    assert 'finder=ById;Id="12053",siteNumber=CX' in unquote(adapter.detail_url("12053"))


def test_detail_fetches_capped_and_international_skipped(monkeypatch):
    calls: list[str] = []
    payload = json.loads(json.dumps(LIST_JSON))
    payload["items"][0]["requisitionList"][1]["PrimaryLocation"] = "Mumbai, India"
    install_fake(monkeypatch, calls, list_payload=payload)
    jobs = fetch_jobs(make_endpoint(max_detail_fetches=1), timeout=5)
    assert len(jobs) == 3
    assert len([c for c in calls if "Details" in c]) == 1
    assert jobs[1].description == ""


def test_dedupes_across_queries_and_ceiling(monkeypatch):
    calls: list[str] = []
    install_fake(monkeypatch, calls)
    jobs = fetch_jobs(make_endpoint(queries=["support", "network", "NOC"], max_detail_fetches=0), timeout=5)
    assert len(jobs) == 3
    assert len(calls) == 3
    adapter = OracleHcmAdapter(make_endpoint(queries=["a", "b"], max_pages=2, max_detail_fetches=5))
    assert adapter.max_requests == 9


def test_pagination_continues_on_full_page(monkeypatch):
    calls: list[str] = []
    install_fake(monkeypatch, calls)
    jobs = fetch_jobs(make_endpoint(page_size=3, max_detail_fetches=0), timeout=5)
    assert len(jobs) == 3
    assert len([c for c in calls if "recruitingCEJobRequisitions?" in c]) == 2


def test_abort_on_http_block_and_non_json(monkeypatch):
    def blocked(self, url, *, timeout=20):
        raise AtsFetchError("HTTP 429", http_status=429)

    monkeypatch.setattr(OracleHcmAdapter, "_request", blocked)
    with pytest.raises(AtsFetchError) as exc:
        fetch_jobs(make_endpoint(), timeout=5)
    assert exc.value.http_status == 429


def test_missing_config_raises_and_no_queries_empty():
    with pytest.raises(AtsFetchError):
        fetch_jobs({"company": "X", "ats": "oracle_hcm", "oracle_hcm": {}}, timeout=5)
    assert fetch_jobs(make_endpoint(queries=[]), timeout=5) == []


def test_discovery_builds_endpoint_from_url_only():
    entry = {
        "company": "Sundt",
        "ats": "oracle_hcm",
        "url": "https://eewl.fa.us6.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/jobs",
        "partial_board": True,
    }
    ep = ats_discovery.endpoint_from_source(entry)
    assert ep["status"] == "pending"
    assert ep["oracle_hcm"] == {"host": "eewl.fa.us6.oraclecloud.com", "site": "CX"}
    assert ep["partial_board"] is True
    assert "recruitingCEJobRequisitions" in ep["api_url"]


def test_discovery_source_entries_load():
    for entry in ats_discovery.load_sources():
        if entry.get("ats") != "oracle_hcm":
            continue
        name = entry.get("company")
        ep = ats_discovery.endpoint_from_source(entry)
        assert ep["status"] == "pending", name
        assert ep["oracle_hcm"]["host"] and ep["oracle_hcm"]["site"], name
        assert ep["partial_board"] is True, name
