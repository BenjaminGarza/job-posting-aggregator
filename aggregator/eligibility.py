"""Eligibility and level gating for job leads.

This runs before scoring is trusted. Scoring answers "how well does this fit";
eligibility answers "should this role enter the lead queue at all."
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
_LOCAL_CONFIG_PATH = CONFIG_DIR / "eligibility.yaml"
_EXAMPLE_CONFIG_PATH = CONFIG_DIR / "eligibility.example.yaml"
# Personal config wins when present; the checked-in example is the fallback.
SKILLS_PATH = _LOCAL_CONFIG_PATH if _LOCAL_CONFIG_PATH.exists() else _EXAMPLE_CONFIG_PATH

ALLOW = "ALLOW"
REVIEW = "REVIEW"
FILTER = "FILTER"
DEFAULT_HOME_STATE = ""


def get_home_state(scoring_config: dict | None = None, default: str = DEFAULT_HOME_STATE) -> str:
    """Return the home state from scoring config, falling back to default."""
    if scoring_config and "eligibility" in scoring_config:
        return scoring_config["eligibility"].get("home_state", default)
    return default


def _home_region_regex(config: dict[str, Any]) -> re.Pattern[str] | None:
    """Regex over config["home_region_terms"] (state, metro and city names), or None."""
    terms = [_normalize(str(t)) for t in config.get("home_region_terms", [])]
    terms = [t for t in terms if t]
    if not terms:
        return None
    alternation = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternation})\b")


def _in_home_region(text: str, config: dict[str, Any]) -> bool:
    pattern = _home_region_regex(config)
    return bool(pattern and pattern.search(text))


@dataclass
class EligibilityResult:
    decision: str = ALLOW
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


def load_eligibility_config(path: Path = SKILLS_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").lower()).strip()


def _plain_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(str(text or "")))).strip()


def _append(result: EligibilityResult, decision: str, flag: str, reason: str) -> None:
    if flag not in result.flags:
        result.flags.append(flag)
    if reason not in result.reasons:
        result.reasons.append(reason)
    if decision == FILTER:
        result.decision = FILTER
    elif result.decision != FILTER and decision == REVIEW:
        result.decision = REVIEW


def _flag(result: EligibilityResult, flag: str, reason: str) -> None:
    """Record a non-blocking signal for scoring/reporting."""
    if flag not in result.flags:
        result.flags.append(flag)
    if reason not in result.reasons:
        result.reasons.append(reason)


_DEGREE_HARD_REQUIRE_PATTERNS = [
    r"bachelor'?s?\s+degree\b[^.;]{0,60}?\b(?:is\s+)?required\b",
    r"\bbs\s*/\s*ba\b.{0,30}\brequired\b",
    r"\bba\s*/\s*bs\b.{0,30}\brequired\b",
    r"\bb\.?s\.?\s+(?:in\s+)?[a-z &/-]{2,40}?\b(?:is\s+)?required\b",
    r"\bmust\s+have\s+a\s+bachelor",
    r"\bmust\s+hold\s+a\s+bachelor",
    r"\brequires\s+a\s+bachelor",
    r"\bminimum\s+of\s+a\s+bachelor",
    r"\bfour[-\s]?year\s+degree\b.{0,30}\b(?:is\s+)?required\b",
    r"\bundergraduate\s+degree\b.{0,30}\b(?:is\s+)?required\b",
    r"\bdegree\s+in\s+[a-z &/-]{2,40}?\s+(?:or\s+(?:a\s+)?related\s+field\s+)?(?:is\s+)?required\b",
    r"\bbachelor[^\sa-z]{0,3}s?\s+degree\s+or\s+higher\b",
]

# Requirement-list shape: a requirements-style heading followed shortly by a
# bachelor's degree line with no "required" keyword ("What You Bring Bachelor's
# degree in Electrical Engineering", "About You: Bachelor's degree or higher in
# ..."). Applied to tag-stripped text. Alternatives inside the line ("OR 2+ years
# of relevant experience", "or equivalent") and preferred/plus wording are skipped.
_DEGREE_HEADING_LIST_PATTERN = re.compile(
    r"(?<!preferred )(?<!desired )(?<!bonus )(?<!nice to have )"
    r"\b(?:what (?:you|your) bring|about you|who you are|you have|you bring|you'll bring"
    r"|(?:minimum|basic|required)\s+qualifications|requirements|qualifications"
    r"|knowledge,?\s+skills,?\s*(?:and|&)\s+abilities|education(?:\s+required)?\s*:)(?:\b|(?<=:))"
    r"[^.]{0,40}?\bbachelor[^\sa-z]{0,3}s?\s+degree\b[^.;\n]{0,160}"
)
_DEGREE_ALTERNATIVE_PATTERN = re.compile(
    r"\bor\s+(?:equivalent|a\s+combination|(?:relevant|related|comparable)\s+(?:work\s+)?experience|\d+\+?\s*(?:years|yrs)|coding|boot\s?camp|in\s+lieu)"
    r"|\bpreferred\b|\bplus\b|\bnice to have\b|\boptional\b|\bdesired\b",
    re.IGNORECASE,
)


def check_degree_gate(description: str, skills: dict[str, Any]) -> tuple[bool, str]:
    if not description:
        return False, ""
    desc_lower = _normalize(description)
    gates = skills.get("degree_gate_phrases", {})
    for phrase in gates.get("equivalency_ok", []):
        if _normalize(phrase) in desc_lower:
            return False, f"degree equivalency found: '{phrase}'"
    for pattern in _DEGREE_HARD_REQUIRE_PATTERNS:
        match = re.search(pattern, desc_lower)
        if match:
            context = match.group(0)
            if re.search(r"preferred|equivalent|plus\b|optional|nice to have", context):
                continue
            return True, f"hard bachelor's gate: '{context}'"
    for phrase in gates.get("hard_require", []):
        if _normalize(phrase) in desc_lower:
            return True, f"hard bachelor's gate: '{phrase}'"
    plain_lower = _normalize(_plain_text(description))
    list_match = _DEGREE_HEADING_LIST_PATTERN.search(plain_lower)
    if list_match and not _DEGREE_ALTERNATIVE_PATTERN.search(list_match.group(0)):
        return True, f"hard bachelor's gate: '{list_match.group(0)[:120]}'"
    return False, ""


def _matches_any(text: str, patterns: list[str]) -> tuple[bool, str]:
    for pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True, pattern
    return False, ""


def _matched_patterns(text: str, patterns: list[str]) -> list[str]:
    return [pattern for pattern in patterns if re.search(pattern, text, re.IGNORECASE)]


def _apply_structural_filter_rules(
    result: EligibilityResult,
    title_n: str,
    combined: str,
    config: dict[str, Any],
) -> None:
    """Apply multi-signal filters for role shapes that titles alone miss."""
    for rule in config.get("structural_filter_rules", []):
        flag = str(rule.get("flag") or "").strip()
        if not flag:
            continue
        title_patterns = [str(p) for p in rule.get("title_patterns", [])]
        body_patterns = [str(p) for p in rule.get("body_patterns", [])]
        min_body_hits = int(rule.get("min_body_hits", 1))
        title_hits = _matched_patterns(title_n, title_patterns) if title_patterns else []
        if title_patterns and not title_hits:
            continue
        body_hits = _matched_patterns(combined, body_patterns)
        if len(body_hits) < min_body_hits:
            continue
        name = str(rule.get("name") or flag)
        title_reason = title_hits[0] if title_hits else "any title"
        body_reason = ", ".join(body_hits[:3])
        _append(result, FILTER, flag, f"{name}: title {title_reason}; body {body_reason}")


def _contains_phrase(text: str, phrase: str) -> bool:
    text_n = _normalize(text)
    phrase_n = _normalize(phrase)
    if not text_n or not phrase_n:
        return False
    if phrase_n == "mexico":
        return re.search(r"(?<!new )\bmexico\b", text_n) is not None
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase_n)}(?![a-z0-9])", text_n) is not None


def _context_has_us_option(context: str, term: str) -> bool:
    us = r"(?<![a-z0-9])(?:u\.s\.?|us|usa|united states(?: of america)?)(?![a-z0-9])"
    term_n = _normalize(term)
    term_pattern = r"(?<!new )\bmexico\b" if term_n == "mexico" else rf"(?<![a-z0-9]){re.escape(term_n)}(?![a-z0-9])"
    return bool(
        re.search(rf"{us}.{{0,80}}(?:and|or|,|/).{{0,80}}{term_pattern}", context)
        or re.search(rf"{term_pattern}.{{0,80}}(?:and|or|,|/).{{0,80}}{us}", context)
    )


def _foreign_location_signal(title: str, description: str, location: str, config: dict[str, Any]) -> tuple[str, str]:
    terms = [str(t) for t in config.get("non_us_location_terms", [])]
    for source, text in (("title", title), ("location", location)):
        for term in terms:
            if _contains_phrase(text, term):
                return term, source

    desc_n = _normalize(description)
    markers = [_normalize(str(m)) for m in config.get("non_us_description_context_markers", [])]
    for term in terms:
        term_n = _normalize(term)
        if not term_n:
            continue
        pattern = r"(?<!new )\bmexico\b" if term_n == "mexico" else rf"(?<![a-z0-9]){re.escape(term_n)}(?![a-z0-9])"
        for match in re.finditer(pattern, desc_n):
            context = desc_n[max(0, match.start() - 80):min(len(desc_n), match.end() + 80)]
            if _context_has_us_option(context, term):
                continue
            if any(marker in context for marker in markers):
                return term, "description"
    return "", ""


def _approved_international_location_signal(
    title: str,
    description: str,
    location: str,
    config: dict[str, Any],
) -> tuple[str, str]:
    terms = [str(t) for t in config.get("approved_international_location_terms", [])]
    for source, text in (("title", title), ("location", location)):
        for term in terms:
            if _contains_phrase(text, term):
                return term, source

    desc_n = _normalize(description)
    markers = [_normalize(str(m)) for m in config.get("non_us_description_context_markers", [])]
    for term in terms:
        term_n = _normalize(term)
        if not term_n:
            continue
        pattern = rf"(?<![a-z0-9]){re.escape(term_n)}(?![a-z0-9])"
        for match in re.finditer(pattern, desc_n):
            context = desc_n[max(0, match.start() - 80):min(len(desc_n), match.end() + 80)]
            if _context_has_us_option(context, term):
                continue
            if any(marker in context for marker in markers):
                return term, "description"
    return "", ""


# Description-level phrasing that ties eligibility, residency, or work
# authorization to a specific non-US country. Deliberately narrower than a
# bare country mention: the approved-market signal is location-field-only to
# avoid false positives from broad description matching, so this check
# requires explicit requirement phrasing rather than reintroducing that
# broad match. {country} is
# substituted with a word-bounded regex fragment for one country term.
_COUNTRY_RESTRICTION_PHRASE_TEMPLATES = [
    r"must\s+(?:be\s+|be\s+currently\s+)?(?:located|based|resid(?:e|ing)|liv(?:e|ing))\s+in\s+{country}\b",
    r"open\s+to\s+(?:candidates|applicants)\s+(?:based|located)\s+in\s+{country}\b",
    r"only\s+(?:open|available)\s+to\s+(?:candidates|residents|applicants)\s+(?:in|of|from)\s+{country}\b",
    r"{country}\s+work\s+(?:authorization|permit)\s+(?:is\s+)?required",
    r"work\s+authorization\s+in\s+{country}\s+(?:is\s+)?required",
    r"residency\s+in\s+{country}\s+(?:is\s+)?required",
    r"(?:must\s+be\s+)?eligible\s+to\s+work\s+in\s+{country}\s+(?:is\s+)?required",
    r"required\s+to\s+be\s+eligible\s+to\s+work\s+in\s+{country}\b",
]


def _description_country_restriction_signal(description: str, config: dict[str, Any]) -> tuple[str, str]:
    """Detect description text that explicitly restricts eligibility to one non-US country.

    Unlike _foreign_location_signal (which flags a bare country mention near a
    location-context marker), this requires requirement phrasing tying
    eligibility/residency/work authorization to the country. Skips the match
    when a US option appears nearby (e.g. "must be located in Canada or the
    United States"), so multi-country phrasing stays ALLOW.
    """
    countries = [str(c) for c in config.get("country_restriction_countries", [])]
    if not countries:
        return "", ""
    desc_n = _normalize(description)
    if not desc_n:
        return "", ""

    for country in countries:
        country_n = _normalize(country)
        if not country_n:
            continue
        country_pattern = (
            r"(?<!new )\bmexico\b" if country_n == "mexico" else rf"(?<![a-z0-9]){re.escape(country_n)}(?![a-z0-9])"
        )
        for template in _COUNTRY_RESTRICTION_PHRASE_TEMPLATES:
            pattern = template.format(country=country_pattern)
            for match in re.finditer(pattern, desc_n, re.IGNORECASE):
                start = max(0, match.start() - 80)
                end = min(len(desc_n), match.end() + 80)
                context = desc_n[start:end]
                if _context_has_us_option(context, country):
                    continue
                return country, match.group(0)
    return "", ""


def _location_has_us_signal(location: str, config: dict[str, Any]) -> bool:
    text = _normalize(location)
    if not text:
        return False
    if re.search(r"\b(?:u\.s\.?|us|usa|united states|north america|americas|namer)\b", text):
        return True
    if _in_home_region(text, config):
        return True
    for state in config.get("state_residency_review_states", []):
        if _contains_phrase(text, str(state)):
            return True
    # State codes are ambiguous as bare words ("in", "ca", "or", "me" are English
    # words or country codes: "Remote in Canada", "Toronto, ON; CA"). Count a code
    # only in an uppercase city/state pairing ("Indianapolis, IN", "Remote - CA")
    # or when the whole location is the code. Matched against the original casing.
    raw = html.unescape(str(location or "")).strip()
    states = "|".join(sorted((a.upper() for a in US_STATE_ABBREVIATIONS), key=len, reverse=True))
    if re.fullmatch(rf"(?:{states})", raw):
        return True
    cased = raw if not raw.islower() else raw.upper()
    pair = re.compile(
        rf"[,\-/(]\s*({states})\b(?=\s*(?:$|[,;)/|(\-]|\d|(?:REMOTE|HYBRID|ONSITE|ON-SITE|US|USA)\b))"
    )
    canadian = re.search(r"[A-Za-z]\s*,\s*(?:ON|QC|BC|AB|MB|NB|NS|NL|PE|SK)\b(?![\s-]*SITE)", cased)
    for match in pair.finditer(cased):
        if match.group(1) == "CA" and canadian:
            continue
        return True
    return False


def _approved_international_only_location_signal(location: str, config: dict[str, Any]) -> tuple[str, str]:
    if _location_has_us_signal(location, config):
        return "", ""
    terms = [str(t) for t in config.get("approved_international_location_terms", [])]
    for term in terms:
        if _contains_phrase(location, term):
            return term, "location"
    return "", ""


_ISO639_PATH = Path(__file__).parent / "iso639_languages.json"
_LANGUAGE_NAMES: dict[str, str] | None = None
# Spoken languages come from config: `spoken_languages` have no effect and
# `partial_languages` flag for the grader. Anything else required filters.
_LANGUAGE_PREFERRED_CONTEXT = re.compile(
    r"(?:a\s+)?plus\b|preferred|nice to have|bonus|ideal|optional|desirable|beneficial|advantage|asset"
)
# Section headings. A language listed under "Preferred Qualifications" is
# preferred even when the heading is far from the word (e.g. "Preferred
# Qualifications ... French language skills").
_PREFERRED_SECTION = re.compile(
    r"\b(?:preferred|desired|bonus|additional|nice[- ]to[- ]have)\s+(?:qualifications|skills|experience|requirements|points)\b"
    r"|\bnice to haves?\b|\bbonus points\b|\bpluses\b"
)
_REQUIRED_SECTION = re.compile(
    r"\b(?:required|minimum|basic|must[- ]have)\s+(?:qualifications|skills|experience|requirements)\b"
    r"|\brequirements\b|\bwhat you(?:'ll| will)? need\b|\bwho you are\b|\bwhat we(?:'re| are)? looking for\b"
    r"|\bresponsibilities\b|\bwhat you(?:'ll| will)? do\b"
)
_SECTION_LOOKBACK = 1500


def _in_preferred_section(text_n: str, pos: int) -> bool:
    """True when the nearest section heading before pos is a preferred heading."""
    before = text_n[max(0, pos - _SECTION_LOOKBACK):pos]
    last_pref = max((m.end() for m in _PREFERRED_SECTION.finditer(before)), default=-1)
    last_req = max(
        (
            m.end() for m in _REQUIRED_SECTION.finditer(before)
            # "Preferred requirements" is a preferred heading, not a required one.
            if not _PREFERRED_SECTION.search(before[max(0, m.start() - 14):m.end()])
        ),
        default=-1,
    )
    return last_pref > last_req


def _language_names() -> dict[str, str]:
    """Lowercase language name -> ISO code, from the bundled ISO 639 data file."""
    global _LANGUAGE_NAMES
    if _LANGUAGE_NAMES is None:
        with _ISO639_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        names = dict(data.get("names", {}))
        names.update(data.get("aliases", {}))
        _LANGUAGE_NAMES = names
    return _LANGUAGE_NAMES


_LANGUAGE_TRIGGER = (
    r"(?:fluent|fluency|(?<![-\w])native|proficient|proficiency|bilingual|multilingual|conversational"
    r"|business[-\s]level|written\s+and\s+spoken|spoken\s+and\s+written|speak(?:s)?\b|speaking)"
)


def language_requirements(text: str) -> list[tuple[str, bool]]:
    """Return (language, preferred_only) for each language named in a requirement phrase.

    A word counts only when it is an ISO 639 language name AND sits in a
    requirement phrase: after fluent/fluency/native/proficient/bilingual/
    business-level/speak, before "-speaking"/"speaker", or before
    required/fluency/proficiency/preferred/plus. "fluent in SQL" and "speak to customers"
    name no language, so they never match. Preferred/plus wording marks the
    mention preferred_only; the caller flags it but does not filter.
    """
    names = _language_names()
    text_n = _normalize(_plain_text(text))
    if not text_n:
        return []
    lang_alt = "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True))
    found: dict[str, bool] = {}

    def record(language: str, start: int, end: int) -> None:
        context = text_n[max(0, start - 40):min(len(text_n), end + 40)]
        preferred = bool(_LANGUAGE_PREFERRED_CONTEXT.search(context)) or _in_preferred_section(text_n, start)
        found[language] = found.get(language, True) and preferred

    word = rf"(?<![a-z0-9])({lang_alt})(?![a-z0-9])"
    for m in re.finditer(rf"{_LANGUAGE_TRIGGER}([^.;\n]{{0,40}})", text_n):
        window = m.group(1)
        for lm in re.finditer(word, window):
            record(lm.group(1), m.start(), m.end())
    for m in re.finditer(rf"{word}[-\s]+(?:speaking|speakers?|bilingual)\b", text_n):
        record(m.group(1), m.start(), m.end())
    for m in re.finditer(
        rf"{word}\s+(?:language\s+)?(?:fluency|proficiency|required|is\s+required|a\s+must|skills?|(?:is\s+)?(?:preferred|desired|an?\s+(?:plus|bonus|asset)))\b", text_n
    ):
        record(m.group(1), m.start(), m.end())
    return sorted(found.items())


def spoken_languages(config: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Return (fully spoken, partially spoken) lowercase language names from config."""
    full = {_normalize(str(x)) for x in config.get("spoken_languages", ["english"])}
    partial = {_normalize(str(x)) for x in config.get("partial_languages", [])}
    return full, partial


def _language_market_signal(text: str, config: dict[str, Any]) -> str:
    """Return the first required non-allowed language, or "" (allowlist gate)."""
    for language, preferred_only in language_requirements(text):
        full, partial = spoken_languages(config)
        if language in full or language in partial or preferred_only:
            continue
        return language
    return ""


def _state_residency_signal(location: str, description: str, config: dict[str, Any], home_state: str = DEFAULT_HOME_STATE) -> str:
    text_n = _normalize(f"{location} {description}")
    if "remote" not in text_n:
        return ""
    for state in config.get("state_residency_review_states", []):
        state_n = _normalize(str(state))
        if not state_n or state_n == home_state:
            continue
        patterns = [
            rf"\bremote\s*(?:-|,|\(|/)\s*{re.escape(state_n)}\b",
            rf"\bremote\s+in\s+{re.escape(state_n)}\b",
            rf"\bmust\s+be\s+(?:located|based|resident)\s+in\s+{re.escape(state_n)}\b",
            rf"\b(?:residents?|candidates)\s+(?:of|in)\s+{re.escape(state_n)}\b",
        ]
        if any(re.search(pattern, text_n) for pattern in patterns):
            return str(state)
    return ""


def _public_safety_customer_site_signal(title: str, description: str, location: str) -> tuple[bool, str]:
    """Detect roles embedded at sheriff/police/public-safety customer sites."""
    text = _normalize(_plain_text(f"{title} {location} {description}"))
    if not text:
        return False, ""

    agency_patterns = [
        r"\bsheriff(?:'s)?\s+office\b",
        r"\bcounty\s+sheriff\b",
        r"\bpolice\s+department\b",
        r"\blaw\s+enforcement\s+agenc(?:y|ies)\b",
        r"\bpublic\s+safety\s+agenc(?:y|ies)\b",
    ]
    site_patterns = [
        r"\bcommut\w+\b",
        r"\bdaily\s+basis\b",
        r"\bon[-\s]?site\b",
        r"\b5\s+days\s+per\s+week\b",
        r"\bfive\s+days\s+per\s+week\b",
        r"\bembedded\s+(?:inside|within)\b",
        r"\bdirectly\s+within\b",
        r"\bcustomer\s+agency\b",
        r"\bassigned\s+agenc(?:y|ies)\b",
        r"\bwork\s+onsite\b",
        r"\bprovide\s+onsite\s+support\b",
        r"\b(?:resid\w*|live)\s+within\s+\w+\s+(?:hour|hours|mile|miles)\s+of\b",
    ]
    agency_hit = next((pattern for pattern in agency_patterns if re.search(pattern, text, re.IGNORECASE)), "")
    site_hit = next((pattern for pattern in site_patterns if re.search(pattern, text, re.IGNORECASE)), "")
    if agency_hit and site_hit:
        return True, f"public-safety customer-site signal: {agency_hit}; {site_hit}"
    return False, ""


def _normalize_dashes(text: str) -> str:
    return (
        str(text)
        .replace("\u2010", "-")
        .replace("\u2011", "-")
        .replace("\u2012", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2212", "-")
        .replace("\u00e2\u20ac\u201c", "-")
        .replace("\u00e2\u20ac\u201d", "-")
    )


US_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "dc", "de", "fl", "ga", "hi", "id", "il", "in", "ia", "ks", "ky",
    "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc",
    "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv", "wi",
    "wy",
}


_HOURLY_AFTER = re.compile(
    r"^(?:\.\d+)?(?:\s*k)?\s*(?:(?:-|to)\s*\$?\s*\d+(?:\.\d+)?\s*)?(?:/\s*h|per\s+h|an\s+hour|a\s+hour|hourly|hr\b|hour\b)",
    re.IGNORECASE,
)


def parse_annual_comp_range(text: str) -> tuple[int | None, int | None]:
    """Return lowest and highest annual comp numbers found, ignoring hourly rates."""
    if not text:
        return None, None
    normalized = _normalize_dashes(_plain_text(text))
    amounts: list[int] = []

    def is_comp_context(start: int, end: int) -> bool:
        context = normalized[max(0, start - 80):min(len(normalized), end + 80)].lower()
        if re.search(r"/\s*h|per\s+hour|an\s+hour|hourly|/hr", context):
            return False
        if re.search(r"life insurance|disability insurance|coverage amount|insured amount", context):
            return False
        return bool(
            re.search(
                r"salary|compensation|base pay|base salary|pay range|annual|annually|ote|total rewards",
                context,
            )
        )

    def parse_amount(raw: str, suffix: str = "") -> int | None:
        compact = raw.replace(",", "").strip()
        if not compact.isdigit():
            return None
        value = int(compact)
        if suffix.lower() == "k":
            value *= 1000
        if value < 30000:
            return None
        return value

    range_pattern = re.compile(
        r"\$\s*(\d{2,3}(?:,\d{3})?)(k)?\s*(?:-|to)\s*\$?\s*(\d{2,3}(?:,\d{3})?)(k)?",
        re.IGNORECASE,
    )
    def hourly_or_cents_after(end: int) -> bool:
        # Per-hour units (or a decimal amount) right after the number mean this
        # is not an annual figure, whatever else appears nearby.
        return bool(_HOURLY_AFTER.match(normalized[end:end + 30]))

    for match in range_pattern.finditer(normalized):
        if not is_comp_context(match.start(), match.end()) or hourly_or_cents_after(match.end()):
            continue
        low_suffix = match.group(2) or match.group(4) or ""
        high_suffix = match.group(4) or match.group(2) or ""
        low_amount = parse_amount(match.group(1), low_suffix)
        high_amount = parse_amount(match.group(3), high_suffix)
        if low_amount:
            amounts.append(low_amount)
        if high_amount:
            amounts.append(high_amount)

    single_pattern = re.compile(r"\$\s*(\d{2,3}(?:,\d{3})?)(k)?(?!\s*[a-z])(?!\.\d)", re.IGNORECASE)
    for match in single_pattern.finditer(normalized):
        if not is_comp_context(match.start(), match.end()) or hourly_or_cents_after(match.end()):
            continue
        amount = parse_amount(match.group(1), match.group(2) or "")
        if amount:
            amounts.append(amount)

    return (min(amounts), max(amounts)) if amounts else (None, None)


def parse_hourly_comp_range(text: str) -> tuple[float | None, float | None]:
    """Return lowest and highest hourly compensation found."""
    if not text:
        return None, None
    normalized = _normalize_dashes(_plain_text(text))
    amounts: list[tuple[float, float]] = []
    patterns = [
        re.compile(
            r"\$\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:-|to)\s*\$?\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:/\s*h|/\s*hr|per\s+hour|hourly|an\s+hour|\bHour\b)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:pay rate range|cash compensation range|base compensation range|hiring range)[\s\S]{0,120}?\$\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:-|to)\s*\$?\s*(\d{1,3}(?:\.\d{1,2})?)",
            re.IGNORECASE,
        ),
    ]
    for pattern in patterns:
        for match in pattern.finditer(normalized):
            low = float(match.group(1))
            high = float(match.group(2))
            if 10 <= low <= 200 and 10 <= high <= 250:
                amounts.append((low, high))
    if not amounts:
        return None, None
    return min(item[0] for item in amounts), max(item[1] for item in amounts)


def parse_annual_comp_floor(text: str) -> int | None:
    """Return the lowest annual salary number found, ignoring hourly rates."""
    floor, _ = parse_annual_comp_range(text)
    return floor


def _annualized_hourly_range(description: str) -> tuple[int | None, int | None]:
    low, high = parse_hourly_comp_range(description)
    if low is None or high is None:
        return None, None
    return round(low * 2080), round(high * 2080)


def _remote_home_compatible(title: str, location: str, config: dict[str, Any]) -> bool:
    text = _normalize(f"{title} {location}")
    if _in_home_region(text, config):
        return True
    has_remote = bool(re.search(r"\bremote\b", text))
    has_us_scope = bool(re.search(r"\b(?:u\.s\.?|us|usa|united states|north america|americas)\b", text))
    has_presence_marker = bool(re.search(r"\b(?:hybrid|onsite|on-site|office|commut)\b", text))
    foreign_term, _ = _foreign_location_signal(title, "", location, config)
    international_term, _ = _approved_international_location_signal(title, "", location, config)
    if has_remote and not has_presence_marker and not foreign_term and not international_term:
        return True
    if has_us_scope and not has_presence_marker and not foreign_term and not international_term:
        return True
    return False


def _non_home_location_specific(title: str, location: str, description: str, config: dict[str, Any]) -> bool:
    if _remote_home_compatible(title, location, config):
        return False
    if _foreign_location_signal(title, description, location, config)[0]:
        return True
    if _approved_international_location_signal(title, description, location, config)[0]:
        return True
    text = _normalize(f"{title} {location}")
    if re.search(r"\b(?:hybrid|onsite|on-site|office|commut)\b", text):
        return True
    compatible_states = {_normalize(str(s)) for s in config.get("home_compatible_states", [])}
    compatible_abbreviations = {str(a).lower() for a in config.get("home_compatible_state_abbreviations", [])}
    state_names = [
        str(state)
        for state in config.get("state_residency_review_states", [])
        if _normalize(str(state)) not in compatible_states
    ]
    for state in state_names:
        if _contains_phrase(text, state):
            return True
    for abbr in US_STATE_ABBREVIATIONS - compatible_abbreviations:
        if re.search(rf"\b{re.escape(abbr)}\b", text):
            return True
    return False


_YEARS_TIE_AFTER = re.compile(
    r"^\s*[\u2019']?s?\s*(?:of\s+)?(?:[a-z-]+\s+){0,5}?(?:experience|exp\b|background|expertise)"
    r"|^\s*(?:of\s+)?(?:[a-z-]+\s+){0,3}?(?:support|helpdesk|help desk)\b"
    r"|^\s*(?:in|working|as)\s+(?!business\b)"
)
_YEARS_HISTORY_AFTER = re.compile(
    r"^\s*(?:of\s+)?(?:[a-z-]+\s+){0,2}?(?:history|legacy|service(?!\s+desk)|serving|innovation|excellence|tradition|heritage|in business|and counting)"
    r"|^\s*(?:in business|old\b|ago\b)"
    r"|^[\s-]*year\s+history"
)
_YEARS_REQUIRED_WORDS = re.compile(
    r"required|requirements?|minimum|must|need|you have|you bring|who you are|about you|what you.?ll bring|what you bring|qualification|experience\s*[-:]"
)


_SENIOR_TITLE_PATTERNS = (r"\bsenior\b", r"\bsr\.?\b")


def required_experience_years(description: str) -> int | None:
    """Return the highest hard/likely-required years signal in the JD.

    Only years phrases tied to experience count. Company-age and firm-history
    boilerplate ("over 175 years", "20+ years of serving clients") is ignored,
    and ranges ("3-5 years") count their LOWER bound.
    """
    if not description:
        return None
    text = _normalize(_plain_text(description))
    years: list[int] = []

    def add_year_if_required(year: int, match_start: int, match_end: int) -> None:
        if year > 40:
            return
        context = text[max(0, match_start - 80):min(len(text), match_end + 80)]
        after = text[match_end:match_end + 60]
        before = text[max(0, match_start - 80):match_start]
        sentence_before = re.split(r"[.!?]\s", before)[-1]
        tied = bool(_YEARS_TIE_AFTER.match(after))
        if _YEARS_HISTORY_AFTER.match(after):
            return
        if re.search(r"company|founded|in business|combined team|team has|we have been", context):
            return
        if re.search(r"\b(?:over|for|nearly|almost|approximately|about)\s+$", before) and not tied:
            return
        if re.search(r"\b(?:we|our|us|since|firm|history|legacy)\b", sentence_before) and not re.search(
            r"\b(?:you|candidate|applicant|required|requirements?|minimum|must)\b", sentence_before
        ):
            return
        if re.search(r"preferred|nice to have|bonus|ideally|plus\b", context):
            return
        if tied or _YEARS_REQUIRED_WORDS.search(context):
            years.append(year)

    range_spans: list[tuple[int, int]] = []
    for match in re.finditer(r"(\d{1,2})\s*(?:[-/]|to)\s*(\d{1,2})\+?\s*(?:years|yrs)\b", text):
        range_spans.append(match.span())
        add_year_if_required(min(int(match.group(1)), int(match.group(2))), match.start(), match.end())

    for match in re.finditer(r"(\d{1,3})\s*\+?\s*(?:years|yrs)\b", text):
        if any(start <= match.start() < end for start, end in range_spans):
            continue
        add_year_if_required(int(match.group(1)), match.start(), match.end())
    return max(years) if years else None


def classify_eligibility(
    title: str,
    description: str = "",
    location: str = "",
    skills: dict[str, Any] | None = None,
    scoring_config: dict | None = None,
) -> EligibilityResult:
    skills = skills or load_eligibility_config()
    config = skills.get("eligibility_gate", {})
    title_n = _normalize(title)
    description_n = _normalize(description)
    combined = _normalize(f"{title} {description} {location}")
    result = EligibilityResult()

    foreign_term, foreign_source = _foreign_location_signal(title, description, location, config)
    if foreign_term:
        _append(result, FILTER, "non_us_location", f"non-US location signal '{foreign_term}' in {foreign_source}")

    restriction_country, restriction_phrase = _description_country_restriction_signal(description, config)
    if restriction_country:
        _append(
            result,
            FILTER,
            "non_us_country_restriction",
            f"description requires eligibility/residency in {restriction_country}: '{restriction_phrase}'",
        )

    international_term, international_source = _approved_international_only_location_signal(location, config)
    if international_term and result.decision != FILTER:
        _flag(
            result,
            "international_work_authorization_review",
            f"approved international-only market '{international_term}' in {international_source}; route to work authorization verification",
        )

    # Language allowlist from config: fully spoken languages have no effect,
    # partially spoken languages flag, any other required language filters,
    # preferred/plus other languages flag only.
    full_languages, partial_languages = spoken_languages(config)
    for language, preferred_only in language_requirements(f"{title} {description}"):
        if language in full_languages:
            continue
        if language in partial_languages:
            _flag(result, f"{language}_preferred" if preferred_only else f"{language}_required",
                  f"{language.capitalize()} {'preferred' if preferred_only else 'required'}; candidate has partial {language.capitalize()}, grader weighs")
        elif preferred_only:
            _flag(result, "non_english_language_preferred", f"non-English language preferred: {language}")
        else:
            _append(result, FILTER, "non_target_language_market", f"non-target language market requirement: {language}")

    title_filter_patterns = list(config.get("title_filter_patterns", []))
    matched, pattern = _matches_any(title_n, title_filter_patterns)
    if matched:
        senior_only = str(pattern) in _SENIOR_TITLE_PATTERNS and not _matches_any(
            title_n, [p for p in title_filter_patterns if str(p) not in _SENIOR_TITLE_PATTERNS]
        )[0]
        stated_years = required_experience_years(description) if senior_only else None
        if senior_only and stated_years is not None and stated_years <= 3:
            _append(
                result,
                REVIEW,
                "senior_title_low_requirement",
                f"senior title but stated minimum is {stated_years}+ years; review instead of filtering",
            )
        else:
            _append(result, FILTER, "title_filter", f"title filter pattern matched: {pattern}")

    allow_match, _ = _matches_any(title_n, config.get("title_allow_patterns", []))
    if not allow_match and result.decision != FILTER:
        matched, pattern = _matches_any(title_n, config.get("title_non_target_patterns", []))
        if matched:
            _append(result, FILTER, "non_target_title", f"non-target title pattern matched: {pattern}")

    matched, pattern = _matches_any(title_n, config.get("title_review_patterns", []))
    if matched and str(pattern) in _SENIOR_TITLE_PATTERNS and "senior_title_low_requirement" in result.flags:
        matched = False
    if matched and result.decision != FILTER:
        _append(result, FILTER, "seniority_title", f"seniority title pattern matched: {pattern}")

    matched, pattern = _matches_any(title_n, config.get("title_broad_technical_review_patterns", []))
    if matched and result.decision != FILTER:
        level_filter_pattern = (
            r"\b(?:software engineer|software developer|application developer|developer|programmer"
            r"|full[-\s]?stack|back[-\s]?end|front[-\s]?end|frontend|backend"
            r"|support engineer|technical support engineer|systems? engineer"
            r"|site reliability engineer|sre|qa engineer|data engineer"
            r"|devops engineer|platform engineer|network engineer|cloud engineer)\b"
            r".{0,40}\b(?:iii|iv|v|3|4|5|l[3-9])\b"
        )
        level_allow_pattern = (
            r"\b(?:junior|jr\.?|associate|entry[-\s]?level|new grad(?:uate)?|early career)\b"
            r"|(?:\b(?:software engineer|software developer|application developer|developer|programmer"
            r"|support engineer|technical support engineer|systems? engineer"
            r"|site reliability engineer|sre|qa engineer|data engineer"
            r"|devops engineer|platform engineer|network engineer|cloud engineer)\b"
            r".{0,30}\b(?:i|1)\b(?!\s*i|\d))"
            r"|\ball levels\b"
        )
        if re.search(level_filter_pattern, title_n):
            _append(result, FILTER, "broad_technical_level_too_high", "developer title has level III/L3 or higher marker")
        elif not re.search(level_allow_pattern, title_n):
            _flag(result, "broad_technical_title_review", f"broad technical title pattern matched: {pattern}")

    _apply_structural_filter_rules(result, title_n, combined, config)

    if re.search(r"\bmapping\s+solutions?\s+engineer\b", title_n):
        specialist_signals = re.findall(
            r"\b(?:3d mapping|point clouds?|lidar|ros|open3d|pcl|icp|ndt|geomatics)\b",
            combined,
        )
        if len(set(specialist_signals)) >= 3:
            _append(
                result,
                FILTER,
                "specialist_robotics_mapping",
                "mapping solution engineer requires specialist robotics/3D-mapping background",
            )

    customer_site_blocked, customer_site_reason = _public_safety_customer_site_signal(title, description, location)
    if customer_site_blocked:
        _append(result, FILTER, "public_safety_customer_site", customer_site_reason)

    matched, pattern = _matches_any(title_n, config.get("devrel_review_title_patterns", []))
    if matched and result.decision != FILTER:
        _append(result, FILTER, "devrel_requires_public_portfolio", f"developer-relations title pattern matched: {pattern}")

    comp_floor, comp_ceiling = parse_annual_comp_range(description)
    if comp_floor:
        filter_floor = int(config.get("comp_filter_floor", 150000))
        review_floor = int(config.get("comp_review_floor", 100000))
        if comp_floor >= filter_floor:
            _append(result, FILTER, "comp_seniority_signal", f"annual comp floor ${comp_floor:,} >= ${filter_floor:,}")
        elif comp_floor >= review_floor:
            _flag(result, "comp_review_signal", f"annual comp floor ${comp_floor:,} >= ${review_floor:,}")
    if comp_ceiling:
        high_filter_ceiling = int(config.get("comp_high_filter_ceiling", 250000))
        if comp_ceiling >= high_filter_ceiling and re.search(
            r"\b(?:ote|on-target earnings|commission|variable compensation)\b",
            description_n,
        ):
            _append(
                result,
                FILTER,
                "comp_seniority_signal",
                f"annual OTE/commission ceiling ${comp_ceiling:,} >= ${high_filter_ceiling:,}",
            )

    hourly_annual_floor, hourly_annual_ceiling = _annualized_hourly_range(description)
    low_comp_floor = comp_floor if comp_floor is not None else hourly_annual_floor
    low_comp_ceiling = comp_ceiling if comp_ceiling is not None else hourly_annual_ceiling
    if low_comp_floor is not None and _non_home_location_specific(title, location, description, config):
        relocation_floor = int(config.get("relocation_comp_filter_floor", 60000))
        if low_comp_ceiling is not None and low_comp_ceiling < relocation_floor:
            _append(
                result,
                FILTER,
                "relocation_comp_too_low",
                f"known non-home-region compensation ceiling ${low_comp_ceiling:,} < ${relocation_floor:,}",
            )
        elif low_comp_floor < relocation_floor:
            _append(
                result,
                REVIEW,
                "relocation_comp_floor_low",
                f"known non-home-region compensation floor ${low_comp_floor:,} < ${relocation_floor:,}",
            )

    hourly_floor, hourly_ceiling = parse_hourly_comp_range(description)
    location_n = _normalize(location)
    combined_n = _normalize(f"{title} {description} {location}")
    if hourly_floor is not None and "remote" in location_n and re.search(r"\bcontract(?:or)?\b", combined_n):
        remote_contract_floor = float(config.get("remote_contract_hourly_filter_floor", 18))
        if hourly_ceiling is not None and hourly_ceiling < remote_contract_floor:
            _append(
                result,
                FILTER,
                "remote_contract_comp_too_low",
                f"remote contract hourly ceiling ${hourly_ceiling:g} < ${remote_contract_floor:g}",
            )
        elif hourly_floor < remote_contract_floor:
            _append(
                result,
                REVIEW,
                "remote_contract_comp_floor_low",
                f"remote contract hourly floor ${hourly_floor:g} < ${remote_contract_floor:g}",
            )

    if low_comp_floor is not None and _remote_home_compatible(title, location, config) and _in_home_region(
        location_n, config
    ):
        local_floor = int(config.get("local_comp_filter_floor", 45000))
        if low_comp_ceiling is not None and low_comp_ceiling < local_floor:
            _append(
                result,
                FILTER,
                "local_comp_too_low",
                f"Home-region compensation ceiling ${low_comp_ceiling:,} < ${local_floor:,}",
            )
        elif low_comp_floor < local_floor:
            _append(
                result,
                REVIEW,
                "local_comp_floor_low",
                f"Home-region compensation floor ${low_comp_floor:,} < ${local_floor:,}",
            )

    years = required_experience_years(description)
    if years is not None:
        filter_years = int(config.get("experience_filter_years", 5))
        review_years = int(config.get("experience_review_years", 3))
        if years >= filter_years:
            _append(result, FILTER, "experience_too_high", f"requires {years}+ years experience")
        elif years >= review_years:
            _flag(result, "experience_review", f"requires {years}+ years experience")

    matched_presales_title, presales_title_pattern = _matches_any(title_n, config.get("pre_sales_title_patterns", []))
    matched_presales_body, presales_body_pattern = _matches_any(combined, config.get("pre_sales_body_patterns", []))
    if matched_presales_title and matched_presales_body and result.decision != FILTER:
        _flag(result, "pre_sales_role", f"pre-sales signal matched: title {presales_title_pattern}, body {presales_body_pattern}")

    _solutions_sales_title_patterns = [
        r'\bsolutions?\b',
        r'\bsales\b',
    ]
    _solutions_exempt_pattern = re.compile(
        r"\b(?:associate|junior|jr\.?|support|implementation|onboarding|tse|customer engineer|solutions support)\b",
        re.IGNORECASE,
    )
    matched_solutions_title, _ = _matches_any(title_n, _solutions_sales_title_patterns)
    if matched_solutions_title and not _solutions_exempt_pattern.search(title_n):
        matched_presales_signal, presales_signal_pattern = _matches_any(combined, config.get("pre_sales_signals", []))
        if matched_presales_signal and result.decision != FILTER:
            _flag(result, "pre_sales_role", f"pre-sales signal in a solutions/sales title: body {presales_signal_pattern}")

    state_signal = _state_residency_signal(location, description, config, get_home_state(scoring_config))
    if state_signal and result.decision != FILTER:
        _flag(result, "state_residency_review", f"remote role may require {state_signal} residency")

    degree_gate, degree_reason = check_degree_gate(description, skills)
    if degree_gate:
        _append(result, FILTER, "degree_required", degree_reason)

    if "polygraph" in combined:
        _append(result, FILTER, "polygraph_required", "polygraph requirement detected")

    return result
