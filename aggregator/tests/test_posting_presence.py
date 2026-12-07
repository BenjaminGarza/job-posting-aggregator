"""Pytest tests for posting_presence.py.

Covers cross-poll presence tracking for full-board leads (present /
absent / posting_closed transitions, partial-board exclusion).

All tests use tmp_path fixtures via monkeypatch and never touch the real
runtime state files.
"""
from __future__ import annotations

import posting_presence


def _configure_paths(monkeypatch, tmp_path):
    presence_path = tmp_path / "runtime" / "posting_presence.json"
    monkeypatch.setattr(posting_presence, "PRESENCE_STATE_PATH", presence_path)
    return presence_path


def test_presence_tracks_present_lead(monkeypatch, tmp_path):
    presence_path = _configure_paths(monkeypatch, tmp_path)

    lead_id = "lever:CompanyA:job123"
    polled_leads = {lead_id: {"company": "CompanyA", "ats": "lever"}}

    summary = posting_presence.update_presence(
        polled_leads,
        live_lead_ids={lead_id},
        polled_companies={"CompanyA"},
        run_at="2026-07-05T10:00:00+00:00",
    )

    assert summary["reset_present"] == 1
    state = posting_presence.load_presence_state()
    entry = state["leads"][lead_id]
    assert entry["consecutive_absent_polls"] == 0
    assert entry["status"] == "present"
    assert presence_path.exists()


def test_presence_tracks_absent_lead(monkeypatch, tmp_path):
    _configure_paths(monkeypatch, tmp_path)

    lead_id = "lever:CompanyA:job123"
    polled_leads = {lead_id: {"company": "CompanyA", "ats": "lever"}}

    summary = posting_presence.update_presence(
        polled_leads,
        live_lead_ids=set(),
        polled_companies={"CompanyA"},
        run_at="2026-07-05T10:00:00+00:00",
    )

    assert summary["incremented_absent"] == 1
    state = posting_presence.load_presence_state()
    entry = state["leads"][lead_id]
    assert entry["consecutive_absent_polls"] == 1
    assert entry["status"] != "posting_closed"


def test_presence_marks_closed_after_threshold(monkeypatch, tmp_path):
    _configure_paths(monkeypatch, tmp_path)

    lead_id = "lever:CompanyA:job123"
    polled_leads = {lead_id: {"company": "CompanyA", "ats": "lever"}}

    posting_presence.update_presence(
        polled_leads,
        live_lead_ids=set(),
        polled_companies={"CompanyA"},
        run_at="2026-07-05T10:00:00+00:00",
    )
    summary = posting_presence.update_presence(
        polled_leads,
        live_lead_ids=set(),
        polled_companies={"CompanyA"},
        run_at="2026-07-06T10:00:00+00:00",
    )

    assert summary["newly_closed"] == 1
    state = posting_presence.load_presence_state()
    entry = state["leads"][lead_id]
    assert entry["consecutive_absent_polls"] == 2
    assert entry["status"] == "posting_closed"


def test_presence_skips_partial_board(monkeypatch, tmp_path):
    _configure_paths(monkeypatch, tmp_path)

    lead_id = "talentbrew:Optum:job999"
    polled_leads = {lead_id: {"company": "Optum", "ats": "talentbrew"}}

    summary = posting_presence.update_presence(
        polled_leads,
        live_lead_ids=set(),
        polled_companies={"Optum"},
        run_at="2026-07-05T10:00:00+00:00",
        partial_board_companies={"Optum"},
    )

    assert summary["tracked"] == 0
    assert summary["skipped_partial_board"] == 1
    state = posting_presence.load_presence_state()
    assert lead_id not in state["leads"]


def test_presence_resets_on_return(monkeypatch, tmp_path):
    _configure_paths(monkeypatch, tmp_path)

    lead_id = "lever:CompanyA:job123"
    polled_leads = {lead_id: {"company": "CompanyA", "ats": "lever"}}

    posting_presence.update_presence(
        polled_leads,
        live_lead_ids=set(),
        polled_companies={"CompanyA"},
        run_at="2026-07-05T10:00:00+00:00",
    )
    state = posting_presence.load_presence_state()
    assert state["leads"][lead_id]["consecutive_absent_polls"] == 1

    summary = posting_presence.update_presence(
        polled_leads,
        live_lead_ids={lead_id},
        polled_companies={"CompanyA"},
        run_at="2026-07-06T10:00:00+00:00",
    )

    assert summary["reset_present"] == 1
    state = posting_presence.load_presence_state()
    entry = state["leads"][lead_id]
    assert entry["consecutive_absent_polls"] == 0
    assert entry["status"] == "present"
