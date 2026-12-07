from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import ats_scoring as s
from eligibility import EligibilityResult

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
ALLOW = EligibilityResult()


@pytest.fixture
def profile():
    return s.load_profile(s.EXAMPLE_PROFILE_PATH)


def job(**kw):
    base = dict(
        title="Backend Engineer", description="", location="Remote, US", company="Acme",
        ats="greenhouse", published_at=NOW.isoformat(), source="",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_title_group_weight_scales_points(profile):
    full, reason = s.score_title_match("data_engineering", "data engineer", profile)
    half, _ = s.score_title_match("support", "technical support", profile)
    assert full == profile["scoring"]["title_match_points"]
    assert half == round(full * 0.5)
    assert 'title: "data engineer"' in reason
    assert s.score_title_match("", "", profile) == (0, "")


def test_skills_overlap_counts_distinct_matches_with_word_boundaries(profile):
    none, _ = s.score_skills_overlap("We value good communication and teamwork.", profile)
    assert none == 0  # "go" style substrings must not match inside "good"
    some, reason = s.score_skills_overlap("Python and Docker on Linux.", profile)
    assert 0 < some < profile["scoring"]["skills_max_points"]
    assert "python" in reason
    full, _ = s.score_skills_overlap(
        "python postgresql linux git docker experience required", profile
    )
    assert full == profile["scoring"]["skills_max_points"]
    neutral, _ = s.score_skills_overlap("", profile)
    assert neutral == profile["scoring"]["skills_no_description_points"]


def test_experience_fit_penalises_gap_over_profile_years(profile):
    cfg = profile["scoring"]
    unknown, _ = s.score_experience("Build services.", profile)
    assert unknown == cfg["experience_unknown_points"]
    ok, _ = s.score_experience("Requires 2+ years of experience with Python.", profile)
    assert ok == cfg["experience_max_points"]
    stretch, _ = s.score_experience("Requires 5+ years of experience with Python.", profile)
    assert stretch < ok


def test_freshness_decays_with_age(profile):
    def at(hours):
        return s.compute_freshness((NOW - timedelta(hours=hours)).isoformat(), NOW, profile)

    values = [at(1), at(8), at(20), at(50), at(120), at(400)]
    assert values == sorted(values, reverse=True)
    assert values[0] == 1.5 and values[-1] == 0.7
    assert s.compute_freshness("", NOW, profile) == profile["scoring"]["freshness_unknown_multiplier"]
    assert s.compute_freshness("not a date", NOW, profile) == profile["scoring"]["freshness_unknown_multiplier"]
    assert s.compute_freshness(NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), NOW, profile) == 1.5


def test_priority_tier_floors_and_forced_zero(profile):
    assert s.priority_tier(90, 90.0, "ALLOW", [], False, profile) == (1, "")
    assert s.priority_tier(70, 55.0, "ALLOW", [], False, profile)[0] == 2
    assert s.priority_tier(40, 31.0, "ALLOW", [], False, profile)[0] == 3
    assert s.priority_tier(40, 10.0, "ALLOW", [], False, profile)[0] == 0
    assert s.priority_tier(90, 90.0, "FILTER", [], False, profile)[0] == 0
    assert s.priority_tier(90, 90.0, "ALLOW", [], True, profile)[0] == 0
    assert s.priority_tier(10, 90.0, "ALLOW", [], False, profile)[0] == 0  # below min fit
    tier, reason = s.priority_tier(90, 90.0, "REVIEW", ["experience_review"], False, profile)
    assert tier == 2 and "review flags" in reason


def test_degree_gate_depends_on_profile(profile):
    flags = ["degree_required"]
    assert not s.has_degree_gate(flags, profile)
    no_degree = {**profile, "candidate": {**profile["candidate"], "has_degree": False}}
    assert s.has_degree_gate(flags, no_degree)


def test_source_confidence_penalises_aggregators(profile):
    assert s.score_source_confidence("Acme", "greenhouse", "greenhouse", profile) == (1.0, [])
    mult, reasons = s.score_source_confidence("Acme", "", "remotive", profile)
    assert mult == 0.8 and "remotive" in reasons[0]


def test_score_job_end_to_end(profile):
    description = "Python, PostgreSQL, Docker and Linux. Requires 1+ years of experience."
    result = s.score_job(
        job(description=description), "data_engineering", "data engineer",
        now=NOW, profile=profile, eligibility_override=ALLOW,
    )
    assert result.title_match == 30
    assert result.skills_overlap == 32
    assert result.experience_fit == 30
    assert result.fit_score == 92
    assert result.freshness_multiplier == 1.5
    assert result.lead_quality == round(92 * 1.5, 1)
    assert result.priority_tier == 1
    assert any(r.startswith("title:") for r in result.match_reasons)


def test_score_job_filter_decision_forces_tier_zero(profile):
    result = s.score_job(
        job(description="Python Docker Linux Git PostgreSQL"), "data_engineering", "data engineer",
        now=NOW, profile=profile,
        eligibility_override=EligibilityResult(decision="FILTER", flags=["non_us_location"], reasons=["x"]),
    )
    assert result.eligibility_decision == "FILTER"
    assert result.priority_tier == 0
    assert result.fit_score > 0
