"""Analysis and import tests against a real Postgres.

Set TEST_DATABASE_URL to run them. Each test gets its own schema, built from
sql/schema.sql and dropped afterwards, so nothing in the target database changes.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import analyze  # noqa: E402
import import_state  # noqa: E402

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def conn():
    schema = "t_" + uuid.uuid4().hex[:12]
    connection = psycopg.connect(DATABASE_URL, autocommit=True)
    connection.execute(f"CREATE SCHEMA {schema}")
    connection.execute(f"SET search_path TO {schema}")
    connection.execute((ROOT / "sql" / "schema.sql").read_text(encoding="utf-8"))
    try:
        yield connection
    finally:
        connection.execute("SET search_path TO public")
        connection.execute(f"DROP SCHEMA {schema} CASCADE")
        connection.close()


def ts(month: int, day: int, hour: int = 0, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


def add(conn, key, company, title, first_seen, last_seen=None, ats="greenhouse",
        posted_at=None, closed_at=None, partial_board=False):
    conn.execute(
        "INSERT INTO postings (posting_key, company, ats, ats_job_id, title, title_norm, "
        "posted_at, first_seen, last_seen, closed_at, partial_board) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (key, company, ats, key, title, import_state.normalize_title(title), posted_at,
         first_seen, last_seen or closed_at or first_seen, closed_at, partial_board),
    )


def result(conn, filename, excluded=None):
    columns, rows = analyze.run_query(conn, filename, excluded)
    return [dict(zip(columns, row)) for row in rows]


def test_repost_summary_and_top_companies(conn):
    # Acme: one role under three keys, gaps of 10 and 20 days
    add(conn, "a1", "Acme", "Support Engineer", ts(1, 1))
    add(conn, "a2", "Acme", "Support  ENGINEER", ts(1, 11))
    add(conn, "a3", "Acme", "Support Engineer", ts(1, 31))
    # Beta: two openings of the same title at once (gap 0), plus a unique role
    add(conn, "b1", "Beta", "Data Analyst", ts(1, 5))
    add(conn, "b2", "Beta", "Data Analyst", ts(1, 5))
    add(conn, "b3", "Beta", "Developer", ts(1, 5))
    # Gamma: partial-board rows still count as repost sightings, 7 days apart
    add(conn, "g1", "Gamma", "Analyst", ts(1, 2), ats="workday", partial_board=True)
    add(conn, "g2", "Gamma", "Analyst", ts(1, 9), ats="workday", partial_board=True)

    (summary,) = result(conn, "01_repost_summary.sql")
    assert summary["distinct_roles"] == 4
    assert summary["reposted_roles"] == 3
    # gaps sorted: 0, 7, 10, 20
    assert summary["gaps"] == 4
    assert summary["median_days"] == pytest.approx(8.5)
    assert summary["p25_days"] == pytest.approx(5.25)
    assert summary["p75_days"] == pytest.approx(12.5)
    assert summary["same_day_gaps"] == 1
    assert summary["median_days_over_1d"] == pytest.approx(10.0)

    top = result(conn, "02_repost_top_companies.sql")
    assert [(r["company"], r["reposted_roles"], r["postings_in_reposted_roles"]) for r in top] == [
        ("Acme", 1, 3), ("Beta", 1, 2), ("Gamma", 1, 2),
    ]
    assert top[0]["distinct_roles"] == 1 and top[1]["distinct_roles"] == 2


def add_close_dataset(conn):
    # dataset starts 2026-01-01 00:00
    add(conn, "A1", "C", "r1", ts(1, 3), closed_at=ts(1, 12), posted_at=ts(1, 2))          # 10 days
    add(conn, "A2", "C", "r2", ts(1, 10), closed_at=ts(1, 30))                              # 20 days
    add(conn, "A3", "C", "r3", ts(1, 1, 12), closed_at=ts(1, 20))                           # excluded: unknown start
    add(conn, "A4", "C", "r4", ts(1, 1), closed_at=ts(1, 31), ats="lever",
        posted_at=ts(12, 20, year=2025))                                                    # 42 days
    add(conn, "A5", "C", "r5", ts(1, 20), closed_at=ts(1, 25), ats="lever")                 # 5 days
    add(conn, "P1", "C", "r6", ts(1, 15), closed_at=ts(1, 16), ats="workday",
        partial_board=True)                                                                 # partial: ignored
    add(conn, "O1", "C", "r7", ts(1, 15), last_seen=ts(4, 15))                              # open, 90 days observable
    add(conn, "O2", "C", "r8", ts(3, 20), last_seen=ts(4, 15))                              # open, too young for 30
    # lost track (no closed_at, source stopped being polled): seen for 15 days, then nothing
    add(conn, "L1", "C", "r9", ts(1, 5), last_seen=ts(1, 20))                               # censored at 30, 60, 90
    # seen alive for 46 days: open at 30, censored at 60 and 90
    add(conn, "M1", "C", "r10", ts(1, 5), last_seen=ts(2, 20))


def test_time_to_close(conn):
    add_close_dataset(conn)
    rows = {r["ats"]: r for r in result(conn, "03_time_to_close.sql")}
    # all: 5, 10, 20, 42
    assert rows["ALL"]["n"] == 4
    assert rows["ALL"]["median_days"] == pytest.approx(15.0)
    assert rows["ALL"]["p25_days"] == pytest.approx(8.75)
    assert rows["ALL"]["p75_days"] == pytest.approx(25.5)
    assert rows["greenhouse"]["n"] == 2
    assert rows["greenhouse"]["median_days"] == pytest.approx(15.0)
    assert rows["greenhouse"]["p25_days"] == pytest.approx(12.5)
    assert rows["greenhouse"]["p75_days"] == pytest.approx(17.5)
    assert rows["lever"]["median_days"] == pytest.approx(23.5)
    assert "workday" not in rows


def test_still_open_shares(conn):
    add_close_dataset(conn)
    rows = {r["ats"]: r for r in result(conn, "04_still_open.sql")}
    overall = rows["ALL"]
    # 30d: A1 A2 A4 A5 O1 M1 judged (L1 censored), open: A4 (42d), O1, M1
    assert (overall["n_30"], overall["open_30_pct"]) == (6, pytest.approx(50.0))
    # 60d: A1 A2 A4 A5 O1 judged (M1 and L1 censored), open: O1
    assert (overall["n_60"], overall["open_60_pct"]) == (5, pytest.approx(20.0))
    # 90d: A1 A2 A4 O1 judged (A5 and O2 too young, M1 and L1 censored), open: O1
    assert (overall["n_90"], overall["open_90_pct"]) == (4, pytest.approx(25.0))


def test_overview_counts_lost_track(conn):
    add_close_dataset(conn)
    (row,) = result(conn, "00_overview.sql")
    assert row["postings"] == 10
    assert row["partial_board"] == 1
    assert row["lost_track"] == 2  # L1 and M1; O1 and O2 are current, closed rows are known


def test_exclude_company_applies_to_every_analysis(conn):
    add_close_dataset(conn)
    # a second company whose rows would change every analysis if it were counted
    add(conn, "X1", "Rotator", "r1", ts(1, 2), closed_at=ts(1, 4), ats="lever")
    add(conn, "X2", "Rotator", "r1", ts(1, 9), closed_at=ts(1, 11), ats="lever")
    base_names = [f for f, _, _ in analyze.ANALYSES]
    assert {r["ats"] for r in result(conn, "03_time_to_close.sql")} >= {"lever"}
    for name in base_names:
        columns, rows = analyze.run_query(conn, name, ["Rotator"])
        assert rows is not None
    (overview,) = result(conn, "00_overview.sql", ["Rotator"])
    assert overview["postings"] == 10
    (full,) = result(conn, "00_overview.sql")
    assert full["postings"] == 12
    assert result(conn, "01_repost_summary.sql")[0]["reposted_roles"] == 1
    assert result(conn, "01_repost_summary.sql", ["Rotator"])[0]["reposted_roles"] == 0
    lever = {r["ats"]: r for r in result(conn, "03_time_to_close.sql", ["Rotator"])}["lever"]
    assert lever["n"] == 2 and lever["median_days"] == pytest.approx(23.5)
    assert result(conn, "02_repost_top_companies.sql", ["Rotator"]) == []
    assert result(conn, "02_repost_top_companies.sql")[0]["company"] == "Rotator"
    ats_rows = {r["ats"]: r for r in result(conn, "05_source_freshness.sql", ["Rotator"])}
    assert ats_rows["lever"]["postings"] == 2
    still = {r["ats"]: r for r in result(conn, "04_still_open.sql", ["Rotator"])}
    assert still["ALL"]["n_30"] == 6


def test_source_freshness(conn):
    # dataset starts 2026-01-01; backfill window ends 2026-01-08
    add(conn, "G1", "C", "t1", ts(1, 10), posted_at=ts(1, 9))                    # lag 1
    add(conn, "G2", "C", "t2", ts(1, 11), posted_at=ts(1, 1))                    # lag 10
    add(conn, "G3", "C", "t3", ts(1, 12))                                        # no posted_at
    add(conn, "G4", "C", "t4", ts(1, 1), posted_at=ts(12, 25, year=2025))        # backfill, age 7
    add(conn, "L1", "C", "t5", ts(1, 9), ats="lever")
    add(conn, "L2", "C", "t6", ts(1, 10), ats="lever")
    rows = {r["ats"]: r for r in result(conn, "05_source_freshness.sql")}
    gh = rows["greenhouse"]
    assert gh["postings"] == 4
    assert gh["posted_pct"] == pytest.approx(75.0)
    assert gh["lag_n"] == 2
    assert gh["lag_median_days"] == pytest.approx(5.5)
    assert gh["lag_p75_days"] == pytest.approx(7.75)
    # ages at first sight: 1, 7, 10
    assert gh["age_first_sight_median_days"] == pytest.approx(7.0)
    lv = rows["lever"]
    assert lv["posted_pct"] == pytest.approx(0.0)
    assert lv["lag_n"] == 0
    assert lv["lag_median_days"] is None
    assert lv["age_first_sight_median_days"] is None


def test_quality_checks(conn):
    add(conn, "Q1", "C", "t1", ts(1, 10), posted_at=ts(1, 12))                   # posted 2d after first seen
    add(conn, "Q2", "C", "t2", ts(1, 10), closed_at=ts(1, 10, 0))                # fine
    (row,) = result(conn, "06_quality_checks.sql")
    assert row["posted_after_first_seen"] == 1
    assert row["posted_over_1d_after_first_seen"] == 1
    assert row["closed_before_start"] == 0


def test_analyses_render(conn):
    add(conn, "R1", "C", "t1", ts(1, 1))
    tables = analyze.run_analyses(conn)
    assert len(tables) == len(analyze.ANALYSES)
    assert "| postings |" in analyze.render_markdown(tables[0])
    assert "Dataset" in analyze.render_text(tables[0])


def write_state(path: Path, jobs: dict) -> Path:
    path.write_text(json.dumps({"version": 1, "jobs": jobs}), encoding="utf-8")
    return path


def rec(**overrides):
    base = {
        "company": "Acme", "title": "  Support   Engineer ", "ats": "ashby", "id": "1",
        "url": "https://example.com/1", "location": "Remote", "department": "Support",
        "published_at": "2026-05-21T20:40:34.379+00:00",
        "first_seen": "2026-05-29T19:43:44-07:00", "last_seen": "2026-06-05T05:19:58-07:00",
        "status": "seen",
    }
    base.update(overrides)
    return base


def test_import_state(conn, tmp_path):
    jobs = {
        "Acme:1": rec(),
        "Acme:2": rec(id="2", status="removed", published_at="",
                      removed_at="2026-06-05T07:19:58-07:00"),
        "Acme:3": rec(id="3", published_at="not a date"),
        "Acme:4": rec(id="4", last_seen="2026-05-01T00:00:00-07:00"),     # last_seen < first_seen
        "Acme:5": rec(id="5", title=""),                                  # bad: no title
        "Acme:6": rec(id="6", first_seen=""),                             # bad: no first_seen
        "Acme:7": rec(id="7", company=""),                                # bad: no company
        "Acme:8": rec(id="", company="Acme"),                             # bad: no id
        "Wd:9": rec(company="Wd", ats="workday", id="9", published_at="2026-05-20"),
    }
    state = write_state(tmp_path / "state.json", jobs)
    stats = import_state.import_state(conn, state, {("Wd", "workday")}, batch_size=2)
    assert stats == {"read": 9, "imported": 5, "skipped": 4, "last_seen_fixed": 1}

    rows = {r[0]: r for r in conn.execute(
        "SELECT posting_key, title_norm, posted_at, closed_at, first_seen, last_seen, "
        "partial_board, description_hash FROM postings").fetchall()}
    assert set(rows) == {"Acme:1", "Acme:2", "Acme:3", "Acme:4", "Wd:9"}
    assert rows["Acme:1"][1] == "support engineer"
    assert rows["Acme:1"][2] == datetime(2026, 5, 21, 20, 40, 34, 379000, tzinfo=timezone.utc)
    assert rows["Acme:1"][3] is None
    assert rows["Acme:2"][2] is None
    assert rows["Acme:2"][3] == datetime(2026, 6, 5, 14, 19, 58, tzinfo=timezone.utc)
    assert rows["Acme:3"][2] is None
    assert rows["Acme:4"][5] == rows["Acme:4"][4]
    assert rows["Wd:9"][2] == datetime(2026, 5, 20, tzinfo=timezone.utc)
    assert [rows[k][6] for k in ("Acme:1", "Wd:9")] == [False, True]
    assert all(r[7] is None for r in rows.values())


def test_import_state_is_idempotent_and_reopens(conn, tmp_path):
    first = write_state(tmp_path / "a.json", {
        "Acme:1": rec(status="removed", removed_at="2026-06-05T07:19:58-07:00")})
    import_state.import_state(conn, first)
    second = write_state(tmp_path / "b.json", {"Acme:1": rec()})
    import_state.import_state(conn, second)
    import_state.import_state(conn, second)
    assert conn.execute("SELECT count(*) FROM postings").fetchone()[0] == 1
    assert conn.execute("SELECT closed_at FROM postings").fetchone()[0] is None


def add_trend_dataset(conn):
    # Dataset runs 2026-01-01 to 2026-04-01: warm-up ends 01-15, final week starts 03-25.
    add(conn, "S0", "Stay", "Support Engineer", ts(1, 1), last_seen=ts(4, 1))
    add(conn, "S3", "Stay", "Analyst", ts(1, 2), closed_at=ts(2, 1))              # backlog, closes
    add(conn, "S1", "Stay", "Senior AI Engineer", ts(2, 2, 12), last_seen=ts(4, 1),
        posted_at=ts(2, 2, 15))                                                    # Monday
    add(conn, "S2", "Stay", "Junior Analyst", ts(2, 3), closed_at=ts(2, 20))
    add(conn, "S4", "Stay", "Developer", ts(3, 1), last_seen=ts(4, 1))
    # Not in the cohort: first seen after the warm-up, or gone before the final week.
    add(conn, "L1", "Late", "Developer", ts(2, 1), last_seen=ts(4, 1))
    add(conn, "G1", "Gone", "Developer", ts(1, 2), last_seen=ts(2, 10))


def test_trend_weekly_new_uses_cohort_after_warmup(conn):
    add_trend_dataset(conn)
    rows = [(r["week_of"].isoformat(), r["new_postings"], r["companies_posting"])
            for r in result(conn, "07_trend_weekly_new.sql")]
    assert rows == [("2026-02-02", 2, 1), ("2026-02-23", 1, 1)]


def test_trend_title_mix(conn):
    add_trend_dataset(conn)
    feb = {r["month"]: r for r in result(conn, "08_trend_title_mix.sql")}["2026-02"]
    assert feb["new_postings"] == 2
    assert feb["ai_title_pct"] == pytest.approx(50.0)
    assert feb["senior_title_pct"] == pytest.approx(50.0)
    assert feb["junior_title_pct"] == pytest.approx(50.0)


def test_trend_open_postings_and_company_change(conn):
    add_trend_dataset(conn)
    stock = [(r["as_of"].isoformat(), r["open_postings"], r["top4_open"], r["others_open"])
             for r in result(conn, "09_trend_open_postings.sql")]
    # Stay is the only cohort company, so it is the whole top four and others is zero.
    assert stock == [("2026-01-15", 2, 2, 0), ("2026-01-29", 2, 2, 0), ("2026-02-12", 3, 3, 0),
                     ("2026-02-26", 2, 2, 0), ("2026-03-12", 3, 3, 0)]
    (change,) = result(conn, "10_trend_company_change.sql")
    assert (change["companies"], change["grew"], change["shrank"]) == (1, 1, 0)
    assert (change["open_start"], change["open_end"]) == (2, 3)
    assert change["change_pct"] == pytest.approx(50.0)
    assert change["top4_delta"] == 1
    movers = result(conn, "11_trend_company_movers.sql")
    assert {(r["company"], r["delta"]) for r in movers} == {("Stay", 1)}
    assert result(conn, "10_trend_company_change.sql", ["Stay"])[0]["companies"] == 0


def test_weekday_lists_all_seven_days(conn):
    add_trend_dataset(conn)
    rows = {r["weekday"]: r for r in result(conn, "12_weekday.sql")}
    assert list(rows) == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert rows["Mon"]["published_pct"] == pytest.approx(100.0)
    assert rows["Sat"]["published_pct"] == pytest.approx(0.0)


def test_title_families_rising_and_falling(conn):
    # Five cohort companies, anchored across the whole window (01-01 to 04-01).
    # Trend window 01-15 to 03-25, so the halves split on 02-18 12:00.
    for n in range(5):
        co = f"Co{n}"
        add(conn, f"{co}-anchor", co, "Office Manager", ts(1, 1), last_seen=ts(4, 1))
        for i in range(4):
            add(conn, f"{co}-s1-{i}", co, "Senior Security Engineer, Cloud", ts(2, 1))
            add(conn, f"{co}-b2-{i}", co, "Backend Engineer II (Payments)", ts(3, 1))
        for i in range(8):
            add(conn, f"{co}-s2-{i}", co, "Security Engineer", ts(3, 1))
            add(conn, f"{co}-b1-{i}", co, "Backend Engineer", ts(2, 1))
    rows = result(conn, "13_trend_title_families.sql")
    rising = [r for r in rows if r["direction"] == "rising"][0]
    falling = [r for r in rows if r["direction"] == "falling"][0]
    assert (rising["family"], rising["first_half"], rising["second_half"]) == ("security engineer", 20, 40)
    assert rising["change_pct"] == 100 and rising["companies"] == 5
    assert rising["top_company_share_pct"] == 20
    assert (falling["family"], falling["first_half"], falling["second_half"]) == ("backend engineer", 40, 20)
    assert falling["change_pct"] == -50


def test_posting_lifetime_censors_young_and_lost_postings(conn):
    add(conn, "A", "C", "t", ts(1, 5), closed_at=ts(1, 15))     # up 10 days
    add(conn, "B", "C", "t", ts(1, 5), last_seen=ts(4, 1))      # up the whole time
    add(conn, "Y", "C", "t", ts(3, 20), last_seen=ts(4, 1))     # too young past day 12
    add(conn, "L", "C", "t", ts(1, 5), last_seen=ts(1, 20))     # lost track after day 15
    add(conn, "Z", "C", "t", ts(1, 1), last_seen=ts(1, 2))      # sets t0; dropped (first 2 days, no posted_at)
    rows = {r["day"]: (r["observable"], float(r["still_up_pct"]))
            for r in result(conn, "14_posting_lifetime.sql")}
    assert rows[7] == (4, 100.0)
    assert rows[14] == (3, pytest.approx(66.7))
    assert rows[21] == (2, 50.0)
