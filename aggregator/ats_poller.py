"""ATS poller: fetch every configured board, classify and score postings,
and maintain the lead registry.

Run loop per endpoint: fetch, filter, score, record state, mark removals. Around
that loop sit the pieces that keep a long-running poller polite and honest:

* endpoint health: failures back off, only HTTP 404/410 ever parks an endpoint
* per-family tenant budgets for hosts that rate-limit one IP across tenants
* a global breaker per family that stops the whole family on a 403/429 signal
* posting presence and source health tracking
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from atomic_io import atomic_write_json
from ats_adapters import (
    AtsFetchError,
    Job,
    fetch_jobs,
    is_aggregator_endpoint,
)
from ats_discovery import ENDPOINTS_PATH, ROOT, discover_endpoints, save_json
from ats_filters import classify_job, load_config
from ats_fresh_leads import write_fresh_leads
from ats_leads import (
    add_lead,
    compute_stats,
    load_leads,
    mark_expired,
    mark_filtered,
    mark_stale,
    prune_old_leads,
    refresh_lead,
    save_leads,
    update_scores,
)
from ats_scoring import score_job
from store import open_store

logger = logging.getLogger("ats_poller")

RUNTIME_DIR = ROOT / "runtime"
STATE_PATH = RUNTIME_DIR / "poller_state.json"
LOG_PATH = RUNTIME_DIR / "poller.log"
LAST_RUN_PATH = RUNTIME_DIR / "poller_last_run.json"
SUPPORTED_ATS = {
    "greenhouse",
    "lever",
    "ashby",
    "remotive",
    "smartrecruiters",
    "talentbrew",
    "workday",
    "oracle_hcm",
    "oracle",
    "neogov",
    "usajobs",
}
RETRYABLE_ENDPOINT_STATUSES = {"pending", "ok", "error", "failing"}
WORKDAY_DEFAULT_MIN_POLL_INTERVAL_HOURS = 12
# Workday rate limiting is shared across tenants from one IP (observed: 26
# tenants back to back, 429 on all but the first two). Cap how many tenants one
# run polls, and stop everything Workday-wide on a bot signal.
WORKDAY_DEFAULT_TENANTS_PER_RUN = 4
WORKDAY_GLOBAL_COOLDOWN_HOURS = 6
WORKDAY_COOLDOWN_STATE_KEY = "workday_global_cooldown_until"
# Shared-host throttled ATS families. Each has its own tenant budget, poll
# state, and breaker/cooldown; a trip in one family never affects the others.
THROTTLED_FAMILIES: dict[str, dict[str, str]] = {
    "workday": {
        "label": "Workday",
        "cfg_key": "workday",
        "polls_key": "workday_tenant_polls",
        "cooldown_key": WORKDAY_COOLDOWN_STATE_KEY,
        "env": "WORKDAY_TENANTS_PER_RUN",
        "budget_cfg": "workday_tenants_per_run",
        "prefix": "workday",
    },
    "oracle_hcm": {
        "label": "Oracle HCM",
        "cfg_key": "oracle_hcm",
        "polls_key": "oracle_hcm_tenant_polls",
        "cooldown_key": "oracle_hcm_global_cooldown_until",
        "env": "ORACLE_HCM_TENANTS_PER_RUN",
        "budget_cfg": "oracle_hcm_tenants_per_run",
        "prefix": "oracle",
    },
    # Government boards on governmentjobs.com share one host; pace them like Workday.
    "neogov": {
        "label": "NEOGOV",
        "cfg_key": "neogov",
        "polls_key": "neogov_agency_polls",
        "cooldown_key": "neogov_global_cooldown_until",
        "env": "NEOGOV_AGENCIES_PER_RUN",
        "budget_cfg": "neogov_agencies_per_run",
        "prefix": "neogov",
    },
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


atomic_json = atomic_write_json


def log(message: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = f"{now_iso()} {message}"
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(line)


def empty_state() -> dict[str, Any]:
    created = now_iso()
    return {"version": 1, "created_at": created, "updated_at": created, "jobs": {}}


def job_key(job: Job) -> str:
    return f"{job.company}:{job.id}"


def load_endpoints(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.refresh_endpoints or not ENDPOINTS_PATH.exists():
        log("discovering endpoints")
        endpoints = discover_endpoints(
            ROOT,
            test=True,
            timeout=args.timeout,
            delay_seconds=args.discovery_delay_seconds,
            limit=args.limit,
        )
        save_json(ENDPOINTS_PATH, endpoints)
        return endpoints
    return load_json(ENDPOINTS_PATH, [])


def endpoint_is_pollable(endpoint: dict[str, Any]) -> bool:
    return (
        endpoint.get("status") in RETRYABLE_ENDPOINT_STATUSES
        and endpoint.get("api_url")
        and endpoint.get("monitor_status", "active") == "active"
        and endpoint.get("ats") in SUPPORTED_ATS
    )


def parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


PERMANENT_HTTP_STATUSES = {404, 410}
PERMANENT_FAILURE_PARK_THRESHOLD = 6
FAILURE_BACKOFF_START = 3
STUCK_AFTER_DAYS = 3
STUCK_ALERT_REPEAT_HOURS = 24


def classify_failure(exc: AtsFetchError) -> str:
    """"permanent" for HTTP 404/410 (board moved), else "transient"
    (timeout, connection error, 5xx, 429, bad payload)."""
    if exc.http_status in PERMANENT_HTTP_STATUSES:
        return "permanent"
    return "transient"


def is_network_failure(exc: AtsFetchError) -> bool:
    """Failure with no HTTP response at all (timeout, DNS, connection reset)."""
    return not exc.http_status


def backoff_hours(failures: int) -> int:
    """Retry interval after repeated failures: 24h, then 48h, capped at 72h."""
    if failures < FAILURE_BACKOFF_START:
        return 0
    if failures < 6:
        return 24
    if failures < 9:
        return 48
    return 72


def unpark_transient(endpoint: dict[str, Any]) -> bool:
    """Return a needs_review endpoint to active when its failures were not
    HTTP 404/410. Transient failures must never park an endpoint, and older
    runs parked them on a bare failure count."""
    if endpoint.get("monitor_status") != "needs_review":
        return False
    if int(endpoint.get("http_status", 0) or 0) in PERMANENT_HTTP_STATUSES:
        return False
    endpoint["monitor_status"] = "active"
    endpoint.pop("needs_review_since", None)
    return True


def endpoint_due(endpoint: dict[str, Any], run_at_dt: datetime) -> tuple[bool, str]:
    if endpoint.get("monitor_status") == "needs_review":
        return False, "needs_review"
    failures = int(endpoint.get("consecutive_failures", 0) or 0)
    if failures < FAILURE_BACKOFF_START:
        return True, ""
    last_checked = parse_iso(endpoint.get("last_checked"))
    if last_checked is None:
        return True, ""
    if run_at_dt - last_checked >= timedelta(hours=backoff_hours(failures)):
        return True, ""
    return False, "cooldown"


def endpoint_family(endpoint: dict[str, Any]) -> str | None:
    """Throttled ATS family of an endpoint ("workday", "oracle_hcm") or None."""
    ats = str(endpoint.get("ats", "")).lower()
    if ats == "oracle":
        ats = "oracle_hcm"
    return ats if ats in THROTTLED_FAMILIES else None


def tenant_key(endpoint: dict[str, Any], family: str | None = None) -> str:
    family = family or endpoint_family(endpoint) or "workday"
    cfg = endpoint.get(THROTTLED_FAMILIES[family]["cfg_key"]) or {}
    host = str(cfg.get("host", "")).strip().lower()
    site = str(cfg.get("site", "")).strip().lower()
    if family == "workday":
        tenant = str(cfg.get("tenant", "")).strip().lower()
        return f"{tenant}.{host}.{site}"
    if family == "neogov":
        return str(cfg.get("agency", "")).strip().lower()
    return f"{host}.{site}"


def workday_tenant_key(endpoint: dict[str, Any]) -> str:
    return tenant_key(endpoint, "workday")


def tenant_due(
    endpoint: dict[str, Any], state: dict[str, Any], run_at_dt: datetime
) -> bool:
    """Politeness scheduling gate for throttled tenants.

    Workday and Oracle HCM boards move slowly, so polling one on every
    scheduled run is unnecessary request volume against a host that rate
    limits by IP. Each tenant is only actually polled once every
    min_poll_interval_hours (default 12h). State lives in poller_state.json:
    "workday_tenant_polls" (keyed tenant.host.site, unchanged) and
    "oracle_hcm_tenant_polls" (keyed host.site). This is independent of
    endpoint_due's failure-cooldown gate above.
    """
    family = endpoint_family(endpoint) or "workday"
    info = THROTTLED_FAMILIES[family]
    cfg = endpoint.get(info["cfg_key"]) or {}
    interval_hours = float(
        cfg.get("min_poll_interval_hours", WORKDAY_DEFAULT_MIN_POLL_INTERVAL_HOURS)
        or WORKDAY_DEFAULT_MIN_POLL_INTERVAL_HOURS
    )
    last_polled = parse_iso(
        state.get(info["polls_key"], {}).get(tenant_key(endpoint, family))
    )
    if last_polled is None:
        return True
    return run_at_dt - last_polled >= timedelta(hours=interval_hours)


workday_tenant_due = tenant_due


def tenants_per_run(family: str, config: dict[str, Any] | None = None) -> int:
    """Per-run tenant budget. The family env var wins, then the config key,
    then the default."""
    info = THROTTLED_FAMILIES[family]
    for raw in (
        os.environ.get(info["env"]),
        (config or {}).get(info["budget_cfg"]),
    ):
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return max(0, int(str(raw).strip()))
        except ValueError:
            continue
    return WORKDAY_DEFAULT_TENANTS_PER_RUN


def workday_tenants_per_run(config: dict[str, Any] | None = None) -> int:
    return tenants_per_run("workday", config)


def select_tenant_budget(
    due: list[dict[str, Any]],
    state: dict[str, Any],
    budget: int,
    family: str = "workday",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split due endpoints into (chosen, skipped). Chosen are the `budget`
    least recently polled (never polled first, stable on ties) and are
    returned in that rotation order."""
    polls = state.get(THROTTLED_FAMILIES[family]["polls_key"], {})

    def sort_key(item: tuple[int, dict[str, Any]]) -> tuple[Any, int]:
        last = parse_iso(polls.get(tenant_key(item[1], family)))
        # Never polled sorts first. Use the epoch timestamp for tz-safe order.
        return (last.timestamp() if last else float("-inf"), item[0])

    ordered = [ep for _, ep in sorted(enumerate(due), key=sort_key)]
    return ordered[:budget], ordered[budget:]


def select_workday_budget(
    due: list[dict[str, Any]], state: dict[str, Any], budget: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return select_tenant_budget(due, state, budget, "workday")


def family_cooldown_until(
    state: dict[str, Any], run_at_dt: datetime, family: str = "workday"
) -> datetime | None:
    """The family's global cooldown end if it is still in the future."""
    until = parse_iso(state.get(THROTTLED_FAMILIES[family]["cooldown_key"]))
    if until is not None and until > run_at_dt:
        return until
    return None


def workday_cooldown_until(
    state: dict[str, Any], run_at_dt: datetime
) -> datetime | None:
    return family_cooldown_until(state, run_at_dt, "workday")


def is_bot_signal(exc: AtsFetchError) -> bool:
    """HTTP 403/429 or a non-JSON body where JSON was expected: the signals
    the Workday and Oracle HCM adapters abort a tenant on."""
    if exc.http_status in (403, 429):
        return True
    return "non-json response" in str(exc).lower()


is_workday_bot_signal = is_bot_signal


def endpoint_selected(endpoint: dict[str, Any], companies: list[str]) -> bool:
    if not companies:
        return True
    company = str(endpoint.get("company", "")).lower()
    return any(part.lower() in company for part in companies)


def update_endpoint_success(
    endpoint: dict[str, Any], jobs: list[Job], run_at: str
) -> None:
    endpoint["status"] = "ok"
    endpoint["job_count"] = len(jobs)
    endpoint["last_checked"] = run_at
    endpoint["last_ok"] = run_at
    endpoint["http_status"] = 200
    endpoint["consecutive_failures"] = 0
    endpoint["consecutive_permanent_failures"] = 0
    endpoint.pop("error", None)
    endpoint.pop("last_failure_kind", None)
    endpoint.pop("needs_review_since", None)


def update_endpoint_failure(
    endpoint: dict[str, Any], exc: AtsFetchError, run_at: str
) -> None:
    failures = int(endpoint.get("consecutive_failures", 0) or 0) + 1
    endpoint["status"] = "failing" if failures >= 3 else "error"
    endpoint["last_checked"] = run_at
    endpoint["http_status"] = exc.http_status or 0
    endpoint["error"] = str(exc)
    endpoint["consecutive_failures"] = failures
    kind = classify_failure(exc)
    endpoint["last_failure_kind"] = kind
    if kind == "permanent":
        permanent = int(endpoint.get("consecutive_permanent_failures", 0) or 0) + 1
    else:
        permanent = 0
    endpoint["consecutive_permanent_failures"] = permanent
    if permanent >= PERMANENT_FAILURE_PARK_THRESHOLD:
        endpoint["monitor_status"] = "needs_review"
        endpoint["needs_review_since"] = run_at


def compute_stuck_endpoints(
    endpoints: list[dict[str, Any]], run_at_dt: datetime
) -> list[dict[str, Any]]:
    """Endpoints parked in needs_review, or failing with no success for more
    than STUCK_AFTER_DAYS days."""
    stuck: list[dict[str, Any]] = []
    for ep in endpoints:
        if not ep.get("api_url") or ep.get("ats") not in SUPPORTED_ATS:
            continue
        failures = int(ep.get("consecutive_failures", 0) or 0)
        parked = ep.get("monitor_status") == "needs_review"
        if not parked and failures == 0:
            continue
        last_ok = parse_iso(ep.get("last_ok"))
        days = (
            round((run_at_dt - last_ok).total_seconds() / 86400, 1)
            if last_ok
            else None
        )
        failing_long = failures >= FAILURE_BACKOFF_START and (
            days is None or days > STUCK_AFTER_DAYS
        )
        if not (parked or failing_long):
            continue
        stuck.append(
            {
                "company": str(ep.get("company", "")),
                "ats": str(ep.get("ats", "")),
                "reason": "needs_review" if parked else "failing_over_72h",
                "error": str(ep.get("error", "")),
                "http_status": int(ep.get("http_status", 0) or 0),
                "consecutive_failures": failures,
                "days_since_last_ok": days,
            }
        )
    return stuck


def family_failure_warnings(
    attempts: dict[str, list[bool]],
) -> list[dict[str, Any]]:
    """attempts maps ats -> per-endpoint list of "failed with a network-level
    error (timeout/connection, no HTTP response)" flags for endpoints attempted
    this run. Warn when two or more were attempted and every one failed that
    way: that points at the network or the adapter, not individual boards."""
    warnings = []
    for ats, flags in sorted(attempts.items()):
        if len(flags) >= 2 and all(flags):
            warnings.append(
                {
                    "ats": ats,
                    "attempted": len(flags),
                    "message": (
                        f"all {len(flags)} {ats} endpoints attempted this run failed "
                        "with timeouts/connection errors; looks like a network or "
                        "adapter problem, not individual boards"
                    ),
                }
            )
    return warnings


def format_stuck_line(stuck: list[dict[str, Any]]) -> str:
    parts = []
    for item in stuck:
        days = item["days_since_last_ok"]
        days_text = "never" if days is None else f"{days}d"
        parts.append(
            f"{item['company']} [{item['ats']}] {item['reason']} "
            f"last_ok={days_text} error={item['error'][:80]}"
        )
    return f"WARNING: {len(stuck)} stuck endpoint(s): " + "; ".join(parts)


def log_alert(title: str, body: str) -> None:
    """Default alert sender: the standard logging module, at WARNING."""
    logger.warning("%s\n%s", title, body)


def alert_stuck_endpoints(
    stuck: list[dict[str, Any]],
    family_warnings: list[dict[str, Any]],
    state: dict[str, Any],
    run_at_dt: datetime,
    sender: Any = None,
) -> bool:
    """Send one alert when the stuck set changes, then repeat every 24h while
    it persists, so a long outage is visible without a message every run.
    The sender defaults to logging. Returns True if an alert was sent."""
    if not stuck and not family_warnings:
        state.pop("stuck_alert", None)
        return False
    signature = sorted(f"{i['company']}|{i['ats']}|{i['reason']}" for i in stuck)
    signature += sorted(f"family|{w['ats']}" for w in family_warnings)
    previous = state.get("stuck_alert") or {}
    last_sent = parse_iso(previous.get("sent_at"))
    if (
        previous.get("signature") == signature
        and last_sent is not None
        and run_at_dt - last_sent < timedelta(hours=STUCK_ALERT_REPEAT_HOURS)
    ):
        return False
    sender = sender or log_alert
    body_lines = [w["message"] for w in family_warnings]
    body_lines += [format_stuck_line(stuck)] if stuck else []
    try:
        sender(f"ATS poller: {len(stuck)} stuck endpoint(s)", "\n".join(body_lines))
    except Exception as exc:
        log(f"WARNING: stuck endpoint alert failed: {exc}")
        return False
    state["stuck_alert"] = {"signature": signature, "sent_at": run_dt_iso(run_at_dt)}
    return True


def run_dt_iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def state_record(
    job: Job, run_at: str, filter_status: str, *, first_seen: str | None = None
) -> dict[str, Any]:
    return {
        "company": job.company,
        "title": job.title,
        "ats": job.ats,
        "id": job.id,
        "url": job.url,
        "location": job.location,
        "department": job.department,
        "published_at": job.published_at,
        "updated_at": job.updated_at,
        "timestamp_source": job.timestamp_source,
        "first_seen": first_seen or run_at,
        "last_seen": run_at,
        "filter_status": filter_status,
        "status": "seen",
    }


def mark_removed_for_company(
    state: dict[str, Any], company: str, current_keys: set[str], run_at: str
) -> int:
    removed = 0
    for key, record in state.get("jobs", {}).items():
        if record.get("company") != company:
            continue
        if key in current_keys or record.get("status") == "removed":
            continue
        record["status"] = "removed"
        record["removed_at"] = run_at
        removed += 1
    return removed


def mark_removed_by_key_set(
    state: dict[str, Any], ats: str, current_keys: set[str], run_at: str
) -> int:
    removed = 0
    for key, record in state.get("jobs", {}).items():
        if record.get("ats") != ats:
            continue
        if key in current_keys or record.get("status") == "removed":
            continue
        record["status"] = "removed"
        record["removed_at"] = run_at
        removed += 1
    return removed



def run(args: argparse.Namespace) -> int:
    run_at = now_iso()
    run_at_dt = datetime.fromisoformat(run_at)
    endpoints = load_endpoints(args)
    config = load_config()
    state_exists = STATE_PATH.exists()
    state = load_json(STATE_PATH, empty_state())
    state.setdefault("jobs", {})
    for _info in THROTTLED_FAMILIES.values():
        state.setdefault(_info["polls_key"], {})

    # First run (or --bootstrap) baselines state without counting every posting as new.
    bootstrap = args.bootstrap or not state_exists
    if bootstrap:
        log("bootstrap mode active: state will be populated, new-job counts suppressed")

    checked = 0
    fetched_jobs = 0
    new_jobs = 0
    errors = 0
    removed_jobs = 0
    store_errors = 0
    stored_inserted = 0
    stored_closed = 0
    skipped_cooldown = 0
    skipped_needs_review = 0
    skipped_min_interval = 0
    fam_stats: dict[str, dict[str, Any]] = {
        fam: {
            "polled": 0,
            "skipped_budget": 0,
            "skipped_cooldown": 0,
            "skipped_breaker": 0,
            "breaker": "none",
            "until": "",
        }
        for fam in THROTTLED_FAMILIES
    }
    leads_data = load_leads()
    aggregator_companies: set[str] = set()
    all_live_keys: set[str] = set()
    all_live_lead_ids: set[str] = set()
    polled_companies: set[str] = set()
    partial_board_companies: set[str] = set()
    company_job_counts: dict[str, int] = {}

    pollable = []
    fam_due: dict[str, list[dict[str, Any]]] = {f: [] for f in THROTTLED_FAMILIES}
    for endpoint in endpoints:
        if unpark_transient(endpoint):
            log(
                f"unparked {endpoint.get('company', '')} [{endpoint.get('ats', '')}]: "
                "earlier failures were not HTTP 404/410"
            )
        if not endpoint_is_pollable(endpoint) or not endpoint_selected(
            endpoint, args.company
        ):
            continue
        due, skip_reason = endpoint_due(endpoint, run_at_dt)
        if not due:
            if skip_reason == "cooldown":
                skipped_cooldown += 1
            elif skip_reason == "needs_review":
                skipped_needs_review += 1
            continue
        family = endpoint_family(endpoint)
        if family is not None:
            if not tenant_due(endpoint, state, run_at_dt):
                skipped_min_interval += 1
                continue
            fam_due[family].append(endpoint)
            continue
        pollable.append(endpoint)

    # Per-family politeness: cooldown after a breaker trip, then a per-run
    # tenant budget rotated least-recently-polled first. Skipped tenants are
    # never polled, so they are never failed, expired, or marked removed.
    for family, info in THROTTLED_FAMILIES.items():
        due_list = fam_due[family]
        st = fam_stats[family]
        cooldown_until = family_cooldown_until(state, run_at_dt, family)
        if cooldown_until is not None:
            st["breaker"] = "active"
            st["until"] = cooldown_until.isoformat(timespec="seconds")
            st["skipped_cooldown"] = len(due_list)
            if due_list:
                log(
                    f"WARNING: {info['label']} global cooldown active until "
                    f"{st['until']}; skipping {len(due_list)} due tenant(s)"
                )
            continue
        chosen, over_budget = select_tenant_budget(
            due_list, state, tenants_per_run(family, config), family
        )
        st["skipped_budget"] = len(over_budget)
        if over_budget:
            log(
                f"{info['prefix']}_budget: polling {len(chosen)} of {len(due_list)} "
                f"due {info['label']} tenant(s); {len(over_budget)} skipped "
                f"({info['prefix']}_budget)"
            )
        pollable.extend(chosen)
    if args.limit is not None:
        pollable = pollable[: args.limit]

    # A store that cannot open is reported as an error and the run continues on JSON state.
    try:
        store = open_store()
    except Exception as exc:
        store = None
        store_errors += 1
        log(f"ERROR store unavailable, postings not recorded this run: {exc!r}")

    attempts: dict[str, list[bool]] = {}
    for endpoint in pollable:
        company = str(endpoint.get("company", ""))
        ats_name = str(endpoint.get("ats", ""))
        family = endpoint_family(endpoint)
        if family is not None and fam_stats[family]["breaker"] == "tripped":
            fam_stats[family]["skipped_breaker"] += 1
            continue
        try:
            jobs = fetch_jobs(endpoint, timeout=args.timeout)
            update_endpoint_success(endpoint, jobs, run_at)
            attempts.setdefault(ats_name, []).append(False)
        except AtsFetchError as exc:
            update_endpoint_failure(endpoint, exc, run_at)
            attempts.setdefault(ats_name, []).append(is_network_failure(exc))
            errors += 1
            log(f"ERROR {company}: {exc}")
            if family is not None:
                st = fam_stats[family]
                label = THROTTLED_FAMILIES[family]["label"]
                st["polled"] += 1
                if is_bot_signal(exc):
                    tripped_until = run_at_dt + timedelta(
                        hours=WORKDAY_GLOBAL_COOLDOWN_HOURS
                    )
                    st["breaker"] = "tripped"
                    st["until"] = tripped_until.isoformat(timespec="seconds")
                    state[THROTTLED_FAMILIES[family]["cooldown_key"]] = st["until"]
                    log(
                        f"WARNING: {label} breaker tripped by {company} ({exc}); "
                        f"stopping all remaining {label} tenants, cooldown until "
                        f"{st['until']}"
                    )
            continue

        if family is not None:
            fam_stats[family]["polled"] += 1
            state[THROTTLED_FAMILIES[family]["polls_key"]][
                tenant_key(endpoint, family)
            ] = run_at

        checked += 1
        fetched_jobs += len(jobs)
        # Partial-board sources (e.g. TalentBrew) only return a keyword-scoped
        # recent slice, never the full company board. They must NOT take part
        # in board-absence expiry/removal, which assumes a complete snapshot.
        # Such leads age out via the 21-day stale rule instead.
        partial_board = bool(endpoint.get("partial_board"))
        if partial_board:
            partial_board_companies.add(company)
        else:
            polled_companies.add(company)
        company_job_counts[company] = company_job_counts.get(company, 0) + len(jobs)
        endpoint_is_aggregator = is_aggregator_endpoint(endpoint)
        if endpoint_is_aggregator:
            aggregator_companies.add(company)
        current_keys: set[str] = set()
        for job in jobs:
            if not job.id:
                continue
            if endpoint_is_aggregator:
                setattr(job, "source", company)
            key = job_key(job)
            current_keys.add(key)
            all_live_keys.add(key)
            lead_id = f"{job.ats}:{job.company}:{job.id}"
            all_live_lead_ids.add(lead_id)
            result = classify_job(job, config)
            is_new = key not in state["jobs"]
            if result.status == "SKIP":
                mark_filtered(leads_data, lead_id, run_at, "; ".join(result.reasons))
            elif result.status in {"MATCH", "REVIEW"}:
                score = score_job(
                    job,
                    filter_matched_group=result.matched_group,
                    filter_matched_keyword=result.matched_keyword,
                )
                refresh_lead(leads_data, job, score, result.status, run_at)
                # Tier is a ranking signal, not a filter: eligible tier-0 jobs
                # become low-priority leads. Only eligibility FILTER is dropped.
                if (
                    (is_new or bootstrap)
                    and lead_id not in leads_data.get("leads", {})
                    and score.eligibility_decision != "FILTER"
                ):
                    add_lead(leads_data, job, score, result.status, run_at)
            if is_new and not bootstrap:
                new_jobs += 1
            state["jobs"][key] = state_record(
                job,
                run_at,
                result.status,
                first_seen=state["jobs"].get(key, {}).get("first_seen"),
            )
        if partial_board:
            pass  # keyword-scoped slice; absence does not imply removal
        elif endpoint_is_aggregator:
            removed_jobs += mark_removed_by_key_set(
                state, str(endpoint.get("ats", "")).lower(), current_keys, run_at
            )
        else:
            removed_jobs += mark_removed_for_company(
                state, company, current_keys, run_at
            )
        if store is not None:
            try:
                seen_at = datetime.fromisoformat(run_at)
                store_jobs = [j for j in jobs if j.id]
                # Aggregators mix employers, so closing is by ATS key set, not by company.
                result = store.sync_source(
                    company, ats_name, store_jobs, seen_at,
                    partial_board=partial_board or endpoint_is_aggregator,
                )
                stored_inserted += result.inserted
                stored_closed += result.closed
                if endpoint_is_aggregator and not partial_board:
                    stored_closed += store.close_missing_by_ats(
                        ats_name, current_keys, seen_at
                    )
            except Exception as exc:
                store_errors += 1
                log(f"ERROR store sync failed for {company}: {exc!r}")
        if args.delay_seconds:
            time.sleep(args.delay_seconds)

    if store is not None:
        try:
            store.close()
        except Exception as exc:
            store_errors += 1
            log(f"ERROR store close failed: {exc!r}")

    # Lead lifecycle: rescore (freshness decays), expire, age out, archive.
    scores_updated = update_scores(leads_data)
    leads_expired = mark_expired(
        leads_data,
        all_live_keys,
        polled_companies,
        run_at,
        aggregator_companies=aggregator_companies,
    )
    leads_stale = mark_stale(leads_data, run_at)
    leads_pruned = prune_old_leads(leads_data)
    stats = compute_stats(leads_data)
    save_leads(leads_data)

    # Posting presence: for full-board sources, count consecutive absences so a
    # closed posting is recognised after repeated polls rather than one blip.
    presence_report: dict[str, Any] = {"skipped": True, "reason": "bootstrap"}
    if not bootstrap:
        try:
            from posting_presence import update_presence

            presence_report = update_presence(
                leads_data.get("leads", {}),
                all_live_lead_ids,
                polled_companies,
                run_at,
                partial_board_companies=partial_board_companies,
            )
        except Exception as exc:
            log(f"WARNING: posting presence tracking failed: {exc}")
            presence_report = {"error": str(exc)}

    # Source coverage health: alert on consecutive zero results or a large drop
    # from the trailing median, which usually means a broken adapter.
    source_health_alerts: list[dict[str, str]] = []
    if not bootstrap and company_job_counts:
        try:
            from source_health import update_and_check

            source_health_alerts = update_and_check(company_job_counts, run_at)
            if source_health_alerts:
                log(f"source health: {len(source_health_alerts)} alert(s) fired")
        except Exception as exc:
            log(f"WARNING: source health tracking failed: {exc}")

    try:
        fresh_result = write_fresh_leads(leads_data)
        log(
            "fresh leads queue: "
            f"{fresh_result['markdown_path']} "
            f"fresh={fresh_result['fresh_count']} "
            f"unknown_age={fresh_result['needs_timestamp_review_count']}"
        )
    except Exception as exc:
        log(f"WARNING: failed to write fresh leads: {exc}")

    stuck_endpoints = compute_stuck_endpoints(endpoints, run_at_dt)
    family_warnings = family_failure_warnings(attempts)
    for warning in family_warnings:
        log(f"WARNING: {warning['message']}")
    if stuck_endpoints:
        log(format_stuck_line(stuck_endpoints))
    if not bootstrap:
        alert_stuck_endpoints(stuck_endpoints, family_warnings, state, run_at_dt)

    state["updated_at"] = run_at
    atomic_json(STATE_PATH, state)
    atomic_json(ENDPOINTS_PATH, endpoints)

    run_summary = {
        "run_at": run_at,
        "checked": checked,
        "fetched_jobs": fetched_jobs,
        "new_jobs": new_jobs,
        "removed_jobs": removed_jobs,
        "errors": errors,
        "store_errors": store_errors,
        "stored_inserted": stored_inserted,
        "stored_closed": stored_closed,
        "skipped_cooldown": skipped_cooldown,
        "skipped_needs_review": skipped_needs_review,
        "skipped_min_interval": skipped_min_interval,
        **{
            key: value
            for fam, info in THROTTLED_FAMILIES.items()
            for key, value in {
                f"{info['prefix']}_polled": fam_stats[fam]["polled"],
                f"{info['prefix']}_skipped_budget": fam_stats[fam]["skipped_budget"],
                f"{info['prefix']}_skipped_cooldown": fam_stats[fam]["skipped_cooldown"],
                f"{info['prefix']}_skipped_breaker": fam_stats[fam]["skipped_breaker"],
                f"{info['prefix']}_breaker": {
                    "state": fam_stats[fam]["breaker"],
                    "until": fam_stats[fam]["until"],
                },
            }.items()
        },
        "leads_scored": scores_updated,
        "leads_expired": leads_expired,
        "leads_stale": leads_stale,
        "leads_pruned": leads_pruned,
        "stats": stats,
        "posting_presence": presence_report,
        "source_health_alerts": source_health_alerts,
        "stuck_endpoints": stuck_endpoints,
        "family_failure_warnings": family_warnings,
    }
    atomic_json(LAST_RUN_PATH, run_summary)

    log(
        "run complete: "
        f"checked={checked} fetched_jobs={fetched_jobs} new_jobs={new_jobs} "
        f"removed={removed_jobs} errors={errors} store_errors={store_errors} "
        f"stored_inserted={stored_inserted} stored_closed={stored_closed} "
        f"skipped_cooldown={skipped_cooldown} skipped_needs_review={skipped_needs_review} "
        f"skipped_min_interval={skipped_min_interval} "
        + " ".join(
            f"{info['prefix']}_polled={fam_stats[fam]['polled']} "
            f"{info['prefix']}_skipped_budget={fam_stats[fam]['skipped_budget']} "
            f"{info['prefix']}_breaker={fam_stats[fam]['breaker']}"
            for fam, info in THROTTLED_FAMILIES.items()
        )
        + " "
        f"leads_scored={scores_updated} leads_expired={leads_expired} "
        f"leads_stale={leads_stale} leads_pruned={leads_pruned} stats={stats}"
    )
    if bootstrap:
        log(f"Bootstrap complete: {len(state['jobs'])} jobs baselined.")
    return 0


def cmd_show_leads(sort_by_fit: bool = False) -> int:
    leads_data = load_leads()
    stats = compute_stats(leads_data)
    active = [
        (lid, ld)
        for lid, ld in leads_data.get("leads", {}).items()
        if ld.get("lead_status") == "new" and ld.get("priority_tier", 0) > 0
    ]
    key = "fit_score" if sort_by_fit else "lead_quality"
    active.sort(key=lambda x: -x[1].get(key, 0))
    if not active:
        print("No active leads.")
    else:
        print(f"{'Score':>6}  {'Fit':>4}  {'x':>4}  {'Tier':>4}  {'Company':<25}  {'Title':<40}")
        print("-" * 95)
        for _lid, ld in active[:50]:
            print(
                f"{ld.get('lead_quality', 0):>6.1f}  {ld.get('fit_score', 0):>4}  "
                f"{ld.get('freshness_multiplier', 1.0):>4.1f}  T{ld.get('priority_tier', 0):>3}  "
                f"{ld.get('company', '')[:25]:<25}  {ld.get('title', '')[:40]:<40}"
            )
    print()
    for k, v in stats.items():
        print(f"  {k}: {v}")
    return 0


def cmd_leads_stats() -> int:
    for k, v in compute_stats(load_leads()).items():
        print(f"{k}: {v}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Poll ATS APIs for matching job postings and maintain the lead registry."
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Populate state without counting postings as new.",
    )
    parser.add_argument(
        "--refresh-endpoints",
        action="store_true",
        help="Run endpoint discovery before polling.",
    )
    parser.add_argument(
        "--timeout", type=int, default=20, help="HTTP timeout per endpoint."
    )
    parser.add_argument(
        "--delay-seconds", type=float, default=1.0, help="Delay between poll requests."
    )
    parser.add_argument(
        "--discovery-delay-seconds",
        type=float,
        default=0.2,
        help="Delay between discovery requests.",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Limit endpoint count for quick audits."
    )
    parser.add_argument(
        "--company",
        action="append",
        default=[],
        help="Only poll companies containing this text.",
    )
    parser.add_argument(
        "--show-leads", action="store_true", help="Show active leads summary and exit."
    )
    parser.add_argument(
        "--sort-fit",
        action="store_true",
        help="Sort --show-leads by fit score instead of lead quality.",
    )
    parser.add_argument(
        "--leads-stats", action="store_true", help="Show lead counts by status and exit."
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if args.show_leads:
        return cmd_show_leads(sort_by_fit=args.sort_fit)
    if args.leads_stats:
        return cmd_leads_stats()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
