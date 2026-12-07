-- Day of week a posting was published (posted_at, US Eastern) and first seen by the poller.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
pub AS (
    SELECT extract(isodow FROM posted_at AT TIME ZONE 'America/New_York')::int AS dow, count(*) AS n
    FROM postings WHERE posted_at IS NOT NULL GROUP BY 1
),
seen AS (
    SELECT extract(isodow FROM first_seen AT TIME ZONE 'America/New_York')::int AS dow, count(*) AS n
    FROM postings GROUP BY 1
)
SELECT to_char(date '2024-01-01' + (d.dow - 1), 'Dy') AS weekday,
       round(100.0 * coalesce(pub.n, 0) / nullif((SELECT sum(n) FROM pub), 0), 1)   AS published_pct,
       round(100.0 * coalesce(seen.n, 0) / nullif((SELECT sum(n) FROM seen), 0), 1) AS first_seen_pct
FROM generate_series(1, 7) AS d(dow)
LEFT JOIN pub USING (dow)
LEFT JOIN seen USING (dow)
ORDER BY d.dow;
