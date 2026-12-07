from __future__ import annotations

from dataclasses import dataclass
import re
from pathlib import Path
from typing import Any

import yaml

from ats_adapters import Job


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "filters.yaml"
DEFAULT_GENERIC_LOCATION_TERMS = {"remote", "hybrid", "distributed", "in-office", "office", "flexible"}
US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia",
}
US_STATE_ABBREVIATIONS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}


@dataclass
class FilterResult:
    status: str
    reasons: list[str]
    matched_group: str = ""
    matched_keyword: str = ""
    review_flags: list[str] | None = None


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def normalize(value: str) -> str:
    return re.sub(r"\s+", " ", value.lower()).strip()


def contains_term(text: str, term: str) -> bool:
    text_norm = normalize(text)
    term_norm = normalize(term)
    if not text_norm or not term_norm:
        return False
    if term_norm == "mexico":
        return re.search(r"(?<!new )\bmexico\b", text_norm) is not None
    if re.fullmatch(r"[a-z0-9+/#.-]{1,4}", term_norm):
        return re.search(rf"(?<![a-z0-9]){re.escape(term_norm)}(?![a-z0-9])", text_norm) is not None
    if re.fullmatch(r"[a-z]+", term_norm):
        return re.search(rf"(?<![a-z]){re.escape(term_norm)}(?![a-z])", text_norm) is not None
    return term_norm in text_norm


def find_title_keyword(title: str, config: dict[str, Any]) -> tuple[str, str]:
    for group, keywords in config.get("match_keywords", {}).items():
        for keyword in keywords:
            if contains_term(title, str(keyword)):
                return str(group), str(keyword)
    return "", ""


def _description_keyword_fallback(description: str, config: dict[str, Any]) -> tuple[str, str, int]:
    """Check description for keyword matches when title doesn't match.

    Returns (best_group, best_keyword, total_hit_count). If total_hit_count >= 2,
    the job should pass through as REVIEW instead of SKIP.
    """
    if not description:
        return "", "", 0
    best_group = ""
    best_keyword = ""
    best_group_hits = 0
    total_hits = 0
    for group, keywords in config.get("match_keywords", {}).items():
        group_hits = 0
        first_keyword = ""
        for kw in keywords:
            if contains_term(description, str(kw)):
                group_hits += 1
                if not first_keyword:
                    first_keyword = str(kw)
        total_hits += group_hits
        if group_hits > best_group_hits:
            best_group_hits = group_hits
            best_group = str(group)
            best_keyword = first_keyword
    return best_group, best_keyword, total_hits


def find_terms(text: str, terms: list[Any]) -> list[str]:
    return [str(term) for term in terms if contains_term(text, str(term))]


def generic_location_terms(filters: dict[str, Any]) -> set[str]:
    configured = filters.get("location_generic_include", [])
    terms = configured or sorted(DEFAULT_GENERIC_LOCATION_TERMS)
    return {normalize(str(term)) for term in terms}


def us_state_location_hits(location: str) -> list[str]:
    hits: list[str] = []
    for state in sorted(US_STATE_NAMES):
        if contains_term(location, state):
            hits.append(state)
    for abbreviation in sorted(US_STATE_ABBREVIATIONS):
        if re.search(rf",\s*{re.escape(abbreviation)}(?![A-Za-z0-9])", location):
            hits.append(abbreviation)
    return hits


def target_location_hits(location: str, filters: dict[str, Any]) -> list[str]:
    generic = generic_location_terms(filters)
    hits = [
        hit
        for hit in find_terms(location, filters.get("location_must_include", []))
        if normalize(hit) not in generic
    ]
    seen = {normalize(hit) for hit in hits}
    for hit in us_state_location_hits(location):
        key = normalize(hit)
        if key not in seen:
            hits.append(hit)
            seen.add(key)
    return hits


def location_has_us_signal(location: str, filters: dict[str, Any]) -> bool:
    return bool(target_location_hits(location, filters))


def location_has_concrete_us_signal(location: str, filters: dict[str, Any]) -> bool:
    return bool(target_location_hits(location, filters))


def is_non_geographic_location(location: str, filters: dict[str, Any] | None = None) -> bool:
    loc = normalize(location)
    if not loc:
        return True
    filters = filters or {}
    generic_tokens: set[str] = set()
    for term in generic_location_terms(filters):
        generic_tokens.update(re.findall(r"[a-z0-9]+", term))
    tokens = re.findall(r"[a-z0-9]+", loc)
    return bool(tokens) and all(token in generic_tokens for token in tokens)


def classify_job(job: Job, config: dict[str, Any] | None = None) -> FilterResult:
    config = config or load_config()
    filters = config.get("filters", {})
    reasons: list[str] = []

    group, keyword = find_title_keyword(job.title, config)
    if not keyword:
        desc_group, desc_keyword, desc_count = _description_keyword_fallback(job.description, config)
        if desc_count >= 2:
            group, keyword = desc_group, desc_keyword
            reasons.append(f'title miss, description fallback: {desc_count} keywords matched in description ({desc_group}: "{desc_keyword}")')
        else:
            return FilterResult("SKIP", [f'title did not match configured keywords: "{job.title}"'])
    else:
        reasons.append(f'"{keyword}" in title ({group})')

    level_hits = find_terms(job.title, filters.get("level_exclude", []))
    if level_hits:
        return FilterResult("SKIP", [f"title level exclusion: {', '.join(level_hits)}"], group, keyword)

    title_geo_hits = find_terms(job.title, filters.get("title_geo_exclude", []))
    if title_geo_hits:
        return FilterResult("SKIP", [f"title geo exclusion: {', '.join(title_geo_hits)}"], group, keyword)

    location = job.location or ""
    location_excludes = find_terms(location, filters.get("location_must_exclude", []))
    location_includes = target_location_hits(location, filters)

    if location_excludes:
        return FilterResult("SKIP", [f"location exclusion: {', '.join(location_excludes)} in {location}"], group, keyword)

    if location:
        if location_includes:
            reasons.append(f"location matched: {', '.join(location_includes)}")
        elif is_non_geographic_location(location, filters):
            reasons.append(f"non-geographic location allowed: {location}")
        else:
            return FilterResult("SKIP", [f"location did not match include list: {location}"], group, keyword)
    else:
        reasons.append("no location supplied by ATS")

    review_flags = find_terms(job.description or "", filters.get("description_review_flags", []))
    if review_flags:
        reasons.append(f"description review flag: {', '.join(review_flags)}")
        return FilterResult("REVIEW", reasons, group, keyword, review_flags)

    return FilterResult("MATCH", reasons, group, keyword, [])
