"""Posting store: one row per posting ever seen, with first_seen / last_seen / closed_at.

Two backends share one interface. PostgresStore is used when DATABASE_URL is
set (schema in sql/schema.sql). JsonStore is the zero-setup fallback and
follows the same rules, so the pipeline runs with or without a database.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

from atomic_io import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
JSON_PATH = ROOT / "runtime" / "postings.json"


@dataclass
class SyncResult:
    inserted: int = 0
    updated: int = 0
    closed: int = 0
    reopened: int = 0


class Store(Protocol):
    def sync_source(self, company: str, ats: str, jobs: list, seen_at: datetime,
                    *, partial_board: bool) -> SyncResult: ...
    def close_missing_by_ats(self, ats: str, live_keys: Iterable[str],
                             seen_at: datetime) -> int: ...
    def close(self) -> None: ...


def parse_posted_at(value: str) -> datetime | None:
    """ISO timestamp from the board, or None when blank or unparseable."""
    if not value or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    # Naive timestamps are assumed UTC so every stored value is comparable.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def to_record(job: Any) -> dict[str, Any]:
    """Flatten a Job into the columns the store keeps (same key as ats_poller.job_key)."""
    posted = parse_posted_at(job.published_at)
    return {
        "posting_key": f"{job.company}:{job.id}",
        "company": job.company,
        "ats": job.ats.lower(),
        "ats_job_id": str(job.id),
        "title": job.title,
        "title_norm": " ".join(job.title.lower().split()),
        "location": job.location or "",
        "department": job.department or "",
        "url": job.url or "",
        "posted_at": posted,
        "description_hash": (
            hashlib.sha1(job.description.encode("utf-8")).hexdigest()
            if job.description else None
        ),
    }


def records_by_key(jobs: list) -> dict[str, dict[str, Any]]:
    # A board can repeat an id; keep the last copy so one key is written once.
    return {r["posting_key"]: r for r in map(to_record, (j for j in jobs if j.id))}


class PostgresStore:
    UPSERT = """
        INSERT INTO postings (posting_key, company, ats, ats_job_id, title, title_norm,
            location, department, url, posted_at, first_seen, last_seen,
            partial_board, description_hash)
        VALUES (%(posting_key)s, %(company)s, %(ats)s, %(ats_job_id)s, %(title)s,
            %(title_norm)s, %(location)s, %(department)s, %(url)s, %(posted_at)s,
            %(seen_at)s, %(seen_at)s, %(partial_board)s, %(description_hash)s)
        ON CONFLICT (posting_key) DO UPDATE SET
            first_seen = LEAST(postings.first_seen, EXCLUDED.first_seen),
            last_seen = GREATEST(postings.last_seen, EXCLUDED.last_seen),
            title = EXCLUDED.title,
            title_norm = EXCLUDED.title_norm,
            location = EXCLUDED.location,
            department = EXCLUDED.department,
            url = EXCLUDED.url,
            posted_at = COALESCE(EXCLUDED.posted_at, postings.posted_at),
            description_hash = EXCLUDED.description_hash,
            partial_board = EXCLUDED.partial_board,
            closed_at = NULL
    """

    def __init__(self, url: str, search_path: str | None = None) -> None:
        import psycopg

        options = f"-c search_path={search_path}" if search_path else None
        self.conn = psycopg.connect(url, options=options)

    def sync_source(self, company, ats, jobs, seen_at, *, partial_board) -> SyncResult:
        records = records_by_key(jobs)
        result = SyncResult()
        keys = list(records)
        # `with conn.transaction()` makes the whole sync one commit or none.
        with self.conn.transaction(), self.conn.cursor() as cur:
            # Read prior state first: executemany cannot report per-row insert vs update.
            cur.execute("SELECT posting_key, closed_at FROM postings"
                        " WHERE posting_key = ANY(%s)", (keys,))
            existing = dict(cur.fetchall())
            result.updated = len(existing)
            result.inserted = len(keys) - len(existing)
            result.reopened = sum(1 for c in existing.values() if c is not None)
            cur.executemany(self.UPSERT, [
                {**r, "seen_at": seen_at, "partial_board": partial_board}
                for r in records.values()
            ])
            if not partial_board:
                cur.execute(
                    "UPDATE postings SET closed_at = %s WHERE company = %s"
                    " AND closed_at IS NULL AND NOT (posting_key = ANY(%s))",
                    (seen_at, company, keys))
                result.closed = cur.rowcount
        return result

    def close_missing_by_ats(self, ats, live_keys, seen_at) -> int:
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                "UPDATE postings SET closed_at = %s WHERE ats = %s"
                " AND closed_at IS NULL AND NOT (posting_key = ANY(%s))",
                (seen_at, ats.lower(), list(live_keys)))
            return cur.rowcount

    def close(self) -> None:
        self.conn.close()


class JsonStore:
    """Same rules as PostgresStore over a dict, written once at close()."""

    def __init__(self, path: Path = JSON_PATH) -> None:
        import json

        self.path = path
        self.rows: dict[str, dict[str, Any]] = {}
        if path.exists():
            self.rows = json.loads(path.read_text(encoding="utf-8"))

    def sync_source(self, company, ats, jobs, seen_at, *, partial_board) -> SyncResult:
        records = records_by_key(jobs)
        result = SyncResult()
        stamp = seen_at.isoformat()
        for key, rec in records.items():
            rec = {**rec, "posted_at": rec["posted_at"].isoformat() if rec["posted_at"] else None}
            row = self.rows.get(key)
            if row is None:
                result.inserted += 1
                row = {**rec, "first_seen": stamp, "last_seen": stamp, "closed_at": None}
            else:
                result.updated += 1
                if row["closed_at"] is not None:
                    result.reopened += 1
                rec["posted_at"] = rec["posted_at"] or row["posted_at"]
                row = {**row, **rec, "closed_at": None,
                       "first_seen": min(row["first_seen"], stamp, key=_ts),
                       "last_seen": max(row["last_seen"], stamp, key=_ts)}
            row["partial_board"] = partial_board
            self.rows[key] = row
        if not partial_board:
            for key, row in self.rows.items():
                if row["company"] == company and row["closed_at"] is None and key not in records:
                    row["closed_at"] = stamp
                    result.closed += 1
        return result

    def close_missing_by_ats(self, ats, live_keys, seen_at) -> int:
        live = set(live_keys)
        closed = 0
        for key, row in self.rows.items():
            if row["ats"] == ats.lower() and row["closed_at"] is None and key not in live:
                row["closed_at"] = seen_at.isoformat()
                closed += 1
        return closed

    def close(self) -> None:
        atomic_write_json(self.path, self.rows)


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def open_store() -> Store:
    url = os.environ.get("DATABASE_URL")
    return PostgresStore(url) if url else JsonStore()
