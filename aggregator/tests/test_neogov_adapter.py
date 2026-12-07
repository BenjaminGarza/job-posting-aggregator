"""Offline tests for the NEOGOV adapter using saved real responses."""
from __future__ import annotations

from pathlib import Path

import pytest

import ats_adapter_neogov as ng
from ats_adapter_neogov import NeogovAdapter, parse_detail_page, parse_list_page
from ats_adapters import AtsFetchError

FIX = Path(__file__).parent / "fixtures" / "neogov"
LIST_HTML = (FIX / "list_mesaaz_technician.html").read_text(encoding="utf8")
DETAIL_HTML = (FIX / "detail_mesaaz_5556737.html").read_text(encoding="utf8")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ng, "_neogov_jitter_sleep", lambda: None)


def endpoint(**cfg):
    base = {"agency": "mesaaz", "queries": ["technician"], "max_pages": 2,
            "max_detail_fetches": 2, "default_location": "Mesa, AZ"}
    base.update(cfg)
    return {"company": "City of Mesa", "ats": "neogov", "neogov": base}


def test_parse_list_page():
    items, total = parse_list_page(LIST_HTML)
    assert total == 6
    assert len(items) == 6
    first = items[0]
    assert first["id"] == "5558578"
    assert first["title"] == "Environmental Technician"
    assert first["path"].startswith("/careers/mesaaz/jobs/5558578/")
    assert "Full Time" in first["meta"]
    assert first["snippet"].startswith("This recruitment")


def test_parse_detail_page():
    d = parse_detail_page(DETAIL_HTML)
    assert d["date"] == "2026-11-26"
    assert d["location"] == "Mesa, AZ"
    assert "<" not in d["description"] and d["description"]


def test_fetch_maps_jobs_and_caps_detail(monkeypatch):
    calls = []

    def fake(self, url, *, ajax, timeout=20):
        calls.append(url)
        self.request_count += 1
        return LIST_HTML if ajax else DETAIL_HTML

    monkeypatch.setattr(NeogovAdapter, "_request", fake)
    jobs = NeogovAdapter(endpoint()).fetch(timeout=5)
    assert len(jobs) == 6
    assert jobs[0].id == "mesaaz:5558578"
    assert jobs[0].ats == "neogov"
    assert jobs[0].published_at == "2026-11-26"
    assert jobs[0].url.startswith("https://www.governmentjobs.com/careers/mesaaz/jobs/")
    assert jobs[2].published_at == ""  # beyond detail cap
    assert jobs[2].location == "Mesa, AZ"
    # 1 list page (6 < 10 stops paging) + 2 detail fetches
    assert len(calls) == 3


def test_request_ceiling(monkeypatch):
    def fake(self, url, *, ajax, timeout=20):
        self.request_count += 1
        return LIST_HTML if ajax else DETAIL_HTML

    monkeypatch.setattr(NeogovAdapter, "_request", fake)
    a = NeogovAdapter(endpoint(max_detail_fetches=0))
    a.max_requests = 1
    jobs = a.fetch(timeout=5)
    assert a.request_count == 1
    assert all(j.published_at == "" for j in jobs)


def test_challenge_page_aborts(monkeypatch):
    monkeypatch.setattr(
        NeogovAdapter, "_request",
        lambda self, url, *, ajax, timeout=20: "<html>Just a moment...</html>",
    )
    with pytest.raises(AtsFetchError):
        NeogovAdapter(endpoint()).fetch(timeout=5)


def test_missing_agency():
    with pytest.raises(AtsFetchError):
        NeogovAdapter({"company": "x", "neogov": {}}).fetch(timeout=5)
