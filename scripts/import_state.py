"""Import a poller JSON state file into the postings table.

    python scripts/import_state.py <state.json> [--database-url URL] [--sources config/sources.yaml]

Re-importing is safe: rows are upserted on posting_key. The state file is only read.
Rows are streamed into a temp table with COPY in batches, then merged with
INSERT ... ON CONFLICT, so memory and transaction size stay bounded.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import psycopg
import yaml

BATCH_SIZE = 5000

COLUMNS = (
    "posting_key", "company", "ats", "ats_job_id", "title", "title_norm",
    "location", "department", "url", "posted_at", "first_seen", "last_seen",
    "closed_at", "partial_board",
)

MERGE_SQL = f"""
INSERT INTO postings ({", ".join(COLUMNS)})
SELECT {", ".join(COLUMNS)} FROM postings_stage
ON CONFLICT (posting_key) DO UPDATE SET
    company = EXCLUDED.company,
    ats = EXCLUDED.ats,
    ats_job_id = EXCLUDED.ats_job_id,
    title = EXCLUDED.title,
    title_norm = EXCLUDED.title_norm,
    location = EXCLUDED.location,
    department = EXCLUDED.department,
    url = EXCLUDED.url,
    posted_at = EXCLUDED.posted_at,
    first_seen = EXCLUDED.first_seen,
    last_seen = EXCLUDED.last_seen,
    closed_at = EXCLUDED.closed_at,
    partial_board = EXCLUDED.partial_board
"""


def normalize_title(title: str) -> str:
    return " ".join(title.lower().split())


def parse_ts(value: Any) -> datetime | None:
    """Parse an ISO timestamp or date; None when blank or unparseable.

    A value with no offset (a bare date) is read as UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def load_partial_boards(sources_path: str | None) -> set[tuple[str, str]]:
    """(company, ats) pairs whose source entry has partial_board: true."""
    if not sources_path:
        return set()
    data = yaml.safe_load(Path(sources_path).read_text(encoding="utf-8")) or {}
    return {
        (s["company"], s["ats"])
        for s in data.get("sources", [])
        if s.get("partial_board") and s.get("company") and s.get("ats")
    }


def build_row(
    key: str, rec: dict[str, Any], partial: set[tuple[str, str]], stats: dict[str, int]
) -> tuple | None:
    """One postings row from a state record, or None when the record is unusable."""
    company = str(rec.get("company") or "").strip()
    ats = str(rec.get("ats") or "").strip()
    job_id = str(rec.get("id") or "").strip()
    title = str(rec.get("title") or "").strip()
    first_seen = parse_ts(rec.get("first_seen"))
    if not (key and company and ats and job_id and title and first_seen):
        stats["skipped"] += 1
        return None
    last_seen = parse_ts(rec.get("last_seen"))
    if last_seen is None or last_seen < first_seen:
        # the schema CHECK needs last_seen >= first_seen
        last_seen = first_seen
        stats["last_seen_fixed"] += 1
    closed_at = parse_ts(rec.get("removed_at")) if rec.get("status") == "removed" else None
    return (
        key, company, ats, job_id, title, normalize_title(title),
        str(rec.get("location") or ""), str(rec.get("department") or ""), str(rec.get("url") or ""),
        parse_ts(rec.get("published_at")), first_seen, last_seen, closed_at,
        (company, ats) in partial,
    )


def iter_rows(
    jobs: dict[str, Any], partial: set[tuple[str, str]], stats: dict[str, int]
) -> Iterator[tuple]:
    for key, rec in jobs.items():
        if not isinstance(rec, dict):
            stats["skipped"] += 1
            continue
        row = build_row(key, rec, partial, stats)
        if row is not None:
            yield row


def flush(conn: psycopg.Connection, batch: list[tuple]) -> None:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE postings_stage")
        with cur.copy(f"COPY postings_stage ({', '.join(COLUMNS)}) FROM STDIN") as copy:
            for row in batch:
                copy.write_row(row)
        cur.execute(MERGE_SQL)
    conn.commit()


def import_state(
    conn: psycopg.Connection,
    state_path: str | Path,
    partial: set[tuple[str, str]] | None = None,
    batch_size: int = BATCH_SIZE,
) -> dict[str, int]:
    """Import the state file; returns counts (read, imported, skipped, last_seen_fixed)."""
    with open(state_path, encoding="utf-8") as fh:
        state = json.load(fh)
    jobs = state.get("jobs") if isinstance(state, dict) else None
    if not isinstance(jobs, dict):
        raise ValueError("state file has no 'jobs' object")
    stats = {"read": len(jobs), "imported": 0, "skipped": 0, "last_seen_fixed": 0}
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE IF NOT EXISTS postings_stage "
            "(LIKE postings INCLUDING DEFAULTS) ON COMMIT PRESERVE ROWS"
        )
    conn.commit()
    batch: list[tuple] = []
    for row in iter_rows(jobs, partial or set(), stats):
        batch.append(row)
        if len(batch) >= batch_size:
            flush(conn, batch)
            stats["imported"] += len(batch)
            batch = []
    if batch:
        flush(conn, batch)
        stats["imported"] += len(batch)
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("state", help="path to the poller state JSON (read only)")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--sources", help="config/sources.yaml, to mark partial_board companies")
    args = parser.parse_args()
    if not args.database_url:
        parser.error("set --database-url or DATABASE_URL")
    started = time.monotonic()
    partial = load_partial_boards(args.sources)
    with psycopg.connect(args.database_url) as conn:
        stats = import_state(conn, args.state, partial)
        # fresh planner statistics keep the analysis queries fast after a bulk load
        conn.autocommit = True
        conn.execute("ANALYZE postings")
        with conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE partial_board) FROM postings")
            total, partial_rows = cur.fetchone()
    print(f"records read:        {stats['read']}")
    print(f"rows upserted:       {stats['imported']}")
    print(f"skipped (bad rows):  {stats['skipped']}")
    print(f"last_seen fixed:     {stats['last_seen_fixed']}")
    print(f"partial_board sources: {len(partial)}")
    print(f"postings table now:  {total} rows ({partial_rows} partial_board)")
    print(f"elapsed:             {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
