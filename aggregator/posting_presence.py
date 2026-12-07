"""Cross-poll presence tracking for full-board ATS postings.

For FULL-BOARD sources (greenhouse, lever, ashby; not partial-board
sources like keyword-scoped endpoints), a job that disappears from the
board means the posting closed. The poller already marks the underlying
state["jobs"] record "removed" (mark_removed_for_company) and the lead
itself "expired" (mark_expired).

This module tracks, per lead, how many consecutive polls it has been
absent from a full-board source. After CONSECUTIVE_ABSENT_THRESHOLD
consecutive absences the lead is marked "posting_closed".

This module does not call an LLM and does not edit any other file in the
repo; it is wired into the poller by a caller.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atomic_io import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
PRESENCE_STATE_PATH = RUNTIME_DIR / "posting_presence.json"
CONSECUTIVE_ABSENT_THRESHOLD = 2


def _load_json_default(path: Path, default: Any) -> Any:
    """Load JSON from path, returning default if missing or unreadable.

    Unlike atomic_io.read_json_or_none, a parse failure here is swallowed
    rather than raised -- presence tracking is a best-effort reconciliation
    pass and must not take down a poller run because of a damaged sidecar
    file. Callers that need strict corruption detection should use
    read_json_or_none directly.
    """
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def load_presence_state() -> dict[str, Any]:
    """Load or initialize the presence state."""
    data = _load_json_default(PRESENCE_STATE_PATH, None)
    if not isinstance(data, dict):
        return {"version": 1, "updated_at": None, "leads": {}}
    data.setdefault("version", 1)
    data.setdefault("updated_at", None)
    data.setdefault("leads", {})
    return data


def _company_for(lead_id: str, lead_dict: dict[str, Any] | None) -> str:
    company = str((lead_dict or {}).get("company") or "")
    if company:
        return company
    # Fall back to parsing "ats:company:jobid" if the lead record itself
    # is missing a company field.
    parts = lead_id.split(":")
    if len(parts) >= 2:
        return parts[1]
    return ""


def update_presence(
    polled_leads: dict[str, dict[str, Any]],
    live_lead_ids: set[str],
    polled_companies: set[str],
    run_at: str,
    *,
    partial_board_companies: set[str] | None = None,
) -> dict[str, Any]:
    """Update presence tracking after a poll run.

    For each lead in polled_leads whose company was polled this run (and
    is NOT partial-board):
      - If the lead's job key is in live_lead_ids: reset
        consecutive_absent_polls to 0 and mark status "present".
      - If the lead's job key is NOT in live_lead_ids: increment
        consecutive_absent_polls and mark status "absent", or
        "posting_closed" once consecutive_absent_polls reaches
        CONSECUTIVE_ABSENT_THRESHOLD.

    Leads whose company was not polled this run, or whose company is in
    partial_board_companies, are left untouched (and never gain a presence
    entry the first time they are seen).

    Returns a summary dict with counts.
    """
    state = load_presence_state()
    leads_state: dict[str, Any] = state.setdefault("leads", {})

    partial_lower = {c.strip().lower() for c in (partial_board_companies or set())}
    polled_lower = {c.strip().lower() for c in polled_companies}

    tracked = 0
    reset_present = 0
    incremented_absent = 0
    newly_closed = 0
    skipped_partial_board = 0
    skipped_unpolled = 0

    for lead_id, lead_dict in polled_leads.items():
        company = _company_for(lead_id, lead_dict)
        company_lower = company.strip().lower()

        if company_lower in partial_lower:
            skipped_partial_board += 1
            continue
        if company_lower not in polled_lower:
            skipped_unpolled += 1
            continue

        entry = leads_state.get(lead_id)
        if not isinstance(entry, dict):
            entry = {
                "consecutive_absent_polls": 0,
                "last_present_poll": None,
                "last_absent_poll": None,
                "board_source": company,
                "status": "present",
            }

        if lead_id in live_lead_ids:
            entry["consecutive_absent_polls"] = 0
            entry["last_present_poll"] = run_at
            entry["status"] = "present"
            reset_present += 1
        else:
            was_closed = entry.get("status") == "posting_closed"
            entry["consecutive_absent_polls"] = (
                int(entry.get("consecutive_absent_polls", 0)) + 1
            )
            entry["last_absent_poll"] = run_at
            if entry["consecutive_absent_polls"] >= CONSECUTIVE_ABSENT_THRESHOLD:
                entry["status"] = "posting_closed"
                if not was_closed:
                    newly_closed += 1
            else:
                entry["status"] = "absent"
            incremented_absent += 1

        entry["board_source"] = company
        leads_state[lead_id] = entry
        tracked += 1

    state["updated_at"] = run_at
    atomic_write_json(PRESENCE_STATE_PATH, state)

    return {
        "tracked": tracked,
        "reset_present": reset_present,
        "incremented_absent": incremented_absent,
        "newly_closed": newly_closed,
        "skipped_partial_board": skipped_partial_board,
        "skipped_unpolled": skipped_unpolled,
    }
