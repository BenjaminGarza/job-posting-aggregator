"""Three-stage LLM lead grader with code-verified evidence.

Stages:
  1. extract: an LLM reads only the posting and returns structured requirements.
  2. match:   an LLM compares a resume to those requirements and quotes evidence.
  3. judge:   an LLM gives the final grade, but only when code cannot decide.

Why the evidence check exists: the model is not trusted to quote the resume
honestly. A match row that claims "met" or "partly" must carry evidence copied
from the resume. Code normalizes both sides (lowercase, strip punctuation,
collapse whitespace) and requires the evidence to be a substring of the resume.
A row that fails is downgraded to not_met and counted in evidence_rejected, so
an invented quote can never lift a grade. The same idea applies to the whole
pipeline: models read and summarize, code enforces the hard rules (decide())
and caps (relocation), and any failure becomes grade "error" instead of a guess.

Configuration (environment):
  LLM_API_URL    OpenAI-compatible chat completions URL
                 (default https://api.openai.com/v1/chat/completions)
  LLM_API_KEY    required
  LLM_MODEL      required, no default

Usage:
  python aggregator/llm_grader.py [--limit N] [--company X] [--profile PATH] [--resume PATH] [--registry]
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from atomic_io import atomic_write_json  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
CACHE_PATH = ROOT / "runtime" / "llm_grades.json"
FRESH_LEADS_PATH = ROOT / "output" / "fresh_leads.json"
POLLER_LEADS_PATH = ROOT / "runtime" / "poller_leads.json"
OUT_MD = ROOT / "output" / "graded_leads.md"
OUT_JSON = ROOT / "output" / "graded_leads.json"

PROMPT_VERSION = "generic-v2"  # v2: attitudes and soft traits are not extracted as requirements
DEFAULT_API_URL = "https://api.openai.com/v1/chat/completions"
MIN_DESCRIPTION_CHARS = 300
MAX_DESCRIPTION_CHARS = 12000
GRADE_ORDER = ["strong", "plausible", "long_shot", "poor", "ungraded", "error"]

KINDS = {"years", "degree", "skill", "language", "location", "license", "clearance", "other"}
NECESSITY = {"required", "preferred"}
DEGREE_LEVELS = {"none", "associate", "bachelor", "master", "doctorate"}
HARD_DEGREE_LEVELS = {"bachelor", "master", "doctorate"}
TITLE_LEVELS = {"intern", "junior", "mid", "senior", "staff", "manager", "executive", "unknown"}
SENIOR_LEVELS = {"senior", "staff", "manager", "executive"}
WORK_MODES = {"remote", "hybrid", "onsite", "unknown"}
PAY_UNITS = {"hour", "month", "year"}
STATUSES = {"met", "partly", "not_met"}
JUDGE_GRADES = {"strong", "plausible", "long_shot", "poor"}


class GraderError(Exception):
    """Any failure that must turn into grade "error" rather than a guess."""


# ---------------------------------------------------------------- model access

def require_config() -> tuple[str, str, str]:
    key = os.environ.get("LLM_API_KEY", "").strip()
    model = os.environ.get("LLM_MODEL", "").strip()
    if not key:
        raise GraderError("LLM_API_KEY is not set; export it before grading")
    if not model:
        raise GraderError("LLM_MODEL is not set; export the model name before grading")
    return os.environ.get("LLM_API_URL", "").strip() or DEFAULT_API_URL, key, model


def call_model(prompt: str, *, timeout: int = 120) -> dict[str, Any]:
    """Send one prompt, return the parsed JSON object the model answered with."""
    url, key, model = require_config()
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    raw = _send_with_retry(request, timeout)
    try:
        content = json.loads(raw)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise GraderError(f"unexpected API response shape: {exc}") from exc
    return parse_json_object(content)


def _send_with_retry(request: urllib.request.Request, timeout: int) -> str:
    rate_limit_tries, transient_tries = 4, 3
    rate_attempt = transient_attempt = 0
    while True:
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300] if hasattr(exc, "read") else ""
            if exc.code == 429 and rate_attempt + 1 < rate_limit_tries:
                header = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = min(float(header), 60.0) if header else 2.0 * 2 ** rate_attempt
                except ValueError:
                    wait = 2.0 * 2 ** rate_attempt
                rate_attempt += 1
                time.sleep(wait)
            elif exc.code >= 500 and transient_attempt + 1 < transient_tries:
                transient_attempt += 1
                time.sleep(1.5 * transient_attempt)
            else:
                raise GraderError(f"API returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            if transient_attempt + 1 < transient_tries:
                transient_attempt += 1
                time.sleep(1.5 * transient_attempt)
            else:
                raise GraderError(f"network failure: {exc}") from exc


def parse_json_object(text: Any) -> dict[str, Any]:
    if not isinstance(text, str):
        raise GraderError("model returned no text content")
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
    try:
        value = json.loads(cleaned)
    except ValueError as exc:
        raise GraderError(f"model output is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise GraderError("model output is not a JSON object")
    return value


# --------------------------------------------------------------------- prompts

def render_prompt(name: str, values: dict[str, str]) -> str:
    """Fill {{PLACEHOLDER}} slots in one pass so inserted text is never re-scanned."""
    template = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")

    def fill(match: re.Match[str]) -> str:
        slot = match.group(1)
        if slot not in values:
            raise GraderError(f"prompt {name} has unfilled placeholder {slot}")
        return values[slot]

    return re.sub(r"\{\{([A-Z_]+)\}\}", fill, template)


def clean_description(value: Any) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", "" if value is None else str(value)))
    return re.sub(r"\s+", " ", text).strip()


# ----------------------------------------------------------------- validators

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise GraderError(message)


def validate_extract(data: Any) -> dict[str, Any]:
    _require(isinstance(data, dict), "extract: output is not an object")
    _require(data.get("title_level") in TITLE_LEVELS, "extract: bad title_level")
    _require(data.get("work_mode") in WORK_MODES, "extract: bad work_mode")
    _require(isinstance(data.get("us_work_allowed"), bool), "extract: us_work_allowed must be boolean")
    near = data.get("must_live_near")
    _require(near is None or isinstance(near, str), "extract: must_live_near must be string or null")
    pay = data.get("pay")
    _require(isinstance(pay, dict), "extract: pay must be an object")
    for field in ("min", "max"):
        _require(pay.get(field) is None or (_is_number(pay[field]) and pay[field] >= 0),
                 f"extract: pay.{field} must be a non-negative number or null")
    _require(pay.get("unit") is None or pay.get("unit") in PAY_UNITS, "extract: bad pay.unit")
    if pay.get("min") is not None and pay.get("max") is not None:
        _require(pay["min"] <= pay["max"], "extract: pay.min exceeds pay.max")
    reqs = data.get("requirements")
    _require(isinstance(reqs, list) and reqs, "extract: requirements must be a non-empty list")
    seen: set[str] = set()
    primaries = 0
    for req in reqs:
        _require(isinstance(req, dict), "extract: requirement is not an object")
        rid = req.get("id")
        _require(isinstance(rid, str) and rid and rid not in seen, f"extract: bad or duplicate id {rid!r}")
        seen.add(rid)
        _require(isinstance(req.get("text"), str) and req["text"].strip(), f"extract: {rid} has no text")
        _require(req.get("kind") in KINDS, f"extract: {rid} bad kind")
        _require(req.get("necessity") in NECESSITY, f"extract: {rid} bad necessity")
        years = req.get("years")
        if req["kind"] == "years":
            _require(_is_number(years) and years >= 0, f"extract: {rid} years kind needs a number")
        else:
            _require(years is None, f"extract: {rid} years must be null for kind {req['kind']}")
        level = req.get("degree_level")
        if req["kind"] == "degree":
            _require(level in DEGREE_LEVELS, f"extract: {rid} bad degree_level")
        else:
            _require(level is None, f"extract: {rid} degree_level must be null for kind {req['kind']}")
        for flag in ("equivalency_allowed", "core", "primary"):
            _require(isinstance(req.get(flag), bool), f"extract: {rid} {flag} must be boolean")
        if req["primary"]:
            _require(req["core"], f"extract: {rid} primary must also be core")
            primaries += 1
    _require(primaries <= 1, "extract: more than one primary requirement")
    return data


def validate_match(data: Any, requirements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    _require(isinstance(data, dict) and isinstance(data.get("matches"), list), "match: matches must be a list")
    by_id = {r["id"]: r for r in requirements}
    rows: dict[str, dict[str, Any]] = {}
    for row in data["matches"]:
        _require(isinstance(row, dict), "match: row is not an object")
        rid = row.get("id")
        _require(rid in by_id, f"match: unknown id {rid!r}")
        _require(rid not in rows, f"match: duplicate id {rid}")
        _require(row.get("status") in STATUSES, f"match: {rid} bad status")
        _require(isinstance(row.get("evidence"), str), f"match: {rid} evidence must be a string")
        years = row.get("candidate_years")
        if by_id[rid]["kind"] == "years":
            _require(_is_number(years) and years >= 0, f"match: {rid} candidate_years must be a number")
        else:
            _require(years is None, f"match: {rid} candidate_years must be null")
        rows[rid] = row
    missing = [rid for rid in by_id if rid not in rows]
    _require(not missing, f"match: missing rows for {missing}")
    return [rows[r["id"]] for r in requirements]


def validate_judge(data: Any) -> dict[str, Any]:
    _require(isinstance(data, dict), "judge: output is not an object")
    _require(data.get("grade") in JUDGE_GRADES, "judge: bad grade")
    gaps = data.get("blocking_gaps")
    _require(isinstance(gaps, list) and all(isinstance(g, str) for g in gaps), "judge: blocking_gaps must be a list of strings")
    _require(isinstance(data.get("reason"), str) and data["reason"].strip(), "judge: reason is empty")
    return data


# ------------------------------------------------------- evidence verification

def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", value.lower())).strip()


def verify_evidence(rows: list[dict[str, Any]], resume_text: str) -> tuple[list[dict[str, Any]], int]:
    """Downgrade any met/partly row whose quote is not found in the resume."""
    haystack = normalize_text(resume_text)
    checked: list[dict[str, Any]] = []
    rejected = 0
    for row in rows:
        row = dict(row)
        if row["status"] in ("met", "partly"):
            needle = normalize_text(row["evidence"])
            # Whole-word match: "sql" must not pass because the resume says "mysqldump".
            if len(needle) < 3 or f" {needle} " not in f" {haystack} ":
                row["status"] = "not_met"
                row["evidence"] = ""
                row["candidate_years"] = 0 if row["candidate_years"] is not None else None
                row["evidence_rejected"] = True
                rejected += 1
        checked.append(row)
    return checked, rejected


# ----------------------------------------------------------------- rule engine

def grader_settings(profile: dict[str, Any]) -> dict[str, Any]:
    section = profile.get("grader") or {}
    languages = section.get("languages") or ["english"]
    return {
        "languages": [str(x).strip().lower() for x in languages if str(x).strip()],
        "years_shortfall_limit": float(section.get("years_shortfall_limit", 2)),
        "home_region": str(section.get("home_region") or "").strip(),
        "relocation_ok": bool(section.get("relocation_ok", False)),
    }


def needs_relocation(extracted: dict[str, Any], settings: dict[str, Any]) -> bool:
    near = (extracted.get("must_live_near") or "").strip()
    if not near or settings["relocation_ok"]:
        return False
    home = normalize_text(settings["home_region"])
    place = normalize_text(near)
    return not (home and (home in place or place in home))


def years_shortfall(requirements: list[dict[str, Any]], rows: list[dict[str, Any]]) -> float:
    worst = 0.0
    for req, row in zip(requirements, rows):
        if req["kind"] == "years" and req["necessity"] == "required":
            have = row["candidate_years"] or 0
            worst = max(worst, float(req["years"]) - float(have))
    return worst


def decide(extracted: dict[str, Any], rows: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, str] | None:
    """Deterministic grade for clear cases, None when the judge must decide."""
    settings = grader_settings(profile)
    reqs = extracted["requirements"]
    pairs = list(zip(reqs, rows))
    if not extracted["us_work_allowed"]:
        return {"grade": "poor", "reason": "Posting does not allow work from the US."}
    if extracted["title_level"] in SENIOR_LEVELS:
        return {"grade": "poor", "reason": f"Title level is {extracted['title_level']}."}
    for req, row in pairs:
        if req["necessity"] != "required":
            continue
        if (req["kind"] == "degree" and req["degree_level"] in HARD_DEGREE_LEVELS
                and not req["equivalency_allowed"] and row["status"] == "not_met"):
            return {"grade": "poor", "reason": f"Required degree not held: {req['text']}."}
        if req["kind"] == "language" and row["status"] != "met":
            text = req["text"].lower()
            if not any(lang in text for lang in settings["languages"]):
                return {"grade": "poor", "reason": f"Required language outside the profile: {req['text']}."}
    shortfall = years_shortfall(reqs, rows)
    if shortfall > settings["years_shortfall_limit"]:
        return {"grade": "poor", "reason": f"Experience short by {shortfall:g} years, above the limit."}
    core_misses = [req for req, row in pairs
                   if req["necessity"] == "required" and req["core"] and row["status"] == "not_met"]
    if len(core_misses) >= 2:
        return {"grade": "poor", "reason": "Two or more core requirements are not met."}
    if any(req["primary"] for req in core_misses):
        return {"grade": "poor", "reason": f"Primary requirement not met: {core_misses[0]['text']}."}
    required = [row for req, row in pairs if req["necessity"] == "required"]
    if (required and all(row["status"] == "met" for row in required)
            and shortfall <= 0 and not needs_relocation(extracted, settings)):
        return {"grade": "strong", "reason": "Every required item is met with no experience gap."}
    return None


# ------------------------------------------------------------------- pipeline

def new_result(lead: dict[str, Any], grade: str, reason: str, **extra: Any) -> dict[str, Any]:
    result = {
        "lead_id": lead.get("lead_id", ""), "company": lead.get("company", ""),
        "title": lead.get("title", ""), "url": lead.get("url", ""),
        "grade": grade, "reason": reason, "blocking_gaps": [], "method": "none",
        "evidence_rejected": 0,
    }
    result.update(extra)
    return result


def grade_lead(lead: dict[str, Any], resume_text: str, profile: dict[str, Any]) -> dict[str, Any]:
    if lead.get("description_missing"):
        return new_result(lead, "ungraded", "Full description is not in the lead registry.")
    description = clean_description(lead.get("description"))
    if len(description) < MIN_DESCRIPTION_CHARS:
        return new_result(lead, "ungraded", f"Description under {MIN_DESCRIPTION_CHARS} characters.")
    try:
        extracted = validate_extract(call_model(render_prompt("extract", {
            "TITLE": str(lead.get("title", "")), "COMPANY": str(lead.get("company", "")),
            "LOCATION": str(lead.get("location", "")),
            "DESCRIPTION": description[:MAX_DESCRIPTION_CHARS],
        })))
        reqs = extracted["requirements"]
        rows = validate_match(call_model(render_prompt("match", {
            "RESUME": resume_text, "REQUIREMENTS": json.dumps(reqs, indent=1),
        })), reqs)
        rows, rejected = verify_evidence(rows, resume_text)
        settings = grader_settings(profile)
        relocation = needs_relocation(extracted, settings)
        verdict = decide(extracted, rows, profile)
        if verdict is not None:
            return new_result(lead, verdict["grade"], verdict["reason"], method="rule",
                              evidence_rejected=rejected)
        combined = [{"requirement": r, "match": {k: m[k] for k in ("status", "evidence", "candidate_years")}}
                    for r, m in zip(reqs, rows)]
        judged = validate_judge(call_model(render_prompt("judge", {
            "TITLE": str(lead.get("title", "")), "COMPANY": str(lead.get("company", "")),
            "TITLE_LEVEL": extracted["title_level"], "WORK_MODE": extracted["work_mode"],
            "RELOCATION_NEEDED": "true" if relocation else "false",
            "YEARS_SHORTFALL": f"{years_shortfall(reqs, rows):g}",
            "ROWS": json.dumps(combined, indent=1),
        })))
        grade, reason = judged["grade"], judged["reason"].strip()
        core_missed = any(r["necessity"] == "required" and r["core"] and m["status"] == "not_met"
                          for r, m in zip(reqs, rows))
        if grade in ("strong", "plausible") and core_missed:
            grade, reason = "long_shot", reason + " Capped at long_shot because a core requirement is not met."
        if grade == "strong" and relocation:
            grade, reason = "plausible", reason + " Capped from strong because relocation is needed."
        return new_result(lead, grade, reason, method="judge", evidence_rejected=rejected,
                          blocking_gaps=judged["blocking_gaps"])
    except GraderError as exc:
        return new_result(lead, "error", str(exc))


# ----------------------------------------------------------------- IO and CLI

def load_profile(path: Path | None = None) -> dict[str, Any]:
    path = path or next(p for p in (ROOT / "config" / "profile.yaml", ROOT / "config" / "profile.example.yaml") if p.exists())
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def load_resume(path: Path | None = None) -> str:
    path = path or next(p for p in (ROOT / "config" / "resume.md", ROOT / "config" / "resume.example.md") if p.exists())
    return path.read_text(encoding="utf-8")


def cache_key(lead: dict[str, Any], resume_text: str, profile: dict[str, Any]) -> str:
    desc = hashlib.sha1(clean_description(lead.get("description")).encode("utf-8")).hexdigest()
    cand = hashlib.sha1((resume_text + json.dumps(profile.get("grader") or {}, sort_keys=True)).encode("utf-8")).hexdigest()[:12]
    return f"{lead.get('lead_id', '')}|{desc}|{PROMPT_VERSION}|{cand}"


def load_leads(company: str | None = None, *, registry: bool = False) -> list[dict[str, Any]]:
    """Fresh leads by default. registry=True grades every lead in the registry,
    stale ones included, which is how the grader is evaluated on a quiet board."""
    full: dict[str, Any] = {}
    if POLLER_LEADS_PATH.exists():
        full = json.loads(POLLER_LEADS_PATH.read_text(encoding="utf-8")).get("leads", {})
    if registry:
        fresh = [{**lead, "lead_id": lead_id} for lead_id, lead in full.items()]
    else:
        fresh = json.loads(FRESH_LEADS_PATH.read_text(encoding="utf-8")).get("fresh_leads", [])
    leads = []
    for item in fresh:
        if company and company.lower() not in str(item.get("company", "")).lower():
            continue
        # The fresh view only keeps a 1400-character excerpt, which can cut off the
        # requirements. Grading needs the full registry text or nothing.
        description = (full.get(item.get("lead_id"), {}) or {}).get("description") or ""
        leads.append({**item, "description": description, "description_missing": not description})
    return leads


def grade_all(leads: list[dict[str, Any]], resume_text: str, profile: dict[str, Any],
              cache_path: Path = CACHE_PATH) -> list[dict[str, Any]]:
    cache: dict[str, Any] = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    results = []
    for lead in leads:
        key = cache_key(lead, resume_text, profile)
        if key in cache:
            results.append(cache[key])
            continue
        result = grade_lead(lead, resume_text, profile)
        if result["grade"] in JUDGE_GRADES:
            cache[key] = result
            atomic_write_json(cache_path, cache)
        results.append(result)
    results.sort(key=lambda r: GRADE_ORDER.index(r["grade"]))
    return results


def render_markdown(results: list[dict[str, Any]]) -> str:
    lines = ["# Graded leads", "", f"{len(results)} leads, best grade first.", ""]
    for grade in GRADE_ORDER:
        group = [r for r in results if r["grade"] == grade]
        if not group:
            continue
        lines += [f"## {grade} ({len(group)})", ""]
        for r in group:
            lines.append(f"- {r['company']}: [{r['title']}]({r['url']}) ({r['method']})")
            lines.append(f"  - {r['reason']}")
            if r["blocking_gaps"]:
                lines.append(f"  - Gaps: {'; '.join(r['blocking_gaps'])}")
            if r["evidence_rejected"]:
                lines.append(f"  - Evidence rejected: {r['evidence_rejected']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade fresh leads against a resume with an LLM.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--company", default=None)
    parser.add_argument("--profile", type=Path, default=None)
    parser.add_argument("--resume", type=Path, default=None)
    parser.add_argument("--registry", action="store_true",
                        help="grade every lead in runtime/poller_leads.json, not only fresh ones")
    args = parser.parse_args(argv)
    try:
        require_config()
    except GraderError as exc:
        print(f"llm_grader: {exc}", file=sys.stderr)
        return 2
    profile, resume = load_profile(args.profile), load_resume(args.resume)
    leads = load_leads(args.company, registry=args.registry)
    if args.limit is not None:
        leads = leads[: args.limit]
    results = grade_all(leads, resume, profile)
    OUT_MD.parent.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text(render_markdown(results), encoding="utf-8")
    atomic_write_json(OUT_JSON, results)
    counts = {g: sum(1 for r in results if r["grade"] == g) for g in GRADE_ORDER}
    print(f"llm_grader: graded {len(results)} leads {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
