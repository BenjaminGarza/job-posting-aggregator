from __future__ import annotations

from datetime import datetime
import argparse
import json
from pathlib import Path
from typing import Any

import yaml

from ats_discovery import ENDPOINTS_PATH, ROOT


RUNTIME_DIR = ROOT / "runtime"
STATE_PATH = RUNTIME_DIR / "poller_state.json"
REPORT_DIR = ROOT / "output"


def today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def source_companies(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    path = root / "config" / "sources.yaml"
    with path.open("r", encoding="utf-8") as handle:
        doc = yaml.safe_load(handle) or {}
    for entry in doc.get("sources") or []:
        if not isinstance(entry, dict) or not entry.get("company"):
            continue
        data = dict(entry)
        data["_source_file"] = "config/sources.yaml"
        out[str(data["company"])] = data
    return out


def last_seen_by_company(state: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for record in state.get("jobs", {}).values():
        company = str(record.get("company", ""))
        last_seen = str(record.get("last_seen", ""))
        if company and last_seen and last_seen > out.get(company, ""):
            out[company] = last_seen
    return out


def add_line(lines: list[str], text: str = "") -> None:
    lines.append(text)


def render_health() -> str:
    companies = source_companies(ROOT)
    endpoints = load_json(ENDPOINTS_PATH, [])
    state = load_json(STATE_PATH, {})
    endpoint_by_company = {str(endpoint.get("company")): endpoint for endpoint in endpoints}
    last_seen = last_seen_by_company(state)

    keep_active: list[str] = []
    degraded: list[str] = []
    manual: list[str] = []
    inactive: list[str] = []
    candidates: list[str] = []

    for company, data in companies.items():
        status = str(data.get("monitor_status", "active")).lower()
        endpoint = endpoint_by_company.get(company, {})
        endpoint_status = str(endpoint.get("status", "missing"))
        ats = str(data.get("ats", ""))
        seen = last_seen.get(company, "")
        failures = endpoint.get("consecutive_failures", "")
        detail = f"{company} ({ats}, endpoint={endpoint_status}, last_seen={seen or 'n/a'}, failures={failures or 0})"

        if status == "inactive":
            inactive.append(detail)
        elif status == "candidate":
            candidates.append(detail)
        elif ats in {"custom", "paylocity"} or endpoint_status == "unsupported":
            manual.append(detail)
        elif endpoint_status == "ok":
            keep_active.append(detail)
        elif endpoint_status in {"error", "failing", "missing"}:
            degraded.append(detail)
        else:
            degraded.append(detail)

    lines: list[str] = []
    add_line(lines, f"# ATS Watchlist Health - {today()}")
    add_line(lines)
    add_line(lines, f"Source companies: {len(companies)}")
    add_line(lines, f"Endpoint registry entries: {len(endpoints)}")
    add_line(lines)
    sections = [
        ("Keep Active", keep_active),
        ("Move/Keep Degraded", degraded),
        ("Keep Manual", manual),
        ("Inactive Archive", inactive),
        ("Add/Validate Candidates", candidates),
    ]
    for title, rows in sections:
        add_line(lines, f"## {title}")
        add_line(lines)
        if rows:
            for row in rows:
                add_line(lines, f"- {row}")
        else:
            add_line(lines, "- none")
        add_line(lines)
    add_line(lines, "## Rules")
    add_line(lines)
    add_line(lines, "- Move endpoint 404/timeout for 7+ days to degraded.")
    add_line(lines, "- Move endpoint 404 for 14+ days, no replacement, and low strategic value to inactive.")
    add_line(lines, "- Keep high-value companies as manual even when API coverage is unavailable.")
    add_line(lines, "- Promote candidates only after discovery validates board access and role fit.")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Write a weekly ATS watchlist health report.")
    parser.add_argument("--output", type=Path, default=None, help="Report path override.")
    args = parser.parse_args()
    report = render_health()
    path = args.output or (REPORT_DIR / f"ats_health_{today()}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
