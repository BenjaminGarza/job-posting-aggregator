from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import ats_leads as L
from ats_scoring import LeadScore

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
RUN_AT = NOW.isoformat(timespec="seconds")


@pytest.fixture(autouse=True)
def runtime(tmp_path):
    original = L.RUNTIME_DIR
    L.configure_paths(tmp_path)
    yield tmp_path
    L.configure_paths(original)


def job(job_id="1", published=NOW, **kw):
    base = dict(
        id=job_id, company="Acme", title="Backend Engineer", location="Remote, US",
        url=f"https://example.com/jobs/{job_id}", ats="greenhouse",
        published_at=published.isoformat(timespec="seconds"), description="Python role",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def score(**kw):
    base = dict(fit_score=70, freshness_multiplier=1.0, lead_quality=70.0, priority_tier=2,
                match_reasons=["title: x"], eligibility_decision="ALLOW")
    base.update(kw)
    return LeadScore(**base)


def test_add_then_refresh_updates_scores_and_payload():
    data = {"leads": {}}
    lead = L.add_lead(data, job(), score(), "MATCH", RUN_AT)
    assert lead.id == "greenhouse:Acme:1"
    stored = data["leads"][lead.id]
    assert stored["lead_status"] == "new" and stored["first_seen"] == RUN_AT

    later = (NOW + timedelta(hours=4)).isoformat(timespec="seconds")
    changed = job(title="Senior Backend Engineer")
    assert L.refresh_lead(data, changed, score(fit_score=88, priority_tier=1), "MATCH", later)
    assert stored["title"] == "Senior Backend Engineer"
    assert stored["fit_score"] == 88 and stored["priority_tier"] == 1
    assert stored["last_seen"] == later and stored["first_seen"] == RUN_AT


def test_refresh_ignores_unknown_and_inactive_leads():
    data = {"leads": {}}
    assert not L.refresh_lead(data, job(), score(), "MATCH", RUN_AT)
    L.add_lead(data, job(), score(), "MATCH", RUN_AT)
    L.mark_skipped(data, "greenhouse:Acme:1")
    assert not L.refresh_lead(data, job(), score(), "MATCH", RUN_AT)


def test_refresh_retires_eligibility_filtered_lead():
    data = {"leads": {}}
    L.add_lead(data, job(), score(), "MATCH", RUN_AT)
    filtered = score(eligibility_decision="FILTER", eligibility_reasons=["non-US location"])
    assert L.refresh_lead(data, job(), filtered, "MATCH", RUN_AT)
    lead = data["leads"]["greenhouse:Acme:1"]
    assert lead["lead_status"] == "filtered" and "non-US" in lead["notes"]


def test_stale_age_is_21_days_and_unknown_timestamps_stay_flagged():
    assert L.STALE_AGE_DAYS == 21
    data = {"leads": {}}
    L.add_lead(data, job("old", NOW - timedelta(days=22)), score(), "MATCH", RUN_AT)
    L.add_lead(data, job("edge", NOW - timedelta(days=20, hours=23)), score(), "MATCH", RUN_AT)
    L.add_lead(data, job("none", NOW, published_at=""), score(), "MATCH", RUN_AT)
    assert L.mark_stale(data, RUN_AT, now=NOW) == 1
    leads = data["leads"]
    assert leads["greenhouse:Acme:old"]["lead_status"] == "stale"
    assert leads["greenhouse:Acme:old"]["stale_cutoff_days"] == 21
    assert leads["greenhouse:Acme:edge"]["lead_status"] == "new"
    assert leads["greenhouse:Acme:none"]["timestamp_unknown"] is True
    assert leads["greenhouse:Acme:none"]["lead_status"] == "new"


def test_mark_expired_only_touches_polled_companies():
    data = {"leads": {}}
    L.add_lead(data, job("1"), score(), "MATCH", RUN_AT)
    L.add_lead(data, job("2"), score(), "MATCH", RUN_AT)
    L.add_lead(data, job("3", company="Other"), score(), "MATCH", RUN_AT)
    assert L.mark_expired(data, {"Acme:1"}, {"Acme"}, RUN_AT) == 1
    leads = data["leads"]
    assert leads["greenhouse:Acme:1"]["lead_status"] == "new"
    assert leads["greenhouse:Acme:2"]["lead_status"] == "expired"
    assert leads["greenhouse:Other:3"]["lead_status"] == "new"  # not polled this run


def test_compute_stats_counts_by_status():
    data = {"leads": {}}
    for n in range(5):
        L.add_lead(data, job(str(n)), score(), "MATCH", RUN_AT)
    L.add_lead(data, job("nots", published_at=""), score(), "MATCH", RUN_AT)
    L.mark_skipped(data, "greenhouse:Acme:0", "no")
    L.mark_filtered(data, "greenhouse:Acme:1", RUN_AT, "title")
    L.mark_expired(data, set(), {"Acme"}, RUN_AT)
    stats = L.compute_stats(data)
    assert stats["total_surfaced"] == 6
    assert stats["skipped"] == 1 and stats["filtered"] == 1
    assert stats["expired"] == 4 and stats["currently_active"] == 0
    assert data["stats"] == stats


def test_prune_archives_old_expired_leads_only(runtime):
    data = {"leads": {}}
    L.add_lead(data, job("old"), score(), "MATCH", (NOW - timedelta(days=100)).isoformat())
    L.add_lead(data, job("recent"), score(), "MATCH", (NOW - timedelta(days=10)).isoformat())
    L.add_lead(data, job("active"), score(), "MATCH", (NOW - timedelta(days=100)).isoformat())
    L.mark_expired(data, {"Acme:active"}, {"Acme"}, RUN_AT)
    assert L.prune_old_leads(data, now=NOW) == 1
    assert "greenhouse:Acme:old" not in data["leads"]
    assert {"greenhouse:Acme:recent", "greenhouse:Acme:active"} <= set(data["leads"])
    assert (runtime / "leads_archive.json").exists()


def test_save_and_load_roundtrip_and_age_helpers(runtime):
    data = L.load_leads()
    assert data["leads"] == {}
    L.add_lead(data, job(), score(), "MATCH", RUN_AT)
    L.save_leads(data)
    assert L.load_leads()["leads"]["greenhouse:Acme:1"]["company"] == "Acme"
    assert L.parse_iso_datetime("2026-12-06T12:00:00Z") == NOW
    assert L.parse_iso_datetime("2026-12-06T12:00:00") == NOW
    assert L.parse_iso_datetime("garbage") is None
    lead = {"published_at": (NOW - timedelta(hours=2)).isoformat()}
    assert L.published_age_seconds(lead, NOW) == 7200
    assert L.published_age_seconds({"published_at": ""}, NOW) is None
