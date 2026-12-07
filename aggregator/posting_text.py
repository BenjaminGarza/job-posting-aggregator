"""Pure text helpers for job postings: parsing, contamination checks, employer ATS lookups.

Job-board pages are noisy. A description scraped from one can silently absorb a
search-results list, "similar jobs" cards or page chrome, and a downstream
grader would then score the wrong text. This module holds the offline,
dependency-light pieces that keep that from happening:

* parse_applicant_signal / parse_posted: turn board phrases such as
  "Over 100 people clicked apply" or "Reposted 7 months ago" into fields.
* description_noise / finalize: mark a record incomplete (and drop its
  description) when markers of other listings are present.
* html_to_text: job-description HTML to plain text.
* parse_employer_posting_url / employer_posting_facts / apply_employer_facts:
  a listing that links to an employer's own Greenhouse, Lever or Ashby posting
  gets its real first-posted date and open/closed status from the public API.
* board_failure_summary: flags a source whose extraction looks broken.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from ats_adapters import AtsFetchError, epoch_ms_to_iso, fetch_json

CLOSED_STATUSES = {"closed", "removed"}
MIN_CLEAN_DESCRIPTION_CHARS = 200

_BOARD_HOSTS = {
    "linkedin.com": "linkedin",
    "indeed.com": "indeed",
    "ziprecruiter.com": "ziprecruiter",
}


def board_from_url(url: str) -> str:
    """Board name from a URL host (linkedin, indeed, ziprecruiter), else the bare host."""
    host = (urlparse(url or "").hostname or "").lower()
    for suffix, name in _BOARD_HOSTS.items():
        if host == suffix or host.endswith("." + suffix):
            return name
    return host.removeprefix("www.") or "unknown"


# --------------------------------------------------------------------------
# Phrase parsers
# --------------------------------------------------------------------------

_APPLICANTS_RE = re.compile(
    r"(?P<over>over\s+)?(?P<n>\d[\d,]*)(?P<plus>\+)?\s+(?:people\s+clicked\s+apply|applicants?|people\s+applied)",
    re.I,
)


def parse_applicant_signal(text: str) -> dict[str, Any]:
    """'Over 100 people clicked apply' -> {text, count: 100, at_least: True, metric: 'clicked_apply'}.
    Returns {} when the text has no applicant count."""
    m = _APPLICANTS_RE.search(text or "")
    if not m:
        return {}
    phrase = m.group(0)
    return {
        "text": phrase.strip(),
        "count": int(m.group("n").replace(",", "")),
        "at_least": bool(m.group("over") or m.group("plus")),
        "metric": "clicked_apply" if "clicked" in phrase.lower() else "applicants",
    }


_POSTED_RE = re.compile(
    r"\b(?P<kind>re-?posted|posted)\s+(?P<age>(?:\d+\s*\+?\s*(?:minute|min|hour|hr|day|week|month|year)s?\s+ago)"
    r"|today|yesterday|just now)",
    re.I,
)


def parse_posted(text: str) -> dict[str, Any]:
    """'Reposted 7 months ago' -> {text, reposted: True, age_text: '7 months ago'}. {} when absent.
    The age is kept as text; any timestamp derived from it is an estimate."""
    m = _POSTED_RE.search(text or "")
    if not m:
        return {}
    return {
        "text": m.group(0).strip(),
        "reposted": m.group("kind").lower().startswith("re"),
        "age_text": m.group("age").strip(),
    }


# --------------------------------------------------------------------------
# Contamination check
# --------------------------------------------------------------------------

# Markers that only appear when text from a search-results list or other job
# cards leaked into a captured description. A real posting body never contains
# a result count, a ranking explainer or a run of "view job details" links.
NOISE_MARKERS: list[tuple[str, re.Pattern[str]]] = [
    ("search_results_count", re.compile(r"^\s*\d+\+?\s+results\s*$", re.I | re.M)),
    ("search_ranking_note", re.compile(r"how promoted jobs are ranked|how ai search works", re.I)),
    ("search_selected_card", re.compile(r"^\s*selected,\s", re.I | re.M)),
    ("jobs_you_may_like", re.compile(r"jobs you may (?:be interested in|like)|similar jobs|people also viewed", re.I)),
]


def description_noise(text: str) -> list[str]:
    """Problems that mark a description as contaminated by other listings."""
    problems = [name for name, rx in NOISE_MARKERS if rx.search(text or "")]
    if len(re.findall(r"view job details", text or "", re.I)) > 1:
        problems.append("multiple_job_cards")
    return problems


# --------------------------------------------------------------------------
# HTML to text, records, quality gate
# --------------------------------------------------------------------------

_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"}


def html_to_text(fragment: str) -> str:
    """Job-description HTML to plain text with one block per line and '- ' bullets."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(fragment or "", "lxml")
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    for li in soup.find_all("li"):
        li.insert(0, "- ")
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    text = soup.get_text("")
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln == "-":  # empty list item
            continue
        if not ln:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out).strip()


def empty_record(board: str, url: str, final_url: str = "", http_status: int | None = None) -> dict[str, Any]:
    return {
        "board": board, "url": url, "final_url": final_url or url, "http_status": http_status,
        "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "title": "", "company": "", "location": "", "location_type": "",
        "pay_text": "", "pay_min": None, "pay_max": None, "pay_interval": "",
        "employment_type": "",
        "posted_text": "", "posted_at": "", "reposted": None, "original_posted_at": "",
        "applicant_text": "", "applicant_count": None, "applicant_count_at_least": False, "applicant_metric": "",
        "promoted": False,
        "posting_status": "unknown", "closed_reason": "",
        "description": "", "description_source": "",
        "capture_quality": "incomplete", "problems": [],
    }


def finalize(rec: dict[str, Any]) -> dict[str, Any]:
    """Quality gate for any extractor. A record is clean only when the
    description is the posting's own body: long enough and free of other listings."""
    problems = list(rec.get("problems") or [])
    desc = rec.get("description") or ""
    if rec["posting_status"] in CLOSED_STATUSES:
        pass  # closed postings are kept as records; they never reach grading
    elif not desc:
        problems.append("no_description")
    elif len(desc) < MIN_CLEAN_DESCRIPTION_CHARS:
        problems.append("description_too_short")
    noise = description_noise(desc)
    if noise:
        problems += [f"noise:{n}" for n in noise]
        rec["description"] = ""
    rec["problems"] = sorted(set(problems))
    rec["capture_quality"] = "clean" if not rec["problems"] and rec["description"] else "incomplete"
    return rec


# --------------------------------------------------------------------------
# Employer posting lookup: a board listing that links to the employer's own
# Greenhouse, Lever or Ashby posting gets its real first-posted date and
# open/closed status from the employer's public API (plain HTTP, no browser).
# --------------------------------------------------------------------------

_EMPLOYER_URL_PATTERNS = [
    ("greenhouse", re.compile(r"https?://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([^/?#]+)/jobs/(\d+)", re.I)),
    ("lever", re.compile(r"https?://jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", re.I)),
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", re.I)),
]


def parse_employer_posting_url(url: str) -> tuple[str, str, str] | None:
    """(ats, board slug, job id) for a Greenhouse/Lever/Ashby posting URL, else None."""
    for ats, rx in _EMPLOYER_URL_PATTERNS:
        m = rx.match(url or "")
        if m:
            return ats, m.group(1), m.group(2)
    return None


def employer_posting_facts(url: str, fetch: Any = None) -> dict[str, Any]:
    """{ats, status: open|closed|unknown, posted_at, error}. `fetch` is injectable for tests."""
    fetch = fetch or fetch_json
    parsed = parse_employer_posting_url(url)
    if not parsed:
        return {}
    ats, slug, job_id = parsed
    out: dict[str, Any] = {"ats": ats, "status": "unknown", "posted_at": "", "error": ""}
    try:
        if ats == "greenhouse":
            job = fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}")
            out["status"] = "open"
            out["posted_at"] = str(job.get("first_published") or "")
        elif ats == "lever":
            job = fetch(f"https://api.lever.co/v0/postings/{slug}/{job_id}")
            out["status"] = "open"
            out["posted_at"] = epoch_ms_to_iso(job.get("createdAt"))
        else:
            board = fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            job = next((j for j in board.get("jobs") or [] if str(j.get("id")) == job_id), None)
            if job is None:
                out["status"] = "closed"
            else:
                out["status"] = "open"
                out["posted_at"] = str(job.get("publishedAt") or "")
    except AtsFetchError as err:
        if err.http_status == 404:
            out["status"] = "closed"
        else:
            out["error"] = str(err)[:200]
    return out


def apply_employer_facts(rec: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """Fold employer-API facts into a board record. The employer's own posting
    wins over the board for status and first-posted date."""
    if not facts:
        return rec
    rec["employer_posting"] = facts
    if facts.get("status") == "closed" and rec["posting_status"] not in CLOSED_STATUSES:
        rec["posting_status"] = "closed"
        rec["closed_reason"] = f"employer {facts['ats']} posting no longer listed"
    if facts.get("posted_at"):
        rec["original_posted_at"] = facts["posted_at"]
    return rec


def board_failure_summary(records: dict[str, dict[str, Any]], min_count: int = 3) -> dict[str, str]:
    """Boards whose extraction looks broken: more than half of their records are
    incomplete for a reason other than closed/removed/blocked/not-a-detail-page."""
    benign = ("blocked_by_verification", "saved_panel_url_not_a_detail_page")
    per: dict[str, list[dict[str, Any]]] = {}
    for rec in records.values():
        if rec["posting_status"] in CLOSED_STATUSES or any(p in benign for p in rec["problems"]):
            continue
        per.setdefault(rec["board"], []).append(rec)
    out: dict[str, str] = {}
    for board, recs in per.items():
        bad = [r for r in recs if r["capture_quality"] != "clean"]
        if len(recs) >= min_count and len(bad) * 2 > len(recs):
            reasons = sorted({p for r in bad for p in r["problems"]})
            out[board] = f"{len(bad)}/{len(recs)} records incomplete: {', '.join(reasons)[:300]}"
    return out
