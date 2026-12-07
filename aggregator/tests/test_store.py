from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ats_adapters import Job
from store import JsonStore, PostgresStore

SCHEMA_SQL = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=1)
T2 = T0 + timedelta(days=2)


def make_job(job_id, company="Acme", ats="greenhouse", title="Support  Engineer",
             published_at="2026-11-30T10:00:00Z", description="body"):
    return Job(id=job_id, title=title, company=company, location="Remote",
               url=f"https://x/{job_id}", published_at=published_at, updated_at="",
               timestamp_source="", department="Eng", description=description, ats=ats)


class Backend:
    """Wraps a store with a row reader so tests do not care which backend runs."""

    def __init__(self, store, read):
        self.store, self.read = store, read

    def row(self, key):
        return self.read(key)


@pytest.fixture(params=["json", "postgres"])
def backend(request, tmp_path):
    if request.param == "json":
        store = JsonStore(tmp_path / "postings.json")

        def read(key):
            r = store.rows[key]
            return {"first_seen": datetime.fromisoformat(r["first_seen"]),
                    "last_seen": datetime.fromisoformat(r["last_seen"]),
                    "closed_at": r["closed_at"] and datetime.fromisoformat(r["closed_at"]),
                    "posted_at": r["posted_at"] and datetime.fromisoformat(r["posted_at"]),
                    "description_hash": r["description_hash"],
                    "title_norm": r["title_norm"]}

        yield Backend(store, read)
        store.close()
        return

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg

    schema = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        admin.execute(f"SET search_path = {schema}")
        admin.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
        store = PostgresStore(url, search_path=schema)

        def read(key):
            cur = store.conn.execute(
                "SELECT first_seen, last_seen, closed_at, posted_at, description_hash,"
                " title_norm FROM postings WHERE posting_key = %s", (key,))
            names = ["first_seen", "last_seen", "closed_at", "posted_at",
                     "description_hash", "title_norm"]
            return dict(zip(names, cur.fetchone()))

        yield Backend(store, read)
        store.close()
        admin.execute(f"DROP SCHEMA {schema} CASCADE")


def sync(b, jobs, at, company="Acme", partial=False):
    return b.store.sync_source(company, "greenhouse", jobs, at, partial_board=partial)


def test_resync_updates_last_seen_keeps_first_seen(backend):
    first = sync(backend, [make_job("1")], T0)
    second = sync(backend, [make_job("1")], T1)
    assert (first.inserted, first.updated) == (1, 0)
    assert (second.inserted, second.updated) == (0, 1)
    row = backend.row("Acme:1")
    assert row["first_seen"] == T0 and row["last_seen"] == T1
    assert row["title_norm"] == "support engineer"


def test_absence_closes_on_full_board(backend):
    sync(backend, [make_job("1"), make_job("2")], T0)
    result = sync(backend, [make_job("1")], T1)
    assert result.closed == 1
    assert backend.row("Acme:2")["closed_at"] == T1
    assert backend.row("Acme:1")["closed_at"] is None


def test_absence_does_not_close_on_partial_board(backend):
    sync(backend, [make_job("1"), make_job("2")], T0)
    result = sync(backend, [make_job("1")], T1, partial=True)
    assert result.closed == 0
    assert backend.row("Acme:2")["closed_at"] is None


def test_close_only_touches_the_same_company(backend):
    sync(backend, [make_job("1")], T0)
    sync(backend, [make_job("9", company="Other")], T0, company="Other")
    sync(backend, [make_job("1")], T1)
    assert backend.row("Other:9")["closed_at"] is None


def test_reappearance_reopens(backend):
    sync(backend, [make_job("1"), make_job("2")], T0)
    sync(backend, [make_job("1")], T1)
    result = sync(backend, [make_job("1"), make_job("2")], T2)
    assert result.reopened == 1 and result.updated == 2
    assert backend.row("Acme:2")["closed_at"] is None


def test_aggregator_close_by_ats(backend):
    jobs = [make_job("a", company="Remotive"), make_job("b", company="Remotive")]
    backend.store.sync_source("Remotive", "greenhouse", jobs, T0, partial_board=True)
    closed = backend.store.close_missing_by_ats("greenhouse", {"Remotive:a"}, T1)
    assert closed == 1
    assert backend.row("Remotive:b")["closed_at"] == T1
    assert backend.row("Remotive:a")["closed_at"] is None


def test_blank_published_at_keeps_known_posted_at(backend):
    sync(backend, [make_job("1", published_at="2026-11-30T10:00:00Z")], T0)
    known = backend.row("Acme:1")["posted_at"]
    assert known is not None
    sync(backend, [make_job("1", published_at="")], T1)
    assert backend.row("Acme:1")["posted_at"] == known


def test_unparseable_published_at_is_none(backend):
    sync(backend, [make_job("1", published_at="last Tuesday")], T0)
    assert backend.row("Acme:1")["posted_at"] is None


def test_description_hash_changes_with_description(backend):
    sync(backend, [make_job("1", description="one")], T0)
    h1 = backend.row("Acme:1")["description_hash"]
    sync(backend, [make_job("1", description="two")], T1)
    h2 = backend.row("Acme:1")["description_hash"]
    assert h1 and h2 and h1 != h2
    sync(backend, [make_job("2", description="")], T1)
    assert backend.row("Acme:2")["description_hash"] is None
