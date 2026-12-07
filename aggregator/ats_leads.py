"""Persistent lead registry and lifecycle.

runtime/poller_leads.json is the living list of every lead the poller has
surfaced, with scores and a lifecycle status:

    new -> expired   (posting left the board)
    new -> stale     (posted more than STALE_AGE_DAYS ago)
    new -> filtered  (title filter or eligibility FILTER)
    new -> skipped   (dropped manually)

Updated on every poller run. Nothing is deleted until an expired or skipped
lead is older than ARCHIVE_AGE_DAYS, when it moves to leads_archive.json.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from atomic_io import atomic_write_json
from ats_scoring import (
    LeadScore,
    compute_freshness,
    compute_lead_quality,
    has_degree_gate,
    load_profile,
    priority_tier,
    score_source_confidence,
)
from eligibility import classify_eligibility

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
LEADS_PATH = RUNTIME_DIR / "poller_leads.json"
ARCHIVE_PATH = RUNTIME_DIR / "leads_archive.json"
ARCHIVE_AGE_DAYS = 90
# Absolute max age: a posting older than this is never surfaced as a fresh lead,
# whatever its score. Old postings are mostly filled or stale reposts.
STALE_AGE_DAYS = 21


def configure_paths(runtime_dir: Path | None = None) -> None:
    """Point the registry at another runtime directory (tests, alternate profiles)."""
    global RUNTIME_DIR, LEADS_PATH, ARCHIVE_PATH
    if runtime_dir is not None:
        RUNTIME_DIR = runtime_dir
        LEADS_PATH = RUNTIME_DIR / "poller_leads.json"
        ARCHIVE_PATH = RUNTIME_DIR / "leads_archive.json"


@dataclass
class Lead:
    id: str
    company: str
    title: str
    location: str
    url: str
    ats: str
    published_at: str
    first_seen: str
    last_seen: str
    description: str = ""
    fit_score: int = 0
    freshness_multiplier: float = 1.0
    lead_quality: float = 0.0
    priority_tier: int = 0
    match_reasons: list[str] = field(default_factory=list)
    eligibility_decision: str = "ALLOW"
    eligibility_flags: list[str] = field(default_factory=list)
    eligibility_reasons: list[str] = field(default_factory=list)
    source: str = ""
    job_type: str = ""
    source_confidence_multiplier: float = 1.0
    source_confidence_reasons: list[str] = field(default_factory=list)
    filter_status: str = "MATCH"
    lead_status: str = "new"
    notes: str = ""
    board_slug: str = ""
    canonical_apply_url: str = ""


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_leads() -> dict[str, Any]:
    data = _load_json(LEADS_PATH, None)
    if data is None:
        return {"version": 1, "leads": {}, "stats": {}}
    return data


def save_leads(data: dict[str, Any]) -> None:
    atomic_write_json(LEADS_PATH, data)


def parse_iso_datetime(value: str) -> datetime | None:
    """Parse an ISO timestamp to aware UTC. Naive values are read as UTC."""
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def published_age_seconds(lead_dict: dict[str, Any], now: datetime | None = None) -> int | None:
    published = parse_iso_datetime(str(lead_dict.get("published_at") or ""))
    if published is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, int((now.astimezone(timezone.utc) - published).total_seconds()))


def lead_id_for(job: Any) -> str:
    return f"{job.ats}:{job.company}:{job.id}"


def _score_fields(score: LeadScore) -> dict[str, Any]:
    return {
        "fit_score": score.fit_score,
        "freshness_multiplier": score.freshness_multiplier,
        "lead_quality": score.lead_quality,
        "priority_tier": score.priority_tier,
        "match_reasons": score.match_reasons,
        "eligibility_decision": score.eligibility_decision,
        "eligibility_flags": score.eligibility_flags,
        "eligibility_reasons": score.eligibility_reasons,
        "source_confidence_multiplier": score.source_confidence_multiplier,
        "source_confidence_reasons": list(score.source_confidence_reasons),
    }


def _job_fields(job: Any) -> dict[str, Any]:
    return {
        "company": job.company,
        "title": job.title,
        "location": job.location,
        "url": job.url,
        "ats": job.ats,
        "published_at": job.published_at,
        "description": getattr(job, "description", "") or "",
        "source": getattr(job, "source", job.ats),
        "job_type": getattr(job, "job_type", ""),
        "board_slug": getattr(job, "board_slug", "") or "",
        "canonical_apply_url": getattr(job, "canonical_apply_url", "") or "",
    }


def add_lead(
    leads_data: dict[str, Any], job: Any, score: LeadScore, filter_status: str, run_at: str
) -> Lead:
    lead = Lead(
        id=lead_id_for(job),
        first_seen=run_at,
        last_seen=run_at,
        filter_status=filter_status,
        lead_status="new",
        **_job_fields(job),
        **_score_fields(score),
    )
    leads_data["leads"][lead.id] = asdict(lead)
    return lead


def refresh_lead(
    leads_data: dict[str, Any], job: Any, score: LeadScore, filter_status: str, run_at: str
) -> bool:
    """Refresh an active lead from the latest ATS payload and scorer output."""
    lead = leads_data.get("leads", {}).get(lead_id_for(job))
    if not lead or lead.get("lead_status") != "new":
        return False
    fields = _job_fields(job)
    # Keep a previously captured link when the latest payload no longer has one.
    for key in ("board_slug", "canonical_apply_url"):
        if not fields[key]:
            fields[key] = lead.get(key, "")
    lead.update({**fields, **_score_fields(score), "last_seen": run_at, "filter_status": filter_status})
    # Tier 0 is the lowest priority, not a filter. Only an eligibility FILTER
    # retires a lead that already passed the title gate.
    if score.eligibility_decision == "FILTER":
        lead["lead_status"] = "filtered"
        lead["filtered_at"] = run_at
        reasons = score.eligibility_reasons or score.match_reasons
        if reasons:
            lead["notes"] = "; ".join(str(reason) for reason in reasons)
    return True


def restore_eligibility_filtered(leads_data: dict[str, Any]) -> list[str]:
    """Return eligibility-filtered leads to "new" when current rules no longer
    filter them. Without this, a lead filtered by a since-fixed rule bug stays
    filtered forever."""
    restored: list[str] = []
    for lead_id, lead in leads_data.get("leads", {}).items():
        if lead.get("lead_status") != "filtered":
            continue
        if lead.get("eligibility_decision") != "FILTER" or lead.get("filter_status") != "MATCH":
            continue
        eligibility = classify_eligibility(
            str(lead.get("title", "")), str(lead.get("description", "")), str(lead.get("location", ""))
        )
        if eligibility.decision == "FILTER":
            continue
        lead["lead_status"] = "new"
        lead.pop("filtered_at", None)
        lead["eligibility_decision"] = eligibility.decision
        lead["eligibility_flags"] = eligibility.flags
        lead["eligibility_reasons"] = eligibility.reasons
        restored.append(lead_id)
    return restored


def update_scores(leads_data: dict[str, Any], now: datetime | None = None) -> int:
    """Recompute eligibility, freshness, quality and tier for active leads.

    Freshness decays with age, so tiers must be re-derived every run even when
    the posting itself did not change. Returns the count updated."""
    now = now or datetime.now(timezone.utc)
    profile = load_profile()
    updated = len(restore_eligibility_filtered(leads_data))
    for lead in leads_data.get("leads", {}).values():
        if lead.get("lead_status") != "new":
            continue
        eligibility = classify_eligibility(
            str(lead.get("title", "")), str(lead.get("description", "")), str(lead.get("location", ""))
        )
        lead["eligibility_decision"] = eligibility.decision
        lead["eligibility_flags"] = eligibility.flags
        lead["eligibility_reasons"] = eligibility.reasons
        fit = int(lead.get("fit_score", 0) or 0)
        freshness = compute_freshness(lead.get("published_at", ""), now, profile)
        confidence, confidence_reasons = score_source_confidence(
            lead.get("company", ""), lead.get("source") or "", lead.get("ats") or "", profile
        )
        quality = compute_lead_quality(fit, freshness, confidence)
        tier, cap_reason = priority_tier(
            fit, quality, eligibility.decision, eligibility.flags,
            has_degree_gate(eligibility.flags, profile), profile,
        )
        lead.update(
            freshness_multiplier=freshness,
            source_confidence_multiplier=confidence,
            source_confidence_reasons=confidence_reasons,
            lead_quality=quality,
            priority_tier=tier,
        )
        if cap_reason and cap_reason not in lead.get("match_reasons", []):
            lead.setdefault("match_reasons", []).append(cap_reason)
        if eligibility.decision == "FILTER":
            lead["lead_status"] = "filtered"
            lead["filtered_at"] = now.astimezone(timezone.utc).isoformat(timespec="seconds")
            if eligibility.reasons:
                lead["notes"] = "; ".join(str(reason) for reason in eligibility.reasons)
        updated += 1
    return updated


def mark_expired(
    leads_data: dict[str, Any],
    live_job_keys: set[str],
    polled_companies: set[str],
    run_at: str,
    *,
    aggregator_companies: set[str] | None = None,
) -> int:
    """Expire leads whose jobs are no longer on the ATS board.

    Only leads from companies actually polled this run are considered, so a
    --limit or --company run cannot expire everything it skipped. Aggregator
    endpoints carry an endpoint-level name that differs from each job's
    employer, so aggregator_companies lets their leads be checked too.
    Returns the count expired.
    """
    expired = 0
    polled = {company.lower() for company in polled_companies}
    aggregators = {c.lower() for c in (aggregator_companies or set())}
    for lead_id, lead in leads_data.get("leads", {}).items():
        if lead.get("lead_status") != "new":
            continue
        company = str(lead.get("company", ""))
        source = str(lead.get("source", "") or lead.get("ats", "")).lower()
        id_prefix = lead_id.split(":")[0].lower() if ":" in lead_id else ""
        is_aggregator_lead = (
            source == "remotive"
            or source in aggregators
            or company.lower() in aggregators
            or id_prefix in aggregators
        )
        if not is_aggregator_lead and company.lower() not in polled:
            continue
        job_id = str(lead.get("id") or lead_id).rsplit(":", 1)[-1]
        if f"{company}:{job_id}" not in live_job_keys and lead_id not in live_job_keys:
            lead["lead_status"] = "expired"
            lead["expired_at"] = run_at
            expired += 1
    return expired


def mark_skipped(leads_data: dict[str, Any], lead_id: str, reason: str = "") -> bool:
    lead = leads_data.get("leads", {}).get(lead_id)
    if not lead:
        return False
    lead["lead_status"] = "skipped"
    if reason:
        lead["notes"] = reason
    return True


def mark_filtered(leads_data: dict[str, Any], lead_id: str, run_at: str, reason: str = "") -> bool:
    lead = leads_data.get("leads", {}).get(lead_id)
    if not lead or lead.get("lead_status") != "new":
        return False
    lead["lead_status"] = "filtered"
    lead["filtered_at"] = run_at
    if reason:
        lead["notes"] = reason
    return True


def mark_stale(
    leads_data: dict[str, Any],
    run_at: str,
    *,
    max_age_days: int = STALE_AGE_DAYS,
    now: datetime | None = None,
) -> int:
    """Move active leads older than max_age_days to stale without deleting history.
    Leads with no parseable timestamp stay active but are flagged timestamp_unknown."""
    now = now or datetime.now(timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=max_age_days)
    stale = 0
    for lead in leads_data.get("leads", {}).values():
        if lead.get("lead_status") != "new":
            continue
        published = parse_iso_datetime(str(lead.get("published_at") or ""))
        if published is None:
            lead["timestamp_unknown"] = True
            continue
        lead.pop("timestamp_unknown", None)
        if published < cutoff:
            lead["lead_status"] = "stale"
            lead["stale_at"] = run_at
            lead["stale_cutoff_days"] = max_age_days
            lead["stale_reason"] = f"posted more than {max_age_days} days ago"
            stale += 1
    return stale


def compute_stats(leads_data: dict[str, Any]) -> dict[str, Any]:
    leads = leads_data.get("leads", {})

    def count(status: str) -> int:
        return sum(1 for lead in leads.values() if lead.get("lead_status") == status)

    stats = {
        "total_surfaced": len(leads),
        "currently_active": count("new"),
        "expired": count("expired"),
        "skipped": count("skipped"),
        "filtered": count("filtered"),
        "stale": count("stale"),
        "timestamp_unknown": sum(
            1
            for lead in leads.values()
            if lead.get("lead_status") == "new"
            and parse_iso_datetime(str(lead.get("published_at") or "")) is None
        ),
    }
    leads_data["stats"] = stats
    return stats


def prune_old_leads(leads_data: dict[str, Any], now: datetime | None = None) -> int:
    """Archive expired or skipped leads first seen at least ARCHIVE_AGE_DAYS ago."""
    now = now or datetime.now(timezone.utc)
    archive = _load_json(ARCHIVE_PATH, {"archived_leads": []})
    to_remove = []
    for lead_id, lead in leads_data.get("leads", {}).items():
        if lead.get("lead_status") not in ("expired", "skipped"):
            continue
        first_seen = parse_iso_datetime(str(lead.get("first_seen") or ""))
        if first_seen is None:
            continue
        if (now - first_seen).days >= ARCHIVE_AGE_DAYS:
            to_remove.append(lead_id)
            archive["archived_leads"].append(lead)
    for lead_id in to_remove:
        del leads_data["leads"][lead_id]
    if to_remove:
        atomic_write_json(ARCHIVE_PATH, archive)
    return len(to_remove)
