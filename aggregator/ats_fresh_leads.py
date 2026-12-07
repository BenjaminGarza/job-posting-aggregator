"""Fresh lead queue generator.

Writes small disposable views (output/fresh_leads.md and .json) from the full
lead registry in runtime/poller_leads.json. A lead is fresh when it is still
active, ranked above tier 0, not eligibility-filtered, and posted within
STALE_AGE_DAYS. Leads with no parseable timestamp go to a separate review list
instead of being silently dropped or silently trusted.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ats_leads import STALE_AGE_DAYS, parse_iso_datetime, published_age_seconds

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "output"
FRESH_MD_PATH = REPORT_DIR / "fresh_leads.md"
FRESH_JSON_PATH = REPORT_DIR / "fresh_leads.json"


def configure_paths(report_dir: Path | None = None) -> None:
    """Point the output files at another directory (tests, alternate profiles)."""
    global REPORT_DIR, FRESH_MD_PATH, FRESH_JSON_PATH
    if report_dir is not None:
        REPORT_DIR = report_dir
        FRESH_MD_PATH = REPORT_DIR / "fresh_leads.md"
        FRESH_JSON_PATH = REPORT_DIR / "fresh_leads.json"


def age_text(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def markdown_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def description_excerpt(value: Any, limit: int = 1400) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."



def lead_payload(lead_id: str, lead: dict[str, Any], now: datetime) -> dict[str, Any]:
    seconds = published_age_seconds(lead, now)
    return {
        "lead_id": lead_id,
        "company": lead.get("company", ""),
        "title": lead.get("title", ""),
        "location": lead.get("location", ""),
        "url": lead.get("url", ""),
        "ats": lead.get("ats", ""),
        "published_at": lead.get("published_at", ""),
        "age_seconds": seconds,
        "age_text": age_text(seconds),
        "lead_quality": lead.get("lead_quality", 0),
        "fit_score": lead.get("fit_score", 0),
        "freshness_multiplier": lead.get("freshness_multiplier", 1.0),
        "priority_tier": lead.get("priority_tier", 0),
        "eligibility_decision": lead.get("eligibility_decision", "ALLOW"),
        "eligibility_flags": lead.get("eligibility_flags", []),
        "eligibility_reasons": lead.get("eligibility_reasons", []),
        "source_confidence_multiplier": lead.get("source_confidence_multiplier", 1.0),
        "source_confidence_reasons": lead.get("source_confidence_reasons", []),
        "source": lead.get("source", ""),
        "job_type": lead.get("job_type", ""),
        "filter_status": lead.get("filter_status", ""),
        "match_reasons": lead.get("match_reasons", []),
        "notes": lead.get("notes", ""),
        "description_excerpt": description_excerpt(lead.get("description", "")),
    }


def split_fresh_leads(
    leads_data: dict[str, Any],
    *,
    now: datetime | None = None,
    max_age_days: int = STALE_AGE_DAYS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (fresh, needs_timestamp_review), each sorted best-first."""
    now = now or datetime.now(timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=max_age_days)
    fresh: list[dict[str, Any]] = []
    needs_timestamp_review: list[dict[str, Any]] = []

    for lead_id, lead in leads_data.get("leads", {}).items():
        if lead.get("lead_status") != "new" or int(lead.get("priority_tier", 0) or 0) <= 0:
            continue
        if lead.get("eligibility_decision") == "FILTER":
            continue
        published = parse_iso_datetime(str(lead.get("published_at") or ""))
        payload = lead_payload(lead_id, lead, now)
        if published is None:
            needs_timestamp_review.append(payload)
        elif published >= cutoff:
            fresh.append(payload)

    fresh.sort(
        key=lambda item: (
            int(item.get("priority_tier", 99) or 99),
            -float(item.get("lead_quality", 0) or 0),
            item.get("age_seconds") or 0,
        )
    )
    needs_timestamp_review.sort(
        key=lambda item: (
            int(item.get("priority_tier", 99) or 99),
            -float(item.get("lead_quality", 0) or 0),
        )
    )
    return fresh, needs_timestamp_review


def one_line(value: Any, limit: int | None = None) -> str:
    text = markdown_cell(value)
    if limit is not None and len(text) > limit:
        return text[: max(0, limit - 3)].rstrip() + "..."
    return text


def multiplier_text(value: Any, *, show_dash_for_one: bool = False) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if show_dash_for_one and abs(number - 1.0) < 0.001:
        return "-"
    return f"x{number:.2f}".rstrip("0").rstrip(".")


def first_reasons(lead: dict[str, Any], limit: int = 3) -> list[str]:
    reasons: list[str] = []
    for raw in lead.get("match_reasons", []) or []:
        reason = one_line(raw, 120)
        if not reason or reason.lower().startswith("freshness:"):
            continue
        reasons.append(reason)
        if len(reasons) >= limit:
            break
    return reasons


def render_lead_cards(
    leads: list[dict[str, Any]], *, link_prefix: str, include_tier: bool = False
) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    references: list[str] = []
    for idx, lead in enumerate(leads, start=1):
        key = f"{link_prefix}-{idx:02d}"
        score_bits = [
            f"Score {one_line(lead.get('lead_quality', 0))}",
            f"Fit {one_line(lead.get('fit_score', 0))}",
            f"Fresh {multiplier_text(lead.get('freshness_multiplier', 1.0))}",
        ]
        source_conf = multiplier_text(lead.get("source_confidence_multiplier", 1.0), show_dash_for_one=True)
        if source_conf != "-":
            score_bits.append(f"Source {source_conf}")
        if include_tier:
            score_bits.append(f"Tier {one_line(lead.get('priority_tier', ''))}")
        decision = one_line(lead.get("eligibility_decision", ""), 24)
        if decision:
            score_bits.append(decision)

        lines.extend(
            [
                f"### {idx}. {one_line(lead.get('company', ''), 60)} - {one_line(lead.get('title', ''), 110)}",
                "",
                f"**{' | '.join(score_bits)}**",
                "",
                f"- Age/location: {one_line(lead.get('age_text', ''))} | {one_line(lead.get('location', ''), 140)}",
            ]
        )
        source = one_line(lead.get("source") or lead.get("ats") or "", 40)
        job_type = one_line(lead.get("job_type") or "", 40)
        if source or job_type:
            bits = [bit for bit in (f"Source: {source}" if source else "", f"Type: {job_type}" if job_type else "") if bit]
            lines.append(f"- {' | '.join(bits)}")
        reasons = first_reasons(lead)
        if reasons:
            lines.append(f"- Why: {'; '.join(reasons)}")
        flags = [one_line(flag, 80) for flag in (lead.get("eligibility_flags") or []) if one_line(flag)]
        if flags:
            lines.append(f"- Review flags: {'; '.join(flags[:4])}")
        notes = [one_line(r, 80) for r in (lead.get("source_confidence_reasons") or []) if one_line(r)]
        if notes:
            lines.append(f"- Source notes: {'; '.join(notes[:3])}")
        lead_id = one_line(lead.get("lead_id", ""), 90)
        if lead_id:
            lines.append(f"- Lead ID: `{lead_id}`")
        url = str(lead.get("url") or "").strip()
        if url:
            lines.append(f"- Posting: [open][{key}]")
            references.append(f"[{key}]: {url}")
        lines.append("")
    return lines, references


def render_fresh_markdown(
    fresh: list[dict[str, Any]],
    needs_timestamp_review: list[dict[str, Any]],
    *,
    generated_at: str,
    max_age_days: int,
) -> str:
    lines = [
        "# Fresh Job Leads",
        "",
        f"Updated: {generated_at}",
        f"Fresh cutoff: posted within the last {max_age_days} days.",
        f"Fresh leads: {len(fresh)} | Needs timestamp review: {len(needs_timestamp_review)}",
        "",
        "Legend: Score = lead quality (fit x freshness x source); Fit = profile fit; Fresh = age multiplier.",
        "",
    ]
    link_references: list[str] = []

    for tier in (1, 2, 3):
        tier_leads = [lead for lead in fresh if int(lead.get("priority_tier", 0) or 0) == tier]
        lines += [f"## Priority {tier} ({len(tier_leads)})", ""]
        if tier_leads:
            card_lines, refs = render_lead_cards(tier_leads, link_prefix=f"p{tier}")
            lines.extend(card_lines)
            link_references.extend(refs)
        else:
            lines.append("*No fresh leads at this tier.*")
        lines.append("")

    lines += ["## Needs Timestamp Review", ""]
    if needs_timestamp_review:
        card_lines, refs = render_lead_cards(needs_timestamp_review, link_prefix="timestamp", include_tier=True)
        lines.extend(card_lines)
        link_references.extend(refs)
    else:
        lines.append("*No unknown-age active leads.*")
    lines.append("")
    if link_references:
        lines += ["## Link References", "", *link_references, ""]
    return "\n".join(lines)


def write_fresh_leads(
    leads_data: dict[str, Any],
    *,
    now: datetime | None = None,
    max_age_days: int = STALE_AGE_DAYS,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    generated_at = now.astimezone().isoformat(timespec="seconds")
    fresh, needs_timestamp_review = split_fresh_leads(leads_data, now=now, max_age_days=max_age_days)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "generated_at": generated_at,
        "fresh_cutoff_days": max_age_days,
        "fresh_count": len(fresh),
        "needs_timestamp_review_count": len(needs_timestamp_review),
        "fresh_leads": fresh,
        "needs_timestamp_review": needs_timestamp_review,
    }
    FRESH_JSON_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    FRESH_MD_PATH.write_text(
        render_fresh_markdown(
            fresh, needs_timestamp_review, generated_at=generated_at, max_age_days=max_age_days
        ),
        encoding="utf-8",
    )
    return {
        "markdown_path": FRESH_MD_PATH,
        "json_path": FRESH_JSON_PATH,
        "fresh_count": len(fresh),
        "needs_timestamp_review_count": len(needs_timestamp_review),
    }


if __name__ == "__main__":
    import sys
    from ats_leads import load_leads, save_leads, update_scores

    leads_data = load_leads()
    update_scores(leads_data)
    save_leads(leads_data)
    result = write_fresh_leads(leads_data)
    print(f"Fresh: {result['fresh_count']}, Needs review: {result['needs_timestamp_review_count']}", file=sys.stderr)
    print(f"Wrote {result['markdown_path']}", file=sys.stderr)
    print(f"Wrote {result['json_path']}", file=sys.stderr)
