"""Generic lead scorer.

Scores a job posting against a candidate profile (config/profile.yaml if
present, otherwise config/profile.example.yaml):

    fit_score    = title match + skills overlap + experience-years fit (0-100)
    lead_quality = fit_score x freshness x source confidence
    priority_tier = 1..3 from lead_quality floors, 0 when the lead should rank last

The tier is a ranking signal. Only an eligibility FILTER decision or a degree
requirement the candidate cannot meet forces tier 0.
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from eligibility import classify_eligibility, required_experience_years

ROOT = Path(__file__).resolve().parents[1]
PROFILE_PATH = ROOT / "config" / "profile.yaml"
EXAMPLE_PROFILE_PATH = ROOT / "config" / "profile.example.yaml"

DEFAULT_SCORING: dict[str, Any] = {
    "title_match_points": 30,
    "title_group_weights": {},
    "skills_max_points": 40,
    "skills_target_matches": 5,
    "skills_no_description_points": 15,
    "experience_max_points": 30,
    "experience_unknown_points": 20,
    "experience_slack_years": 1,
    "experience_penalty_per_year": 10,
    "aggregator_sources": ["remotive", "jobgether"],
    "aggregator_multiplier": 0.8,
    "freshness_buckets": [
        {"max_age_hours": 4, "multiplier": 1.5},
        {"max_age_hours": 12, "multiplier": 1.3},
        {"max_age_hours": 24, "multiplier": 1.15},
        {"max_age_hours": 72, "multiplier": 1.0},
        {"max_age_hours": 168, "multiplier": 0.85},
        {"max_age_hours": None, "multiplier": 0.7},
    ],
    "freshness_unknown_multiplier": 0.85,
    "tier_floors": {1: 80, 2: 50, 3: 30},
    "min_fit_for_tier": 20,
}


@lru_cache(maxsize=4)
def _load_profile_file(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def load_profile(path: Path | None = None) -> dict[str, Any]:
    """Return the profile with scoring defaults filled in."""
    chosen = path or (PROFILE_PATH if PROFILE_PATH.exists() else EXAMPLE_PROFILE_PATH)
    raw = _load_profile_file(str(chosen))
    profile = deepcopy(raw)
    profile["scoring"] = {**deepcopy(DEFAULT_SCORING), **(raw.get("scoring") or {})}
    profile.setdefault("candidate", {})
    profile.setdefault("skills", [])
    return profile


@dataclass
class LeadScore:
    title: str = ""
    description: str = ""
    location: str = ""
    title_match: int = 0
    skills_overlap: int = 0
    experience_fit: int = 0
    degree_gate: bool = False
    eligibility_decision: str = "ALLOW"
    eligibility_flags: list[str] = field(default_factory=list)
    eligibility_reasons: list[str] = field(default_factory=list)
    fit_score: int = 0
    freshness_multiplier: float = 1.0
    source_confidence_multiplier: float = 1.0
    source_confidence_reasons: list[str] = field(default_factory=list)
    lead_quality: float = 0.0
    priority_tier: int = 0
    match_reasons: list[str] = field(default_factory=list)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _term_in_text(text_n: str, term: str) -> bool:
    term_n = _normalize(term)
    if not text_n or not term_n:
        return False
    return re.search(rf"(?<![a-z0-9+#]){re.escape(term_n)}(?![a-z0-9+#])", text_n) is not None


def score_title_match(group: str, keyword: str, profile: dict[str, Any]) -> tuple[int, str]:
    if not keyword:
        return 0, ""
    cfg = profile["scoring"]
    weight = float(cfg["title_group_weights"].get(group, 1.0))
    return round(cfg["title_match_points"] * weight), f'title: "{keyword}" ({group})'


def score_skills_overlap(description: str, profile: dict[str, Any]) -> tuple[int, str]:
    cfg = profile["scoring"]
    if not description:
        return int(cfg["skills_no_description_points"]), "no description, neutral skills score"
    text_n = _normalize(description)
    matched = [s for s in profile["skills"] if _term_in_text(text_n, s)]
    if not matched:
        return 0, "no profile skills found in description"
    target = max(1, int(cfg["skills_target_matches"]))
    points = round(cfg["skills_max_points"] * min(1.0, len(matched) / target))
    return points, f"skills ({len(matched)} matched): {', '.join(matched[:7])}"


def score_experience(description: str, profile: dict[str, Any]) -> tuple[int, str]:
    cfg = profile["scoring"]
    required = required_experience_years(description)
    if required is None:
        return int(cfg["experience_unknown_points"]), "no years requirement found"
    have = float(profile["candidate"].get("years_experience", 0) or 0)
    gap = required - have - float(cfg["experience_slack_years"])
    points = max(0, int(cfg["experience_max_points"] - max(0.0, gap) * cfg["experience_penalty_per_year"]))
    return points, f"experience: asks {required}+ years, profile has {have:g}"


def compute_freshness(
    published_at: str, now: datetime | None = None, profile: dict[str, Any] | None = None
) -> float:
    """Multiplier from posting age: newer postings rank higher."""
    cfg = (profile or load_profile())["scoring"]
    unknown = float(cfg["freshness_unknown_multiplier"])
    if not published_at:
        return unknown
    now = now or datetime.now(timezone.utc)
    try:
        text = published_at[:-1] + "+00:00" if published_at.endswith("Z") else published_at
        published = datetime.fromisoformat(text)
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
    except ValueError:
        return unknown
    hours = max(0.0, (now - published).total_seconds() / 3600)
    for bucket in cfg["freshness_buckets"]:
        limit = bucket["max_age_hours"]
        if limit is None or hours <= limit:
            return float(bucket["multiplier"])
    return unknown


def score_source_confidence(
    company: str, source: str = "", ats: str = "", profile: dict[str, Any] | None = None
) -> tuple[float, list[str]]:
    """Aggregator feeds repost other employers' roles, so they rank slightly lower."""
    cfg = (profile or load_profile())["scoring"]
    combined = _normalize(f"{company} {source} {ats}")
    for name in cfg["aggregator_sources"]:
        if name in combined:
            return float(cfg["aggregator_multiplier"]), [f"aggregator source ({name})"]
    return 1.0, []


def compute_lead_quality(fit_score: float, freshness: float, source_confidence: float = 1.0) -> float:
    return round(float(fit_score) * freshness * source_confidence, 1)


def priority_tier(
    fit_score: float,
    lead_quality: float,
    eligibility_decision: str,
    flags: list[str] | None,
    degree_gate: bool,
    profile: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """Return (tier, cap_reason). Review flags cap the tier at 2: a flagged lead
    still surfaces but never outranks a clean one."""
    cfg = (profile or load_profile())["scoring"]
    if (
        str(eligibility_decision).upper() == "FILTER"
        or degree_gate
        or float(fit_score) < float(cfg["min_fit_for_tier"])
    ):
        return 0, ""
    tier = 0
    for candidate in sorted(cfg["tier_floors"], key=int):
        if float(lead_quality) >= float(cfg["tier_floors"][candidate]):
            tier = int(candidate)
            break
    if flags and tier == 1:
        return 2, f"priority capped at P2: review flags ({', '.join(flags[:3])})"
    return tier, ""


def has_degree_gate(flags: list[str] | None, profile: dict[str, Any]) -> bool:
    return "degree_required" in set(flags or []) and not profile["candidate"].get("has_degree", False)


def score_job(
    job: Any,
    filter_matched_group: str = "",
    filter_matched_keyword: str = "",
    now: datetime | None = None,
    profile: dict[str, Any] | None = None,
    source: str = "",
    eligibility_override: Any | None = None,
) -> LeadScore:
    profile = profile or load_profile()
    title = getattr(job, "title", "") or ""
    description = getattr(job, "description", "") or ""
    location = getattr(job, "location", "") or ""
    result = LeadScore(title=title, description=description, location=location)
    reasons: list[str] = []

    result.title_match, reason = score_title_match(filter_matched_group, filter_matched_keyword, profile)
    reasons += [reason] if reason else []
    result.skills_overlap, reason = score_skills_overlap(description, profile)
    reasons.append(reason)
    result.experience_fit, reason = score_experience(description, profile)
    reasons.append(reason)

    eligibility = eligibility_override or classify_eligibility(title, description, location)
    result.eligibility_decision = eligibility.decision
    result.eligibility_flags = list(eligibility.flags)
    result.eligibility_reasons = list(eligibility.reasons)
    result.degree_gate = has_degree_gate(eligibility.flags, profile)
    reasons += [f"eligibility {eligibility.decision}: {r}" for r in eligibility.reasons]

    result.fit_score = max(0, min(100, result.title_match + result.skills_overlap + result.experience_fit))
    result.freshness_multiplier = compute_freshness(getattr(job, "published_at", ""), now, profile)
    reasons.append(f"freshness: x{result.freshness_multiplier}")
    job_source = source or getattr(job, "source", "") or ""
    result.source_confidence_multiplier, result.source_confidence_reasons = score_source_confidence(
        getattr(job, "company", "") or "", job_source, getattr(job, "ats", "") or "", profile
    )
    if result.source_confidence_multiplier != 1.0:
        reasons.append(f"source confidence: x{result.source_confidence_multiplier}")

    result.lead_quality = compute_lead_quality(
        result.fit_score, result.freshness_multiplier, result.source_confidence_multiplier
    )
    result.priority_tier, cap_reason = priority_tier(
        result.fit_score, result.lead_quality, result.eligibility_decision,
        result.eligibility_flags, result.degree_gate, profile,
    )
    reasons += [cap_reason] if cap_reason else []
    result.match_reasons = reasons
    return result
