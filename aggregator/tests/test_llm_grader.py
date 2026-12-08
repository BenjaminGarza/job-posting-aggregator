from __future__ import annotations

import copy

import pytest

import llm_grader as g

PROFILE = {"grader": {"languages": ["english"], "years_shortfall_limit": 2,
                      "home_region": "Springfield", "relocation_ok": False}}
RESUME = "Built REST endpoints in Flask.\nWrote nightly Python jobs for PostgreSQL.\nB.S. in Computer Science."


def req(rid, kind="skill", necessity="required", **kw):
    base = {"id": rid, "text": f"item {rid}", "kind": kind, "necessity": necessity, "years": None,
            "degree_level": None, "equivalency_allowed": False, "core": False, "primary": False}
    base.update(kw)
    return base


def extracted(reqs, **kw):
    base = {"title_level": "junior", "work_mode": "remote", "us_work_allowed": True,
            "must_live_near": None, "pay": {"min": None, "max": None, "unit": None},
            "requirements": reqs}
    base.update(kw)
    return base


def row(rid, status="met", years=None, evidence="x"):
    return {"id": rid, "status": status, "evidence": evidence, "candidate_years": years}


def test_validate_extract_accepts_good_and_rejects_defects():
    good = extracted([req("r1", core=True, primary=True)])
    assert g.validate_extract(copy.deepcopy(good))
    bad_cases = [
        extracted([]),
        extracted([req("r1", kind="nope")]),
        extracted([req("r1"), req("r1")]),
        extracted([req("r1", kind="years")]),
        extracted([req("r1", years=3)]),
        extracted([req("r1", primary=True)]),
        extracted([req("r1", core=True, primary=True), req("r2", core=True, primary=True)]),
        extracted([req("r1")], us_work_allowed="yes"),
        extracted([req("r1")], title_level="boss"),
        extracted([req("r1")], pay={"min": 9, "max": 5, "unit": "hour"}),
        extracted([req("r1", kind="degree", degree_level="phd")]),
    ]
    for case in bad_cases:
        with pytest.raises(g.GraderError):
            g.validate_extract(case)


def test_validate_match_rejects_defects():
    reqs = [req("r1"), req("r2", kind="years", years=2)]
    ok = {"matches": [row("r1"), row("r2", years=1)]}
    assert len(g.validate_match(ok, reqs)) == 2
    for bad in (
        {"matches": [row("r1")]},
        {"matches": [row("r1"), row("r2", years=1), row("r3")]},
        {"matches": [row("r1"), row("r1"), row("r2", years=1)]},
        {"matches": [row("r1", status="great"), row("r2", years=1)]},
        {"matches": [row("r1"), row("r2", years=None)]},
        {"matches": [row("r1", years=2), row("r2", years=1)]},
        {"nope": []},
    ):
        with pytest.raises(g.GraderError):
            g.validate_match(bad, reqs)


def test_validate_judge():
    assert g.validate_judge({"grade": "plausible", "blocking_gaps": [], "reason": "ok"})
    for bad in ({"grade": "great", "blocking_gaps": [], "reason": "x"},
                {"grade": "poor", "blocking_gaps": "none", "reason": "x"},
                {"grade": "poor", "blocking_gaps": [], "reason": " "}):
        with pytest.raises(g.GraderError):
            g.validate_judge(bad)


def test_unquoted_evidence_is_downgraded_and_counted():
    rows = [row("r1", evidence="Led a team of fifty engineers at a rocket company"),
            row("r2", status="met", years=3, evidence="Built REST endpoints in Flask")]
    rows[1]["id"] = "r2"
    checked, rejected = g.verify_evidence(rows, RESUME)
    assert rejected == 1
    assert checked[0]["status"] == "not_met" and checked[0]["evidence_rejected"]
    assert checked[1]["status"] == "met"


def test_empty_evidence_on_met_row_is_rejected():
    checked, rejected = g.verify_evidence([row("r1", evidence="")], RESUME)
    assert rejected == 1 and checked[0]["status"] == "not_met"


def test_evidence_matches_despite_case_whitespace_punctuation():
    quote = "  built   REST endpoints,\n in FLASK!! "
    checked, rejected = g.verify_evidence([row("r1", evidence=quote)], RESUME)
    assert rejected == 0 and checked[0]["status"] == "met"


def test_evidence_must_match_whole_words():
    # "gres" is inside "PostgreSQL" but is not a quote of the resume.
    checked, rejected = g.verify_evidence([row("r1", evidence="gres")], RESUME)
    assert rejected == 1 and checked[0]["status"] == "not_met"


def test_rejected_years_row_counts_zero_years():
    checked, _ = g.verify_evidence([row("r1", status="met", years=5, evidence="ten years of Rust")], RESUME)
    assert checked[0]["candidate_years"] == 0


def run_decide(reqs, rows, **kw):
    return g.decide(extracted(reqs, **kw), rows, PROFILE)


def test_poor_no_us_work():
    assert run_decide([req("r1")], [row("r1")], us_work_allowed=False)["grade"] == "poor"


def test_poor_senior_title():
    assert run_decide([req("r1")], [row("r1")], title_level="senior")["grade"] == "poor"


def test_poor_hard_degree_without_equivalency():
    r = req("r1", kind="degree", degree_level="master")
    assert run_decide([r], [row("r1", "not_met")])["grade"] == "poor"
    r["equivalency_allowed"] = True
    assert run_decide([r], [row("r1", "not_met")]) is None


def test_poor_language_outside_profile():
    r = req("r1", kind="language", text="Fluent German")
    assert run_decide([r], [row("r1", "not_met")])["grade"] == "poor"
    r["text"] = "Fluent English"
    assert run_decide([r], [row("r1", "not_met")]) is None


def test_poor_years_shortfall_over_limit():
    r = req("r1", kind="years", years=5)
    assert run_decide([r], [row("r1", "partly", years=2)])["grade"] == "poor"
    assert run_decide([r], [row("r1", "partly", years=3)]) is None


def test_poor_two_core_misses_and_primary_miss():
    two = [req("r1", core=True), req("r2", core=True)]
    assert run_decide(two, [row("r1", "not_met"), row("r2", "not_met")])["grade"] == "poor"
    primary = [req("r1", core=True, primary=True), req("r2", core=True)]
    assert run_decide(primary, [row("r1", "not_met"), row("r2")])["grade"] == "poor"
    one = [req("r1", core=True), req("r2", core=True)]
    assert run_decide(one, [row("r1", "not_met"), row("r2")]) is None


def test_strong_when_everything_met():
    reqs = [req("r1", core=True), req("r2", kind="years", years=1), req("r3", necessity="preferred")]
    rows = [row("r1"), row("r2", years=2), row("r3", "not_met")]
    assert run_decide(reqs, rows)["grade"] == "strong"


def test_strong_blocked_by_relocation_or_shortfall_or_partial():
    reqs = [req("r1")]
    assert run_decide(reqs, [row("r1")], must_live_near="Metropolis") is None
    assert run_decide(reqs, [row("r1")], must_live_near="springfield")["grade"] == "strong"
    assert run_decide(reqs, [row("r1", "partly")]) is None
    yr = [req("r1", kind="years", years=2)]
    assert run_decide(yr, [row("r1", years=1)]) is None


def test_no_required_items_never_strong():
    assert run_decide([req("r1", necessity="preferred")], [row("r1")]) is None


def lead(description):
    return {"lead_id": "a:1", "company": "Example Co", "title": "Backend Engineer",
            "url": "https://example.com/1", "location": "Remote", "description": description}


def test_short_description_is_ungraded_with_zero_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(g, "call_model", lambda *a, **k: calls.append(1))
    result = g.grade_lead(lead("too short"), RESUME, PROFILE)
    assert result["grade"] == "ungraded" and calls == []


def test_lead_without_full_description_is_ungraded(monkeypatch, tmp_path):
    fresh = tmp_path / "fresh.json"
    fresh.write_text('{"fresh_leads": [{"lead_id": "a:1", "company": "Example Co", '
                     '"description_excerpt": "' + "x" * 1400 + '"}]}', encoding="utf-8")
    monkeypatch.setattr(g, "FRESH_LEADS_PATH", fresh)
    monkeypatch.setattr(g, "POLLER_LEADS_PATH", tmp_path / "missing.json")
    (loaded,) = g.load_leads()
    assert loaded["description"] == "" and loaded["description_missing"]
    calls = []
    monkeypatch.setattr(g, "call_model", lambda *a, **k: calls.append(1))
    result = g.grade_lead(loaded, RESUME, PROFILE)
    assert result["grade"] == "ungraded" and "registry" in result["reason"] and calls == []


def test_missing_api_key_raises_clear_error(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_MODEL", "some-model")
    with pytest.raises(g.GraderError, match="LLM_API_KEY"):
        g.require_config()
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.delenv("LLM_MODEL")
    with pytest.raises(g.GraderError, match="LLM_MODEL"):
        g.require_config()


def test_render_prompt_does_not_rescan_inserted_text():
    out = g.render_prompt("judge", {"TITLE": "{{COMPANY}}", "COMPANY": "c", "TITLE_LEVEL": "junior",
                                    "WORK_MODE": "remote", "RELOCATION_NEEDED": "false",
                                    "YEARS_SHORTFALL": "0", "ROWS": "[]"})
    assert "{{COMPANY}}" in out
    with pytest.raises(g.GraderError):
        g.render_prompt("judge", {"TITLE": "x"})


def canned(monkeypatch, extract, match, judge=None):
    stages = []

    def fake(prompt, **kw):
        if "turn it into structured requirements" in prompt or "structured requirements" in prompt[:200]:
            stages.append("extract")
            return extract
        if "compare one candidate resume" in prompt:
            stages.append("match")
            return match
        stages.append("judge")
        return judge

    monkeypatch.setattr(g, "call_model", fake)
    return stages


LONG = "Backend engineer wanted. " * 20


def test_end_to_end_rule_strong(monkeypatch):
    ext = extracted([req("r1", core=True, primary=True)])
    mat = {"matches": [row("r1", evidence="Built REST endpoints in Flask")]}
    stages = canned(monkeypatch, ext, mat)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "strong" and result["method"] == "rule"
    assert stages == ["extract", "match"]


def test_end_to_end_invented_evidence_prevents_strong(monkeypatch):
    ext = extracted([req("r1", core=True, primary=True)])
    mat = {"matches": [row("r1", evidence="Ten years of Rust at a bank")]}
    canned(monkeypatch, ext, mat)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "poor" and result["evidence_rejected"] == 1


def test_end_to_end_judge_used_for_ambiguous(monkeypatch):
    ext = extracted([req("r1"), req("r2", core=True)])
    mat = {"matches": [row("r1", "partly", evidence="Wrote nightly Python jobs"), row("r2")]}
    mat["matches"][1]["evidence"] = "Built REST endpoints in Flask"
    judge = {"grade": "plausible", "blocking_gaps": ["r1 partial"], "reason": "close"}
    stages = canned(monkeypatch, ext, mat, judge)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "plausible" and result["method"] == "judge"
    assert stages[-1] == "judge" and result["blocking_gaps"] == ["r1 partial"]


def test_judge_strong_capped_on_relocation(monkeypatch):
    ext = extracted([req("r1")], must_live_near="Metropolis")
    mat = {"matches": [row("r1", evidence="Built REST endpoints in Flask")]}
    judge = {"grade": "strong", "blocking_gaps": [], "reason": "great"}
    canned(monkeypatch, ext, mat, judge)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "plausible" and "relocation" in result["reason"]


def test_judge_plausible_capped_when_core_not_met(monkeypatch):
    # One core miss (not primary) leaves the rules undecided; the judge may not lift it past long_shot.
    ext = extracted([req("r1"), req("r2", core=True)])
    mat = {"matches": [row("r1", evidence="Built REST endpoints in Flask"), row("r2", "not_met", evidence="")]}
    mat["matches"][1]["id"] = "r2"
    judge = {"grade": "plausible", "blocking_gaps": [], "reason": "close"}
    canned(monkeypatch, ext, mat, judge)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "long_shot" and "core requirement" in result["reason"]


def test_model_failure_becomes_error_not_guess(monkeypatch):
    def boom(prompt, **kw):
        raise g.GraderError("API returned HTTP 400")
    monkeypatch.setattr(g, "call_model", boom)
    result = g.grade_lead(lead(LONG), RESUME, PROFILE)
    assert result["grade"] == "error" and "HTTP 400" in result["reason"]


def test_malformed_stage_output_becomes_error(monkeypatch):
    canned(monkeypatch, {"title_level": "junior"}, {})
    assert g.grade_lead(lead(LONG), RESUME, PROFILE)["grade"] == "error"


def test_cache_skips_second_call_and_ignores_errors(monkeypatch, tmp_path):
    ext = extracted([req("r1", core=True, primary=True)])
    mat = {"matches": [row("r1", evidence="Built REST endpoints in Flask")]}
    stages = canned(monkeypatch, ext, mat)
    path = tmp_path / "cache.json"
    g.grade_all([lead(LONG)], RESUME, PROFILE, cache_path=path)
    n = len(stages)
    g.grade_all([lead(LONG)], RESUME, PROFILE, cache_path=path)
    assert len(stages) == n
