"""Run the posting analyses against the postings table and print the results.

    python scripts/analyze.py [--database-url URL] [--markdown] [--exclude-company NAME ...]

The SQL lives in sql/analysis/*.sql so it can be read on its own.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

SQL_DIR = Path(__file__).resolve().parents[1] / "sql" / "analysis"


@dataclass
class Table:
    title: str
    note: str
    columns: list[str]
    rows: list[tuple]


# (sql file, section title, one-line note on how to read it)
ANALYSES = [
    ("00_overview.sql", "Dataset", "Observation window and size."),
    ("01_repost_summary.sql", "Reposting cadence",
     "Roles seen under more than one posting_key. Gaps are days between one posting's "
     "first_seen and the next for the same (company, title_norm)."),
    ("02_repost_top_companies.sql", "Top 15 companies by reposted roles", ""),
    ("03_time_to_close.sql", "Time to close (days)",
     "Full-board postings with closed_at. Only closed postings, so long-lived open ones are not counted."),
    ("04_still_open.sql", "Share still open after 30, 60 and 90 days (%)",
     "Full-board postings observable for at least that long."),
    ("05_source_freshness.sql", "Source freshness",
     "lag = days from posted_at to first_seen after the first 7 days of the dataset; "
     "age_first_sight = same measure over all postings with a posted_at."),
    ("06_quality_checks.sql", "Timestamp checks", "Counts of odd timestamp orderings."),
    ("07_trend_weekly_new.sql", "New postings per week (fixed cohort)",
     "Cohort: companies polled from the first two weeks through the last week. "
     "The first 14 days are skipped as backlog."),
    ("08_trend_title_mix.sql", "Title mix of new postings by month (%)",
     "Same cohort. Keyword matches on the normalized title and location."),
    ("09_trend_open_postings.sql", "Open postings every 14 days (fixed cohort)",
     "Full boards only, split into the four companies that grew most and the rest. "
     "A posting never seen closing counts until a day after its last sighting."),
    ("10_trend_company_change.sql", "Change in open postings across the cohort",
     "Warm-up end versus the start of the final week. top4_delta is the four biggest growers combined."),
    ("11_trend_company_movers.sql", "Biggest growers and shrinkers", ""),
    ("12_weekday.sql", "Weekday published and first seen (%)", "US Eastern time."),
    ("13_trend_title_families.sql", "Title families rising and falling",
     "Same cohort. New postings in the first and second half of the trend window. Families need "
     "60+ postings across 5+ companies. top_company_share_pct is the largest single employer's share of the change."),
    ("14_posting_lifetime.sql", "How long postings stay up",
     "Share of full-board postings still up N days after first seen, among those watched at least N days."),
]


def run_query(
    conn: psycopg.Connection, filename: str, excluded: list[str] | None = None
) -> tuple[list[str], list[tuple]]:
    sql = (SQL_DIR / filename).read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(sql, {"excluded": list(excluded or [])})
        columns = [d.name for d in cur.description]
        return columns, cur.fetchall()


def run_analyses(conn: psycopg.Connection, excluded: list[str] | None = None) -> list[Table]:
    tables = []
    for filename, title, note in ANALYSES:
        columns, rows = run_query(conn, filename, excluded)
        tables.append(Table(title, note, columns, rows))
    return tables


def fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (float, Decimal)):
        return f"{float(value):.1f}"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def render_text(table: Table) -> str:
    cells = [[fmt(v) for v in row] for row in table.rows]
    widths = [
        max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(table.columns)
    ]
    lines = [table.title, "=" * len(table.title)]
    if table.note:
        lines.append(table.note)
    lines.append("  ".join(c.ljust(w) for c, w in zip(table.columns, widths)))
    lines.append("  ".join("-" * w for w in widths))
    for row in cells:
        lines.append("  ".join(v.ljust(w) for v, w in zip(row, widths)))
    return "\n".join(lines)


def render_markdown(table: Table) -> str:
    lines = [f"### {table.title}", ""]
    if table.note:
        lines += [table.note, ""]
    lines.append("| " + " | ".join(table.columns) + " |")
    lines.append("|" + "|".join(" --- " for _ in table.columns) + "|")
    for row in table.rows:
        lines.append("| " + " | ".join(fmt(v) for v in row) + " |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--markdown", action="store_true", help="print Markdown tables")
    parser.add_argument("--exclude-company", action="append", default=[], metavar="NAME",
                        help="leave this company out of every analysis (exact name, repeatable)")
    args = parser.parse_args()
    if not args.database_url:
        parser.error("set --database-url or DATABASE_URL")
    with psycopg.connect(args.database_url) as conn:
        tables = run_analyses(conn, args.exclude_company)
    render = render_markdown if args.markdown else render_text
    excluded = ", ".join(args.exclude_company) or "none"
    header = f"**Excluded companies:** {excluded}" if args.markdown else f"Excluded companies: {excluded}"
    sections = [header] + [render(t) for t in tables]
    print(("\n" * 2).join(sections))
    return 0


if __name__ == "__main__":
    sys.exit(main())
