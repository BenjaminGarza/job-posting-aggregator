from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import pytest

import ats_poller as p
from ats_adapters import AtsFetchError, Job

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def wd(n, **kw):
    base = {
        "company": f"Co{n}",
        "ats": "workday",
        "api_url": "http://x",
        "status": "ok",
        "monitor_status": "active",
        "workday": {"tenant": f"t{n}", "host": "h.example", "site": "s"},
    }
    base.update(kw)
    return base


def key(n):
    return p.workday_tenant_key(wd(n))


def test_budget_default_env_and_config(monkeypatch):
    monkeypatch.delenv("WORKDAY_TENANTS_PER_RUN", raising=False)
    assert p.workday_tenants_per_run({}) == 4
    assert p.workday_tenants_per_run({"workday_tenants_per_run": 7}) == 7
    monkeypatch.setenv("WORKDAY_TENANTS_PER_RUN", "2")
    assert p.workday_tenants_per_run({"workday_tenants_per_run": 7}) == 2
    monkeypatch.setenv("WORKDAY_TENANTS_PER_RUN", "junk")
    assert p.workday_tenants_per_run({"workday_tenants_per_run": 7}) == 7


def test_selection_lru_order_never_polled_first():
    due = [wd(i) for i in range(1, 7)]
    state = {
        "workday_tenant_polls": {
            key(1): iso(NOW - timedelta(hours=13)),
            key(2): iso(NOW - timedelta(hours=40)),
            key(3): iso(NOW - timedelta(hours=20)),
            key(5): iso(NOW - timedelta(hours=90)),
        }
    }
    chosen, skipped = p.select_workday_budget(due, state, 4)
    # 4 and 6 never polled (original order), then 5 (oldest), then 2
    assert [e["company"] for e in chosen] == ["Co4", "Co6", "Co5", "Co2"]
    assert [e["company"] for e in skipped] == ["Co3", "Co1"]


def test_rotation_covers_all_tenants():
    due = [wd(i) for i in range(1, 11)]
    state = {"workday_tenant_polls": {}}
    seen = []
    for run in range(3):
        chosen, _ = p.select_workday_budget(due, state, 4)
        seen += [e["company"] for e in chosen]
        for e in chosen:
            state["workday_tenant_polls"][p.workday_tenant_key(e)] = iso(
                NOW + timedelta(hours=13 * (run + 1))
            )
    assert sorted(set(seen)) == sorted(e["company"] for e in due)
    assert len(seen[:8]) == len(set(seen[:8]))


def test_cooldown_helper():
    assert p.workday_cooldown_until({}, NOW) is None
    st = {p.WORKDAY_COOLDOWN_STATE_KEY: iso(NOW + timedelta(hours=1))}
    assert p.workday_cooldown_until(st, NOW) is not None
    st = {p.WORKDAY_COOLDOWN_STATE_KEY: iso(NOW - timedelta(seconds=1))}
    assert p.workday_cooldown_until(st, NOW) is None


def test_bot_signal():
    assert p.is_workday_bot_signal(AtsFetchError("x", http_status=429))
    assert p.is_workday_bot_signal(AtsFetchError("x", http_status=403))
    assert p.is_workday_bot_signal(AtsFetchError("Non-JSON response from u"))
    assert not p.is_workday_bot_signal(AtsFetchError("x", http_status=500))
    assert not p.is_workday_bot_signal(AtsFetchError("Timeout fetching u"))


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKDAY_TENANTS_PER_RUN", raising=False)
    monkeypatch.setattr(p, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(p, "LAST_RUN_PATH", tmp_path / "last.json")
    monkeypatch.setattr(p, "LOG_PATH", tmp_path / "poller.log")
    monkeypatch.setattr(p, "ENDPOINTS_PATH", tmp_path / "endpoints.json")
    monkeypatch.setattr(p, "load_config", lambda: {})
    monkeypatch.setattr(p, "load_leads", lambda: {"leads": {}})
    monkeypatch.setattr(p, "save_leads", lambda d: None)
    monkeypatch.setattr(p, "update_scores", lambda d: 0)
    monkeypatch.setattr(p, "mark_expired", lambda *a, **k: 0)
    monkeypatch.setattr(p, "mark_stale", lambda *a, **k: 0)
    monkeypatch.setattr(p, "prune_old_leads", lambda d: 0)
    monkeypatch.setattr(p, "compute_stats", lambda d: {})
    monkeypatch.setattr(
        p,
        "write_fresh_leads",
        lambda d: {"markdown_path": "x", "fresh_count": 0,
                   "needs_timestamp_review_count": 0},
    )
    removed = []
    monkeypatch.setattr(
        p, "mark_removed_for_company",
        lambda state, company, keys, run_at: removed.append(company) or 0,
    )
    h = type("H", (), {})()
    h.removed = removed
    h.tmp = tmp_path
    h.polled = []
    h.fail_with = {}
    h.endpoints = []

    def fake_fetch(endpoint, timeout=0):
        h.polled.append(endpoint["company"])
        exc = h.fail_with.get(endpoint["company"])
        if exc:
            raise exc
        return []

    monkeypatch.setattr(p, "fetch_jobs", fake_fetch)
    monkeypatch.setattr(p, "load_endpoints", lambda args: h.endpoints)

    def go():
        args = argparse.Namespace(
            bootstrap=True, company=[], limit=None,
            timeout=1, delay_seconds=0, refresh_endpoints=False,
        )
        assert p.run(args) == 0
        return json.loads((tmp_path / "last.json").read_text(encoding="utf-8"))

    h.go = go
    return h


def test_run_budget_skips_without_failing_or_expiring(harness):
    harness.endpoints = [wd(i) for i in range(1, 8)]
    summary = harness.go()
    assert harness.polled == ["Co1", "Co2", "Co3", "Co4"]
    assert summary["workday_polled"] == 4
    assert summary["workday_skipped_budget"] == 3
    assert summary["workday_breaker"] == {"state": "none", "until": ""}
    assert summary["errors"] == 0
    for e in harness.endpoints[4:]:
        assert not e.get("consecutive_failures")
        assert "last_checked" not in e
    assert sorted(harness.removed) == ["Co1", "Co2", "Co3", "Co4"]
    state = json.loads((harness.tmp / "state.json").read_text(encoding="utf-8"))
    assert len(state["workday_tenant_polls"]) == 4
    # next run rotates to the remaining tenants (min-interval gate excludes 1-4)
    harness.polled.clear()
    summary = harness.go()
    assert harness.polled == ["Co5", "Co6", "Co7"]
    assert summary["workday_skipped_budget"] == 0


def test_run_breaker_trips_on_429_and_cooldown_persists(harness):
    harness.endpoints = [wd(i) for i in range(1, 8)]
    harness.fail_with["Co2"] = AtsFetchError("HTTP 429 for u", http_status=429)
    summary = harness.go()
    assert harness.polled == ["Co1", "Co2"]
    assert summary["workday_breaker"]["state"] == "tripped"
    assert summary["workday_breaker"]["until"]
    assert summary["workday_skipped_breaker"] == 2
    assert summary["workday_skipped_budget"] == 3
    assert summary["errors"] == 1
    assert harness.endpoints[1]["consecutive_failures"] == 1
    for e in harness.endpoints[2:]:
        assert not e.get("consecutive_failures")
    state = json.loads((harness.tmp / "state.json").read_text(encoding="utf-8"))
    until = datetime.fromisoformat(state["workday_global_cooldown_until"])
    assert timedelta(hours=5) < until - datetime.now(timezone.utc) <= timedelta(hours=6, minutes=1)

    # next run: cooldown honored, nothing polled
    harness.polled.clear()
    harness.fail_with.clear()
    summary = harness.go()
    assert harness.polled == []
    assert summary["workday_breaker"]["state"] == "active"
    assert summary["workday_skipped_cooldown"] == 6
    assert summary["workday_polled"] == 0
    assert harness.endpoints[1]["consecutive_failures"] == 1

    # after the cooldown lapses, polling resumes
    state["workday_global_cooldown_until"] = iso(NOW - timedelta(days=30))
    (harness.tmp / "state.json").write_text(json.dumps(state), encoding="utf-8")
    summary = harness.go()
    assert harness.polled
    assert summary["workday_breaker"]["state"] == "none"


def test_non_workday_endpoints_unaffected_by_breaker(harness):
    other = {"company": "Gh", "ats": "greenhouse", "api_url": "http://x",
             "status": "ok", "monitor_status": "active"}
    harness.endpoints = [wd(1), other]
    harness.fail_with["Co1"] = AtsFetchError("HTTP 429", http_status=429)
    summary = harness.go()
    assert "Gh" in harness.polled
    assert summary["workday_breaker"]["state"] == "tripped"


# ---- Oracle HCM family ----

def orc(n, ats="oracle_hcm", **kw):
    base = {
        "company": f"Orc{n}",
        "ats": ats,
        "api_url": "http://x",
        "status": "ok",
        "monitor_status": "active",
        "partial_board": True,
        "oracle_hcm": {"host": f"h{n}.oraclecloud.com", "site": "CX"},
    }
    base.update(kw)
    return base


def test_supported_and_family():
    assert "oracle_hcm" in p.SUPPORTED_ATS and "oracle" in p.SUPPORTED_ATS
    assert p.endpoint_family(orc(1)) == "oracle_hcm"
    assert p.endpoint_family(orc(1, ats="oracle")) == "oracle_hcm"
    assert p.endpoint_family(wd(1)) == "workday"
    assert p.endpoint_family({"ats": "greenhouse"}) is None
    assert p.tenant_key(orc(1)) == "h1.oraclecloud.com.cx"
    # workday key format unchanged
    assert p.workday_tenant_key(wd(1)) == "t1.h.example.s"


def test_oracle_gate_uses_own_state_key():
    e = orc(1)
    state = {"oracle_hcm_tenant_polls": {p.tenant_key(e): iso(NOW - timedelta(hours=3))}}
    assert not p.tenant_due(e, state, NOW)
    state["oracle_hcm_tenant_polls"][p.tenant_key(e)] = iso(NOW - timedelta(hours=13))
    assert p.tenant_due(e, state, NOW)
    # workday polls do not affect oracle gate
    assert p.tenant_due(e, {"workday_tenant_polls": {p.tenant_key(e): iso(NOW)}}, NOW)
    e["oracle_hcm"]["min_poll_interval_hours"] = 1
    state["oracle_hcm_tenant_polls"][p.tenant_key(e)] = iso(NOW - timedelta(hours=2))
    assert p.tenant_due(e, state, NOW)


def test_oracle_budget_env_config_and_selection(monkeypatch):
    monkeypatch.delenv("ORACLE_HCM_TENANTS_PER_RUN", raising=False)
    assert p.tenants_per_run("oracle_hcm", {}) == 4
    assert p.tenants_per_run("oracle_hcm", {"oracle_hcm_tenants_per_run": 2}) == 2
    monkeypatch.setenv("ORACLE_HCM_TENANTS_PER_RUN", "1")
    assert p.tenants_per_run("oracle_hcm", {"oracle_hcm_tenants_per_run": 2}) == 1
    assert p.tenants_per_run("workday", {}) == 4  # independent budgets
    due = [orc(i) for i in range(1, 5)]
    state = {"oracle_hcm_tenant_polls": {
        p.tenant_key(due[0]): iso(NOW - timedelta(hours=14)),
        p.tenant_key(due[1]): iso(NOW - timedelta(hours=50)),
    }}
    chosen, skipped = p.select_tenant_budget(due, state, 3, "oracle_hcm")
    assert [e["company"] for e in chosen] == ["Orc3", "Orc4", "Orc2"]
    assert [e["company"] for e in skipped] == ["Orc1"]


def test_run_oracle_budget_summary_and_state(harness):
    harness.endpoints = [orc(i) for i in range(1, 7)] + [wd(1)]
    summary = harness.go()
    assert harness.polled == ["Co1", "Orc1", "Orc2", "Orc3", "Orc4"] or \
        sorted(harness.polled) == ["Co1", "Orc1", "Orc2", "Orc3", "Orc4"]
    assert summary["oracle_polled"] == 4
    assert summary["oracle_skipped_budget"] == 2
    assert summary["oracle_breaker"] == {"state": "none", "until": ""}
    assert summary["workday_polled"] == 1
    for e in harness.endpoints[4:6]:
        assert not e.get("consecutive_failures")
    state = json.loads((harness.tmp / "state.json").read_text(encoding="utf-8"))
    assert len(state["oracle_hcm_tenant_polls"]) == 4
    assert len(state["workday_tenant_polls"]) == 1
    harness.polled.clear()
    harness.go()
    assert sorted(harness.polled) == ["Orc5", "Orc6"]


def test_oracle_breaker_independent_of_workday(harness):
    harness.endpoints = [orc(1), orc(2), orc(3), wd(1), wd(2)]
    harness.fail_with["Orc2"] = AtsFetchError("HTTP 429 for u", http_status=429)
    summary = harness.go()
    assert summary["oracle_breaker"]["state"] == "tripped"
    assert summary["oracle_skipped_breaker"] == 1
    assert "Orc3" not in harness.polled
    assert summary["workday_breaker"]["state"] == "none"
    assert summary["workday_polled"] == 2
    assert harness.endpoints[1]["consecutive_failures"] == 1
    assert not harness.endpoints[2].get("consecutive_failures")
    state = json.loads((harness.tmp / "state.json").read_text(encoding="utf-8"))
    assert "oracle_hcm_global_cooldown_until" in state
    assert "workday_global_cooldown_until" not in state

    # next run: oracle cooled down, workday (min interval) nothing due anyway
    harness.polled.clear()
    harness.fail_with.clear()
    summary = harness.go()
    assert not [c for c in harness.polled if c.startswith("Orc")]
    assert summary["oracle_breaker"]["state"] == "active"
    assert summary["oracle_skipped_cooldown"] == 2


def test_workday_breaker_does_not_stop_oracle(harness):
    harness.endpoints = [wd(1), wd(2), orc(1), orc(2)]
    harness.fail_with["Co1"] = AtsFetchError("Non-JSON response from u")
    summary = harness.go()
    assert summary["workday_breaker"]["state"] == "tripped"
    assert summary["workday_skipped_breaker"] == 1
    assert summary["oracle_polled"] == 2
    assert summary["oracle_breaker"]["state"] == "none"
