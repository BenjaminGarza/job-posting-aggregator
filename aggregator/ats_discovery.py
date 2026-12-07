from __future__ import annotations

from datetime import datetime
import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from ats_adapters import AtsFetchError, fetch_json


ROOT = Path(__file__).resolve().parents[1]
SOURCES_PATH = ROOT / "config" / "sources.yaml"
RUNTIME_DIR = ROOT / "runtime"
ENDPOINTS_PATH = RUNTIME_DIR / "ats_endpoints.json"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    tmp.replace(path)


def parse_slug_from_url(url: str, ats: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]

    if ats == "greenhouse":
        if "boards-api.greenhouse.io" in host and len(parts) >= 3 and parts[0] == "v1":
            return parts[2]
        if "greenhouse.io" in host and parts:
            return parts[0]
    if ats == "lever":
        if "api.lever.co" in host and len(parts) >= 3 and parts[0] == "v0":
            return parts[2]
        if "jobs.lever.co" in host and parts:
            return parts[0]
    if ats == "ashby":
        if "api.ashbyhq.com" in host and len(parts) >= 3 and parts[0] == "posting-api":
            return parts[2]
        if "jobs.ashbyhq.com" in host and parts:
            return parts[0]
    if ats == "smartrecruiters":
        if (
            "api.smartrecruiters.com" in host
            and len(parts) >= 4
            and parts[0] == "v1"
            and parts[1] == "companies"
        ):
            return parts[2]
        if "jobs.smartrecruiters.com" in host and parts:
            return parts[0]
    return ""


_WORKDAY_HOST_RE = re.compile(
    r"^(?P<tenant>[a-z0-9-]+)\.(?P<host>wd\d+)\.myworkdayjobs\.com$"
)


def parse_workday_career_url(url: str) -> dict[str, str]:
    """Extract tenant/host/site from a myworkdayjobs.com career site URL.

    Recognizes URLs shaped like
    https://<tenant>.<host>.myworkdayjobs.com/<site>[/...], e.g.
    https://bannerhealth.wd108.myworkdayjobs.com/Careers. Returns {} if the
    URL is not a recognizable myworkdayjobs.com career URL.
    """
    if not url:
        return {}
    try:
        parsed = urlparse(url)
    except ValueError:
        return {}
    match = _WORKDAY_HOST_RE.match(parsed.netloc.lower())
    if not match:
        return {}
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        return {}
    # Job detail/localized URLs prefix the site with a locale segment, e.g.
    # /en-US/ANT/job/...; the bare career-site URL has no such prefix, e.g.
    # /ANT. Skip a leading locale segment so both forms resolve to the site.
    site_index = 1 if re.match(r"^[a-z]{2}-[A-Z]{2}$", parts[0]) and len(parts) > 1 else 0
    return {
        "tenant": match.group("tenant"),
        "host": match.group("host"),
        "site": parts[site_index],
    }


_ORACLE_HCM_HOST_RE = re.compile(r"^[a-z0-9.-]+\.oraclecloud\.com$")


def parse_oracle_hcm_career_url(url: str) -> dict[str, str]:
    """Extract host/site from an Oracle HCM Candidate Experience URL.

    Recognizes https://<host>.oraclecloud.com/hcmUI/CandidateExperience/
    <lang>/sites/<SITE>[/...]. Returns {} if the URL does not match.
    """
    if not url:
        return {}
    try:
        parsed = urlparse(url)
    except ValueError:
        return {}
    host = parsed.netloc.lower()
    if not _ORACLE_HCM_HOST_RE.match(host):
        return {}
    match = re.search(r"/sites/([^/?#]+)", parsed.path)
    if not match:
        return {}
    return {"host": host, "site": match.group(1)}


def _oracle_hcm_api_url(cfg: dict[str, Any]) -> str:
    host = str(cfg.get("host", "")).strip()
    site = str(cfg.get("site", "")).strip()
    if host and site:
        return (
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            f"?onlyData=true&finder=findReqs;siteNumber={site},limit=1"
        )
    return ""


def _workday_api_url(cfg: dict[str, Any]) -> str:
    tenant = str(cfg.get("tenant", "")).strip()
    host = str(cfg.get("host", "")).strip()
    site = str(cfg.get("site", "")).strip()
    if tenant and host and site:
        return f"https://{tenant}.{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    return ""


def api_url_for(ats: str, slug: str) -> str:
    if ats == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    if ats == "lever":
        return f"https://api.lever.co/v0/postings/{slug}?mode=json"
    if ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    if ats == "remotive":
        return "https://remotive.com/api/remote-jobs"
    if ats == "smartrecruiters":
        if slug:
            return f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
        return ""
    if ats in {"talentbrew", "phenom"}:
        # TalentBrew sites use a server-rendered search page rather than a JSON
        # API; the concrete base is supplied via the source entry's api_url.
        return "https://careers.unitedhealthgroup.com/search-jobs"
    return ""


def job_count_for(ats: str, payload: Any) -> int:
    if ats in {"greenhouse", "ashby", "remotive"} and isinstance(payload, dict):
        jobs = payload.get("jobs")
        return len(jobs) if isinstance(jobs, list) else 0
    if ats == "smartrecruiters" and isinstance(payload, dict):
        content = payload.get("content")
        return len(content) if isinstance(content, list) else 0
    if ats == "lever" and isinstance(payload, list):
        return len(payload)
    return 0


def load_sources(root: Path = ROOT) -> list[dict[str, Any]]:
    """Load the watchlist entries from config/sources.yaml.

    AGGREGATOR_SOURCES points at a different watchlist file (the demo uses a
    five-board list so a first run makes a handful of requests, not hundreds).
    """
    override = os.environ.get("AGGREGATOR_SOURCES")
    path = Path(override) if override else root / "config" / "sources.yaml"
    with path.open("r", encoding="utf-8") as handle:
        doc = yaml.safe_load(handle) or {}
    sources = doc.get("sources") or []
    return [entry for entry in sources if isinstance(entry, dict)]


def endpoint_from_source(entry: dict[str, Any]) -> dict[str, Any]:
    data = entry
    ats = str(data.get("ats", "")).lower().strip()
    company = str(data.get("company") or "")
    monitor_status = str(data.get("monitor_status", "active")).lower()
    explicit_api_url = str(data.get("api_url", "")).strip()
    slug = str(data.get("slug", "")).strip()
    if not slug:
        slug = parse_slug_from_url(explicit_api_url or str(data.get("url", "")), ats)

    endpoint = {
        "company": company,
        "ats": ats,
        "slug": slug,
        "source_url": data.get("url", ""),
        "source_file": "config/sources.yaml",
        "monitor_status": monitor_status,
        "method": str(data.get("method", "GET")).upper(),
        "status": "pending",
        "job_count": 0,
        "last_tested": "",
        "last_ok": "",
        "consecutive_failures": int(data.get("consecutive_failures", 0) or 0),
        "is_aggregator": bool(data.get("is_aggregator", False)),
        "partial_board": bool(data.get("partial_board", False)),
    }

    # Pass through adapter-specific config so the poller's adapter can read it.
    if data.get("talentbrew") is not None:
        endpoint["talentbrew"] = data.get("talentbrew")
    if data.get("base_url"):
        endpoint["base_url"] = str(data.get("base_url"))
    if ats == "workday":
        workday_cfg = dict(data.get("workday") or {})
        if not (workday_cfg.get("tenant") and workday_cfg.get("host") and workday_cfg.get("site")):
            parsed_workday = parse_workday_career_url(
                explicit_api_url or str(data.get("url", ""))
            )
            for field in ("tenant", "host", "site"):
                if not workday_cfg.get(field) and parsed_workday.get(field):
                    workday_cfg[field] = parsed_workday[field]
        endpoint["workday"] = workday_cfg
    if ats in {"oracle_hcm", "oracle"}:
        oracle_cfg = dict(data.get("oracle_hcm") or {})
        if not (oracle_cfg.get("host") and oracle_cfg.get("site")):
            parsed_oracle = parse_oracle_hcm_career_url(
                explicit_api_url or str(data.get("url", ""))
            )
            for field in ("host", "site"):
                if not oracle_cfg.get(field) and parsed_oracle.get(field):
                    oracle_cfg[field] = parsed_oracle[field]
        endpoint["oracle_hcm"] = oracle_cfg

    if ats == "neogov":
        endpoint["neogov"] = dict(data.get("neogov") or {})
    if ats == "usajobs":
        endpoint["usajobs"] = dict(data.get("usajobs") or {})

    def _api_url() -> str:
        if ats == "usajobs":
            return "https://data.usajobs.gov/api/search"
        if ats == "neogov":
            agency = str(endpoint.get("neogov", {}).get("agency", "")).strip()
            return (
                f"https://www.governmentjobs.com/careers/home/index?agency={agency}"
                if agency
                else ""
            )
        if ats == "workday":
            return _workday_api_url(endpoint.get("workday", {}))
        if ats in {"oracle_hcm", "oracle"}:
            return _oracle_hcm_api_url(endpoint.get("oracle_hcm", {}))
        return api_url_for(ats, slug)

    if monitor_status == "inactive":
        endpoint["status"] = "inactive"
        endpoint["api_url"] = explicit_api_url or _api_url()
        return endpoint

    if ats in {"custom", "paylocity"}:
        endpoint["status"] = "unsupported"
        endpoint["api_url"] = ""
        return endpoint

    endpoint["api_url"] = explicit_api_url or _api_url()
    if ats not in {
        "greenhouse",
        "lever",
        "ashby",
        "remotive",
        "smartrecruiters",
        "talentbrew",
        "phenom",
        "workday",
        "oracle_hcm",
        "oracle",
        "usajobs",
        "neogov",
    }:
        endpoint["status"] = "unsupported"
        endpoint["error"] = f"Unsupported ATS type: {ats or '(blank)'}"
    elif not endpoint["api_url"]:
        endpoint["status"] = "error"
        endpoint["error"] = "Could not derive API URL"
    return endpoint


def _test_talentbrew_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    """Lightweight reachability check for TalentBrew (HTML, not JSON).

    Pulls a single listing page for the first configured query with detail
    enrichment disabled, so discovery stays cheap.
    """
    from ats_adapters import TalentBrewAdapter

    cfg = dict(endpoint.get("talentbrew") or {})
    queries = cfg.get("queries") or [{"keywords": "tech support", "location": "United States"}]
    probe_endpoint = {
        **endpoint,
        "talentbrew": {
            **cfg,
            "queries": queries[:1],
            "max_pages": 1,
            "max_detail_fetches": 0,
            "enrich": False,
            "request_delay_seconds": 0,
        },
    }
    try:
        jobs = TalentBrewAdapter(probe_endpoint).fetch(timeout=timeout)
        endpoint["status"] = "ok"
        endpoint["job_count"] = len(jobs)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def _test_workday_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    """Lightweight reachability check for Workday (JSON API, needs POST + body).

    Pulls a single list page for the first configured query with detail
    enrichment disabled (max_detail_fetches=0), so a discovery health check
    costs at most 2 requests (landing GET + one list POST) against the same
    per-tenant budget the adapter enforces everywhere else.
    """
    from ats_adapters import WorkdayAdapter

    cfg = dict(endpoint.get("workday") or {})
    queries = cfg.get("queries") or []
    probe_endpoint = {
        **endpoint,
        "workday": {
            **cfg,
            "queries": queries[:1],
            "max_pages": 1,
            "max_detail_fetches": 0,
        },
    }
    try:
        jobs = WorkdayAdapter(probe_endpoint).fetch(timeout=timeout)
        endpoint["status"] = "ok"
        endpoint["job_count"] = len(jobs)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def _test_oracle_hcm_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    """Lightweight reachability check for Oracle HCM: one list page, no detail."""
    from ats_adapters import OracleHcmAdapter

    cfg = dict(endpoint.get("oracle_hcm") or {})
    queries = cfg.get("queries") or []
    probe_endpoint = {
        **endpoint,
        "oracle_hcm": {
            **cfg,
            "queries": queries[:1],
            "max_pages": 1,
            "max_detail_fetches": 0,
        },
    }
    try:
        jobs = OracleHcmAdapter(probe_endpoint).fetch(timeout=timeout)
        endpoint["status"] = "ok"
        endpoint["job_count"] = len(jobs)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def _test_neogov_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    """Reachability check for NEOGOV: one list page, no detail fetches."""
    from ats_adapter_neogov import NeogovAdapter

    cfg = dict(endpoint.get("neogov") or {})
    probe_endpoint = {
        **endpoint,
        "neogov": {
            **cfg,
            "queries": (cfg.get("queries") or [])[:1],
            "max_pages": 1,
            "max_detail_fetches": 0,
        },
    }
    try:
        jobs = NeogovAdapter(probe_endpoint).fetch(timeout=timeout)
        endpoint["status"] = "ok"
        endpoint["job_count"] = len(jobs)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def _test_usajobs_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    """Reachability check for USAJOBS: one search page; skipped while paused."""
    from ats_adapter_usajobs import UsajobsAdapter

    if endpoint.get("monitor_status", "active") != "active":
        return
    cfg = dict(endpoint.get("usajobs") or {})
    probe_endpoint = {
        **endpoint,
        "usajobs": {
            **cfg,
            "queries": (cfg.get("queries") or [])[:1],
            "max_pages": 1,
            "include_remote": False,
        },
    }
    try:
        jobs = UsajobsAdapter(probe_endpoint).fetch(timeout=timeout)
        endpoint["status"] = "ok"
        endpoint["job_count"] = len(jobs)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def test_endpoint(endpoint: dict[str, Any], *, timeout: int) -> None:
    endpoint["last_tested"] = now_iso()
    if endpoint.get("status") in {
        "unsupported",
        "inactive",
        "error",
    } and not endpoint.get("api_url"):
        return
    if endpoint.get("status") == "inactive":
        return
    if str(endpoint.get("ats")) in {"talentbrew", "phenom"}:
        _test_talentbrew_endpoint(endpoint, timeout=timeout)
        return
    if str(endpoint.get("ats")) == "workday":
        _test_workday_endpoint(endpoint, timeout=timeout)
        return
    if str(endpoint.get("ats")) == "neogov":
        _test_neogov_endpoint(endpoint, timeout=timeout)
        return
    if str(endpoint.get("ats")) == "usajobs":
        _test_usajobs_endpoint(endpoint, timeout=timeout)
        return
    if str(endpoint.get("ats")) in {"oracle_hcm", "oracle"}:
        _test_oracle_hcm_endpoint(endpoint, timeout=timeout)
        return
    try:
        payload = fetch_json(
            str(endpoint["api_url"]),
            method=str(endpoint.get("method", "GET")),
            timeout=timeout,
        )
        endpoint["status"] = "ok"
        endpoint["job_count"] = job_count_for(str(endpoint.get("ats")), payload)
        endpoint["http_status"] = 200
        endpoint["last_ok"] = endpoint["last_tested"]
        endpoint["consecutive_failures"] = 0
        endpoint.pop("error", None)
    except AtsFetchError as exc:
        endpoint["status"] = "error"
        endpoint["job_count"] = 0
        endpoint["http_status"] = exc.http_status or 0
        endpoint["error"] = str(exc)
        endpoint["consecutive_failures"] = (
            int(endpoint.get("consecutive_failures", 0) or 0) + 1
        )


def discover_endpoints(
    root: Path = ROOT,
    *,
    test: bool = True,
    timeout: int = 10,
    delay_seconds: float = 0.2,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    endpoints: list[dict[str, Any]] = []
    for entry in load_sources(root):
        if limit is not None and len(endpoints) >= limit:
            break
        endpoint = endpoint_from_source(entry)
        if test and endpoint.get("status") not in {"unsupported", "inactive"}:
            test_endpoint(endpoint, timeout=timeout)
            if delay_seconds:
                time.sleep(delay_seconds)
        endpoints.append(endpoint)
    return endpoints


def print_summary(endpoints: list[dict[str, Any]]) -> None:
    counts: dict[str, int] = {}
    for endpoint in endpoints:
        counts[str(endpoint.get("status", "unknown"))] = (
            counts.get(str(endpoint.get("status", "unknown")), 0) + 1
        )
    print("ATS endpoint discovery summary")
    for status in sorted(counts):
        print(f"  {status}: {counts[status]}")
    ok = [endpoint for endpoint in endpoints if endpoint.get("status") == "ok"]
    print(f"  working_endpoints: {len(ok)}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Discover company ATS API endpoints from config/sources.yaml."
    )
    parser.add_argument(
        "--no-test",
        action="store_true",
        help="Build registry without making HTTP requests.",
    )
    parser.add_argument(
        "--timeout", type=int, default=10, help="HTTP timeout per endpoint in seconds."
    )
    parser.add_argument(
        "--delay-seconds", type=float, default=0.2, help="Delay between endpoint tests."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit companies processed, useful for quick audits.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ENDPOINTS_PATH,
        help="Endpoint registry output path.",
    )
    args = parser.parse_args()

    endpoints = discover_endpoints(
        ROOT,
        test=not args.no_test,
        timeout=args.timeout,
        delay_seconds=args.delay_seconds,
        limit=args.limit,
    )
    save_json(args.output, endpoints)
    print_summary(endpoints)
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
