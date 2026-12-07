"""Pytest tests for source_health.py (GAP 3: silent coverage loss).

Every test runs against an isolated SOURCE_HEALTH_PATH under tmp_path via
the autouse fixture below, so real runtime state is never touched.
send_alert is monkeypatched directly on the source_health module, so
alert tests never emit real log output.
"""
from __future__ import annotations

import statistics

import pytest

import source_health


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    health_path = tmp_path / "source_health.json"
    monkeypatch.setattr(source_health, "SOURCE_HEALTH_PATH", health_path)
    return health_path


@pytest.fixture
def alert_calls(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(source_health, "send_alert", lambda title, body: calls.append((title, body)) or True)
    return calls


def test_record_first_poll():
    source_health.record_poll_result("Optum", 12, "2026-07-05T00:00:00+00:00")

    state = source_health.load_source_health()
    entry = state["sources"]["Optum"]
    assert entry["poll_history"] == [
        {"run_at": "2026-07-05T00:00:00+00:00", "job_count": 12, "endpoint_count": 1}
    ]
    assert entry["consecutive_zero_polls"] == 0
    assert entry["consecutive_drop_polls"] == 0
    assert entry["trailing_median"] == 12.0
    assert entry["alert_state"] == "ok"


def test_consecutive_zero_increments():
    source_health.record_poll_result("Optum", 5, "t0")
    source_health.record_poll_result("Optum", 0, "t1")
    source_health.record_poll_result("Optum", 0, "t2")

    state = source_health.load_source_health()
    assert state["sources"]["Optum"]["consecutive_zero_polls"] == 2


def test_nonzero_result_resets_zero_counter():
    source_health.record_poll_result("Optum", 0, "t0")
    source_health.record_poll_result("Optum", 0, "t1")
    source_health.record_poll_result("Optum", 4, "t2")

    state = source_health.load_source_health()
    assert state["sources"]["Optum"]["consecutive_zero_polls"] == 0


def test_alert_on_three_consecutive_zeros(alert_calls):
    results = [source_health.update_and_check({"Optum": 0}, f"t{i}") for i in range(3)]

    # Not enough history yet on the first two polls; the third crosses
    # CONSECUTIVE_ZERO_THRESHOLD with exactly 3 recorded polls.
    assert results[0] == []
    assert results[1] == []
    assert len(results[2]) == 1
    assert results[2][0]["company"] == "Optum"
    assert results[2][0]["type"] == "zero_results"
    assert "zero results" in results[2][0]["message"]
    assert len(alert_calls) == 1


def test_no_duplicate_alert(alert_calls):
    for i in range(3):
        source_health.update_and_check({"Optum": 0}, f"t{i}")
    assert len(alert_calls) == 1

    more_alerts = source_health.update_and_check({"Optum": 0}, "t3")

    assert more_alerts == []
    assert len(alert_calls) == 1


def test_alert_clears_on_recovery(alert_calls):
    for i in range(3):
        source_health.update_and_check({"Optum": 0}, f"t{i}")
    assert len(alert_calls) == 1

    source_health.update_and_check({"Optum": 8}, "t3")

    state = source_health.load_source_health()
    entry = state["sources"]["Optum"]
    assert entry["alert_state"] == "ok"
    assert entry["consecutive_zero_polls"] == 0


def test_drop_detection(alert_calls):
    for i in range(5):
        source_health.update_and_check({"Optum": 20}, f"base{i}")

    results = [source_health.update_and_check({"Optum": 2}, f"drop{i}") for i in range(3)]

    state = source_health.load_source_health()
    entry = state["sources"]["Optum"]
    assert entry["consecutive_drop_polls"] == 3
    assert results[0] == []
    assert results[1] == []
    assert len(results[2]) == 1
    assert results[2][0]["company"] == "Optum"
    assert results[2][0]["type"] == "coverage_drop"
    assert "dropped >80%" in results[2][0]["message"]
    assert len(alert_calls) == 1


def test_trailing_median_calculation():
    counts = [10, 12, 8, 14, 9]
    for i, count in enumerate(counts):
        source_health.record_poll_result("Optum", count, f"t{i}")

    state = source_health.load_source_health()
    assert state["sources"]["Optum"]["trailing_median"] == statistics.median(counts)

    # Push well past the trailing window so only the most recent
    # TRAILING_WINDOW entries should feed the median.
    extra = [100] * source_health.TRAILING_WINDOW
    for i, count in enumerate(extra):
        source_health.record_poll_result("Optum", count, f"extra{i}")

    state = source_health.load_source_health()
    recent_expected = ([*counts, *extra])[-source_health.TRAILING_WINDOW:]
    assert state["sources"]["Optum"]["trailing_median"] == statistics.median(recent_expected)


def test_skip_alert_with_insufficient_history(alert_calls):
    source_health.record_poll_result("Optum", 0, "t0")
    source_health.record_poll_result("Optum", 0, "t1")

    state = source_health.load_source_health()
    alerts = source_health.check_source_alerts(state)

    assert alerts == []
    assert alert_calls == []
    assert state["sources"]["Optum"]["alert_state"] == "ok"


def test_multiple_streaking_sources_batch_into_one_alert_call(alert_calls):
    for i in range(3):
        source_health.update_and_check({"Optum": 0, "Foothold": 0}, f"t{i}")

    state = source_health.load_source_health()
    assert state["sources"]["Optum"]["consecutive_zero_polls"] == 3
    assert state["sources"]["Foothold"]["consecutive_zero_polls"] == 3

    # Two sources crossed the threshold in the same check run, but that
    # must still produce exactly one send_alert call, not one per source.
    assert len(alert_calls) == 1
    title, body = alert_calls[0]
    assert "2 sources" in title
    assert "Optum" in body
    assert "Foothold" in body


def test_batches_mixed_zero_and_drop_alerts_into_one_call(alert_calls):
    state = {
        "sources": {
            "Optum": {
                "poll_history": [
                    {"run_at": "t0", "job_count": 0, "endpoint_count": 1}
                ]
                * 3,
                "consecutive_zero_polls": 3,
                "consecutive_drop_polls": 0,
                "trailing_median": 0.0,
                "alert_state": "ok",
            },
            "Foothold": {
                "poll_history": [
                    {"run_at": "t0", "job_count": 2, "endpoint_count": 1}
                ]
                * 3,
                "consecutive_zero_polls": 0,
                "consecutive_drop_polls": 3,
                "trailing_median": 20.0,
                "alert_state": "ok",
            },
        }
    }

    alerts = source_health.check_source_alerts(state)

    assert len(alerts) == 2
    assert {a["type"] for a in alerts} == {"zero_results", "coverage_drop"}
    assert len(alert_calls) == 1
    title, body = alert_calls[0]
    assert "2 sources" in title
    assert "Optum" in body
    assert "Foothold" in body


def test_single_streaking_source_alert_title_uses_singular(alert_calls):
    for i in range(3):
        source_health.update_and_check({"Optum": 0}, f"t{i}")

    assert len(alert_calls) == 1
    title, _body = alert_calls[0]
    assert title == "Source Coverage Alert: 1 source"


def test_history_trimming():
    total = source_health.TRAILING_WINDOW * 2 + 5
    for i in range(total):
        source_health.record_poll_result("Optum", i, f"t{i}")

    state = source_health.load_source_health()
    history = state["sources"]["Optum"]["poll_history"]

    assert len(history) == source_health.TRAILING_WINDOW * 2
    assert history[-1]["job_count"] == total - 1
    assert history[0]["job_count"] == total - (source_health.TRAILING_WINDOW * 2)
