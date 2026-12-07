from __future__ import annotations

from datetime import datetime, timedelta, timezone

import ats_poller as p
from ats_adapters import AtsFetchError

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def ep(**kw):
    base = {"company": "Acme", "ats": "workday", "api_url": "http://x", "status": "ok",
            "monitor_status": "active"}
    base.update(kw)
    return base


def fail(endpoint, exc, n=1):
    for _ in range(n):
        p.update_endpoint_failure(endpoint, exc, iso(NOW))


def test_classification():
    assert p.classify_failure(AtsFetchError("x", http_status=404)) == "permanent"
    assert p.classify_failure(AtsFetchError("x", http_status=410)) == "permanent"
    for status in (None, 500, 503, 429):
        assert p.classify_failure(AtsFetchError("x", http_status=status)) == "transient"
    assert p.is_network_failure(AtsFetchError("Timeout fetching u"))
    assert not p.is_network_failure(AtsFetchError("x", http_status=500))


def test_transient_never_parks():
    e = ep()
    fail(e, AtsFetchError("Timeout fetching u"), 50)
    assert e["monitor_status"] == "active"
    assert e["consecutive_failures"] == 50
    assert p.endpoint_is_pollable(e)


def test_permanent_parks_after_six_and_resets_on_other_error():
    e = ep()
    fail(e, AtsFetchError("HTTP 404", http_status=404), 5)
    assert e["monitor_status"] == "active"
    fail(e, AtsFetchError("Timeout"), 1)  # breaks the 404 streak
    assert e["consecutive_permanent_failures"] == 0
    fail(e, AtsFetchError("HTTP 404", http_status=404), 6)
    assert e["monitor_status"] == "needs_review"
    assert e["needs_review_since"]
    assert p.endpoint_due(e, NOW) == (False, "needs_review")


def test_backoff_schedule():
    assert p.backoff_hours(2) == 0
    assert p.backoff_hours(3) == 24
    assert p.backoff_hours(5) == 24
    assert p.backoff_hours(6) == 48
    assert p.backoff_hours(9) == 72
    assert p.backoff_hours(400) == 72
    e = ep(consecutive_failures=10, last_checked=iso(NOW - timedelta(hours=71)))
    assert p.endpoint_due(e, NOW) == (False, "cooldown")
    e["last_checked"] = iso(NOW - timedelta(hours=73))
    assert p.endpoint_due(e, NOW) == (True, "")
    e = ep(consecutive_failures=3, last_checked=iso(NOW - timedelta(hours=25)))
    assert p.endpoint_due(e, NOW) == (True, "")
    assert p.endpoint_due(ep(consecutive_failures=2), NOW) == (True, "")


def test_success_resets_everything():
    e = ep()
    fail(e, AtsFetchError("HTTP 404", http_status=404), 6)
    p.update_endpoint_success(e, [], iso(NOW))
    assert e["consecutive_failures"] == 0
    assert e["consecutive_permanent_failures"] == 0
    assert "needs_review_since" not in e


def test_unpark_legacy_transient_only():
    timeout_parked = ep(monitor_status="needs_review", http_status=0, consecutive_failures=6)
    moved = ep(monitor_status="needs_review", http_status=404, consecutive_failures=6)
    assert p.unpark_transient(timeout_parked)
    assert timeout_parked["monitor_status"] == "active"
    assert not p.unpark_transient(moved)
    assert moved["monitor_status"] == "needs_review"


def test_stuck_summary_contents():
    last_ok = NOW - timedelta(days=39)
    endpoints = [
        ep(company="Banner", consecutive_failures=8, last_ok=iso(last_ok), error="Timeout", http_status=0),
        ep(company="Moved", ats="lever", monitor_status="needs_review", consecutive_failures=6,
           http_status=404, error="HTTP 404", last_ok=iso(NOW - timedelta(days=100))),
        ep(company="Recent", consecutive_failures=4, last_ok=iso(NOW - timedelta(days=1))),
        ep(company="Healthy"),
        ep(company="NoApi", api_url="", consecutive_failures=9),
    ]
    stuck = {s["company"]: s for s in p.compute_stuck_endpoints(endpoints, NOW)}
    assert set(stuck) == {"Banner", "Moved"}
    assert stuck["Banner"]["reason"] == "failing_over_72h"
    assert stuck["Banner"]["days_since_last_ok"] == 39.0
    assert stuck["Banner"]["ats"] == "workday"
    assert stuck["Banner"]["error"] == "Timeout"
    assert stuck["Moved"]["reason"] == "needs_review"
    assert stuck["Moved"]["http_status"] == 404
    line = p.format_stuck_line(list(stuck.values()))
    assert line.startswith("WARNING: 2 stuck")
    assert "Banner [workday]" in line and "39.0d" in line


def test_family_failure_warning():
    out = p.family_failure_warnings(
        {"workday": [True, True, True], "greenhouse": [True, False], "lever": [True], "ashby": [False, False]}
    )
    assert [w["ats"] for w in out] == ["workday"]
    assert out[0]["attempted"] == 3
    assert "network or adapter" in out[0]["message"]


def test_alert_sent_once_per_signature_and_repeats_daily():
    sent = []
    state = {}
    stuck = [{"company": "A", "ats": "workday", "reason": "needs_review", "error": "e",
              "http_status": 0, "consecutive_failures": 6, "days_since_last_ok": 40.0}]
    send = lambda t, b: sent.append((t, b))
    assert p.alert_stuck_endpoints(stuck, [], state, NOW, sender=send)
    assert not p.alert_stuck_endpoints(stuck, [], state, NOW + timedelta(hours=6), sender=send)
    assert p.alert_stuck_endpoints(stuck, [], state, NOW + timedelta(hours=25), sender=send)
    assert len(sent) == 2 and "A [workday]" in sent[0][1]
    assert not p.alert_stuck_endpoints([], [], state, NOW, sender=send)
    assert "stuck_alert" not in state
