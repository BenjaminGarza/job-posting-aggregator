"""Per-source coverage health tracking for the ATS poller (GAP 3).

The poller can run clean (exit code 0, no errors) while a source has
silently stopped returning any jobs at all, or has quietly lost most of
its coverage after a site change. Neither case trips an error, so nobody
notices until someone happens to look. This module gives the poller a
place to record each source's per-poll job count and a way to check that
history for two anomaly shapes:

    1. A source goes to zero results and stays there for several polls
       in a row (total coverage loss, e.g. an endpoint quietly starts
       returning an empty list instead of a job feed).
    2. A source keeps returning results, but far fewer than its own
       recent normal range, for several polls in a row (partial coverage
       loss, e.g. a site redesign that only some queries survive).

Tracking is per-source (company name), not per-query, because the
poller's own state already tracks per-query detail and this module only
needs to answer "is this source's overall coverage healthy."

State file schema (runtime/source_health.json):

    {
      "version": 1,
      "updated_at": "<ISO 8601>",
      "sources": {
        "<company>": {
          "poll_history": [
            {"run_at": "<ISO 8601>", "job_count": <int>, "endpoint_count": <int>},
            ...
          ],
          "consecutive_zero_polls": <int>,
          "consecutive_drop_polls": <int>,
          "trailing_median": <float> | null,
          "alert_state": "ok" | "alerted_zero" | "alerted_drop"
        }
      }
    }

poll_history is appended in chronological order (oldest first), trimmed
to the most recent TRAILING_WINDOW * 2 entries. trailing_median is the
median job_count over the most recent TRAILING_WINDOW entries.

A "drop poll" is one whose job_count falls more than
DROP_PERCENT_THRESHOLD percent below the trailing median that was
established BEFORE that poll was recorded (comparing a poll to a
baseline that already includes it would let a sustained drop drag its
own baseline down and quietly stop counting as a drop).

Alerting is deliberately single-state per source (alert_state is one of
"ok", "alerted_zero", "alerted_drop") so a source is never alerted twice
for the same ongoing condition, and a zero-result streak takes priority
over a partial-drop streak when both happen to be true at once (total
loss is the more severe condition). alert_state resets to "ok" as soon
as the condition clears, so a later recurrence alerts again.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
SOURCE_HEALTH_PATH = RUNTIME_DIR / "source_health.json"
CONSECUTIVE_ZERO_THRESHOLD = 3
DROP_PERCENT_THRESHOLD = 80
DROP_CONSECUTIVE_THRESHOLD = 3
TRAILING_WINDOW = 10  # number of recent polls to compute median from

SCHEMA_VERSION = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_state() -> dict[str, Any]:
    return {"version": SCHEMA_VERSION, "updated_at": _now_iso(), "sources": {}}


def _fresh_source_entry() -> dict[str, Any]:
    return {
        "poll_history": [],
        "consecutive_zero_polls": 0,
        "consecutive_drop_polls": 0,
        "trailing_median": None,
        "alert_state": "ok",
    }


def load_source_health() -> dict[str, Any]:
    """Load or initialize the source health state.

    A missing file, an unreadable file, or a file whose top level is not
    the expected dict all fall back to a fresh empty state rather than
    raising: a corrupt health file must never block the poller run it is
    only meant to be observing.
    """
    if not SOURCE_HEALTH_PATH.exists():
        return _empty_state()
    try:
        with SOURCE_HEALTH_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    sources = data.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    data["sources"] = sources
    data.setdefault("version", SCHEMA_VERSION)
    return data


def record_poll_result(
    company: str,
    job_count: int,
    run_at: str,
    *,
    endpoint_count: int = 1,
) -> None:
    """Record a single source's poll result. Call once per company per poll run.

    Appends to poll_history (keeping the last TRAILING_WINDOW * 2
    entries), then updates consecutive_zero_polls, consecutive_drop_polls,
    and trailing_median for that source, and writes the state file back
    out atomically.
    """
    job_count = int(job_count)
    state = load_source_health()
    sources = state.setdefault("sources", {})
    entry = sources.get(company)
    if not isinstance(entry, dict):
        entry = _fresh_source_entry()

    history = list(entry.get("poll_history") or [])
    prior_median = entry.get("trailing_median")

    if job_count == 0:
        entry["consecutive_zero_polls"] = int(entry.get("consecutive_zero_polls", 0) or 0) + 1
    else:
        entry["consecutive_zero_polls"] = 0

    is_drop = False
    if isinstance(prior_median, (int, float)) and prior_median > 0:
        drop_threshold = prior_median * (1 - DROP_PERCENT_THRESHOLD / 100)
        if job_count < drop_threshold:
            is_drop = True
    if is_drop:
        entry["consecutive_drop_polls"] = int(entry.get("consecutive_drop_polls", 0) or 0) + 1
    else:
        entry["consecutive_drop_polls"] = 0

    history.append({"run_at": run_at, "job_count": job_count, "endpoint_count": int(endpoint_count)})
    history = history[-(TRAILING_WINDOW * 2):]
    entry["poll_history"] = history

    recent = history[-TRAILING_WINDOW:]
    entry["trailing_median"] = float(statistics.median(item["job_count"] for item in recent)) if recent else None

    sources[company] = entry
    state["sources"] = sources
    state.setdefault("version", SCHEMA_VERSION)
    state["updated_at"] = _now_iso()
    atomic_write_json(SOURCE_HEALTH_PATH, state)


def send_alert(title: str, body: str) -> bool:
    """Alert hook: log the alert as a warning. Replace to route elsewhere."""
    logger.warning("%s: %s", title, body)
    return True


def _send_batched_alert(alerts: list[dict[str, str]]) -> None:
    """Send exactly one notification summarizing every source newly alerted.

    check_source_alerts used to call send_alert once per streaking source
    inside its loop, so a single check run that caught several sources at
    once (e.g. a batch of newly added sources all misconfigured the same
    way) produced one notification per source, back to back. A reader only
    needs one notification per check run, so this collapses the whole
    run's findings into a single title (with the count) and a body listing
    every source's own message (name and streak length included).
    """
    count = len(alerts)
    noun = "source" if count == 1 else "sources"
    title = f"Source Coverage Alert: {count} {noun}"
    body = "\n".join(alert["message"] for alert in alerts)
    send_alert(title, body)


def check_source_alerts(state: dict[str, Any]) -> list[dict[str, str]]:
    """Check all sources in state for alert conditions. Returns new alerts.

    Alert conditions (checked per source, zero taking priority over drop
    when both are true):

    1. consecutive_zero_polls >= CONSECUTIVE_ZERO_THRESHOLD:
       "Source {company} has returned zero results for {N} consecutive polls"
    2. consecutive_drop_polls >= DROP_CONSECUTIVE_THRESHOLD:
       "Source {company} results dropped >{DROP_PERCENT_THRESHOLD}% from
       trailing median for {N} consecutive polls"

    Sources with fewer than 3 recorded polls are skipped entirely: there
    is not enough history yet to call a pattern real.

    Each source's alert_state is mutated in place on the passed-in state
    dict ("ok" -> "alerted_zero"/"alerted_drop" -> back to "ok" once the
    condition clears). An alert is only recorded, and only appears in the
    returned list, the first time a condition is newly detected; it is
    not repeated on every subsequent poll while the condition persists.

    Notification delivery is batched: this function itself never calls
    send_alert per source. It collects every newly-detected alert across
    all sources into one list, then -- if that list is non-empty -- makes
    a single call to send_alert (via _send_batched_alert) summarizing all
    of them together, so one check run never produces more than one
    notification regardless of how many sources are streaking at once.
    """
    alerts: list[dict[str, str]] = []
    sources = state.get("sources")
    if not isinstance(sources, dict):
        return alerts

    for company, entry in sources.items():
        if not isinstance(entry, dict):
            continue
        history = entry.get("poll_history") or []
        if len(history) < 3:
            continue

        zero_count = int(entry.get("consecutive_zero_polls", 0) or 0)
        drop_count = int(entry.get("consecutive_drop_polls", 0) or 0)
        current_state = entry.get("alert_state", "ok")

        zero_condition = zero_count >= CONSECUTIVE_ZERO_THRESHOLD
        drop_condition = drop_count >= DROP_CONSECUTIVE_THRESHOLD

        if zero_condition:
            if current_state != "alerted_zero":
                message = (
                    f"Source {company} has returned zero results for "
                    f"{zero_count} consecutive polls"
                )
                alerts.append({"company": company, "type": "zero_results", "message": message})
            entry["alert_state"] = "alerted_zero"
        elif drop_condition:
            if current_state != "alerted_drop":
                message = (
                    f"Source {company} results dropped >{DROP_PERCENT_THRESHOLD}% "
                    f"from trailing median for {drop_count} consecutive polls"
                )
                alerts.append({"company": company, "type": "coverage_drop", "message": message})
            entry["alert_state"] = "alerted_drop"
        else:
            entry["alert_state"] = "ok"

    if alerts:
        _send_batched_alert(alerts)

    return alerts


def update_and_check(
    poll_results: dict[str, int],
    run_at: str,
) -> list[dict[str, str]]:
    """Convenience: record all results and check for alerts.

    poll_results is {company: job_count}. Records each source's poll,
    then runs check_source_alerts over the freshly updated state and
    persists any alert_state transitions that check produced. Returns
    the list of new alerts to send (already sent via send_alert
    by check_source_alerts; the return value is for callers that want to
    log or report what fired).
    """
    for company, job_count in poll_results.items():
        record_poll_result(company, job_count, run_at)

    state = load_source_health()
    alerts = check_source_alerts(state)
    state["updated_at"] = _now_iso()
    atomic_write_json(SOURCE_HEALTH_PATH, state)
    return alerts
