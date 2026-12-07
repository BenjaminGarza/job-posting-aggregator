"""Offline tests for posting_text (no network, no browser)."""

from __future__ import annotations

from pathlib import Path

import pytest

import posting_text as pt

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "job_pages"

CLEAN_BODY = (
    "We are hiring a quality engineer to build and maintain automated tests for APIs and data pipelines. "
    "You will write test plans, track defects, and work closely with developers across each release cycle. "
    "Requirements include scripting experience and strong written communication."
)


def test_applicant_signal_keeps_over_as_at_least():
    s = pt.parse_applicant_signal("Tucson, AZ · Reposted 2 weeks ago · Over 100 people clicked apply")
    assert s == {"text": "Over 100 people clicked apply", "count": 100, "at_least": True, "metric": "clicked_apply"}
    assert pt.parse_applicant_signal("21 applicants")["count"] == 21
    assert pt.parse_applicant_signal("Remote · Full-time") == {}


def test_posted_vs_reposted():
    assert pt.parse_posted("Tempe, AZ · Reposted 7 months ago · 26 people clicked apply") == {
        "text": "Reposted 7 months ago", "reposted": True, "age_text": "7 months ago"}
    assert pt.parse_posted("Posted yesterday")["reposted"] is False


def test_noise_check_catches_stored_contaminated_descriptions():
    li = (FIXTURES / "contaminated_linkedin_search.txt").read_text(encoding="utf-8")
    zip_ = (FIXTURES / "contaminated_zip_cards.txt").read_text(encoding="utf-8")
    assert {"search_results_count", "search_ranking_note", "search_selected_card"} <= set(pt.description_noise(li))
    assert "multiple_job_cards" in pt.description_noise(zip_)
    assert "jobs_you_may_like" in pt.description_noise(zip_)


def test_finalize_drops_noisy_description_and_marks_incomplete():
    rec = pt.empty_record("linkedin", "https://www.linkedin.com/jobs/view/1")
    rec["posting_status"] = "open"
    rec["description"] = (FIXTURES / "contaminated_linkedin_search.txt").read_text(encoding="utf-8")
    out = pt.finalize(rec)
    assert out["description"] == "" and out["capture_quality"] == "incomplete"
    assert any(p.startswith("noise:") for p in out["problems"])


def test_finalize_keeps_clean_description():
    rec = pt.empty_record("indeed", "https://www.indeed.com/viewjob?jk=1")
    rec["posting_status"] = "open"
    rec["description"] = CLEAN_BODY
    out = pt.finalize(rec)
    assert out["capture_quality"] == "clean" and out["problems"] == [] and out["description"] == CLEAN_BODY
    assert not pt.description_noise(out["description"])


def test_finalize_flags_missing_and_short_descriptions():
    rec = pt.empty_record("indeed", "https://www.indeed.com/viewjob?jk=2")
    rec["posting_status"] = "open"
    assert "no_description" in pt.finalize(rec)["problems"]
    rec = pt.empty_record("indeed", "https://www.indeed.com/viewjob?jk=3")
    rec["posting_status"] = "open"
    rec["description"] = "Too short."
    assert "description_too_short" in pt.finalize(rec)["problems"]


def test_html_to_text_bullets_and_blocks():
    text = pt.html_to_text("<div><p>Duties</p><ul><li>Write tests</li><li>Fix bugs</li></ul><script>x()</script></div>")
    assert [ln for ln in text.splitlines() if ln] == ["Duties", "- Write tests", "- Fix bugs"]


def test_board_from_url():
    assert pt.board_from_url("https://www.linkedin.com/jobs/view/1") == "linkedin"
    assert pt.board_from_url("https://www.indeed.com/viewjob?jk=a") == "indeed"
    assert pt.board_from_url("https://www.ziprecruiter.com/jobs/x") == "ziprecruiter"
    assert pt.board_from_url("https://careers.example.com/job/1") == "careers.example.com"


def test_employer_url_parsing():
    assert pt.parse_employer_posting_url(
        "https://jobs.ashbyhq.com/example/b856d0c2-df8e-492a-9044-62b0fd3c30b6?source=x") == (
        "ashby", "example", "b856d0c2-df8e-492a-9044-62b0fd3c30b6")
    assert pt.parse_employer_posting_url("https://job-boards.greenhouse.io/gitlab/jobs/8931347002?x=1") == (
        "greenhouse", "gitlab", "8931347002")
    assert pt.parse_employer_posting_url("https://jobs.lever.co/ethena/e92361ad-b085-4957-9bde-f28b2113d24c/apply")[0] == "lever"
    assert pt.parse_employer_posting_url("https://careers.example.com/open-positions/64.579") is None


def _open_record() -> dict:
    rec = pt.empty_record("linkedin", "https://www.linkedin.com/jobs/view/1")
    rec["posting_status"] = "open"
    return rec


def test_employer_facts_give_first_posted_date_and_close():
    from ats_adapters import AtsFetchError

    def fetch_open(url):
        return {"jobs": [{"id": "b856d0c2-df8e-492a-9044-62b0fd3c30b6", "publishedAt": "2026-10-01T00:00:00Z"}]}

    def fetch_404(url):
        raise AtsFetchError("HTTP 404", http_status=404)

    url = "https://jobs.ashbyhq.com/example/b856d0c2-df8e-492a-9044-62b0fd3c30b6"
    facts = pt.employer_posting_facts(url, fetch_open)
    assert facts["status"] == "open" and facts["posted_at"] == "2026-10-01T00:00:00Z"
    rec = pt.apply_employer_facts(_open_record(), facts)
    assert rec["original_posted_at"] == "2026-10-01T00:00:00Z"
    gone = pt.employer_posting_facts("https://job-boards.greenhouse.io/gitlab/jobs/1", fetch_404)
    assert gone["status"] == "closed"
    rec = pt.apply_employer_facts(_open_record(), gone)
    assert rec["posting_status"] == "closed"


def test_employer_facts_other_hosts_and_errors():
    from ats_adapters import AtsFetchError

    assert pt.employer_posting_facts("https://careers.example.com/x", lambda u: {}) == {}
    lever = pt.employer_posting_facts(
        "https://jobs.lever.co/ethena/e92361ad-b085-4957-9bde-f28b2113d24c", lambda u: {"createdAt": 1700000000000})
    assert lever["status"] == "open" and lever["posted_at"]

    def boom(url):
        raise AtsFetchError("HTTP 500", http_status=500)

    failed = pt.employer_posting_facts("https://job-boards.greenhouse.io/gitlab/jobs/1", boom)
    assert failed["status"] == "unknown" and failed["error"]


def test_board_failure_summary_flags_broken_extractor_only():
    def rec(board, quality, status="open", problems=()):
        r = pt.empty_record(board, f"https://x/{board}/{quality}/{len(problems)}")
        r.update(capture_quality=quality, posting_status=status, problems=list(problems))
        return r

    ok = {str(i): rec("linkedin", "clean") for i in range(3)}
    assert pt.board_failure_summary(ok) == {}
    broken = {str(i): rec("indeed", "incomplete", problems=["no_job_data"]) for i in range(3)}
    assert "indeed" in pt.board_failure_summary(broken)
    benign = {str(i): rec("indeed", "incomplete", problems=["blocked_by_verification"]) for i in range(3)}
    assert pt.board_failure_summary(benign) == {}


@pytest.mark.parametrize("body", [CLEAN_BODY])
def test_clean_descriptions_never_carry_other_listings(body):
    assert pt.description_noise(body) == []
