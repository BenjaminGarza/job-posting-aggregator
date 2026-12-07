-- Time to close, full-board postings only: absence on a partial (keyword-scoped)
-- board never means closed, so those rows are left out.
-- Days run from COALESCE(posted_at, first_seen) to closed_at.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
bounds AS (
    SELECT min(first_seen) AS t0 FROM postings
),
closed AS (
    SELECT p.ats,
           EXTRACT(EPOCH FROM (p.closed_at - COALESCE(p.posted_at, p.first_seen)))::float8 / 86400.0 AS days
    FROM postings p, bounds b
    WHERE NOT p.partial_board
      AND p.closed_at IS NOT NULL
      -- Postings first seen in the first 2 days of the dataset with no posted_at
      -- were already open when collection began, so their real start is unknown
      -- and first_seen would understate their lifetime. Postings with a posted_at
      -- keep a known start and stay in.
      AND NOT (p.posted_at IS NULL AND p.first_seen < b.t0 + interval '2 days')
),
valid AS (
    -- a close before the start is bad data (see 06_quality_checks.sql), not a lifetime
    SELECT * FROM closed WHERE days >= 0
)
SELECT ats, n, p25_days, median_days, p75_days
FROM (
    SELECT 0 AS ord, 'ALL' AS ats, count(*) AS n,
           percentile_cont(0.25) WITHIN GROUP (ORDER BY days) AS p25_days,
           percentile_cont(0.50) WITHIN GROUP (ORDER BY days) AS median_days,
           percentile_cont(0.75) WITHIN GROUP (ORDER BY days) AS p75_days
    FROM valid
    UNION ALL
    SELECT 1, ats, count(*),
           percentile_cont(0.25) WITHIN GROUP (ORDER BY days),
           percentile_cont(0.50) WITHIN GROUP (ORDER BY days),
           percentile_cont(0.75) WITHIN GROUP (ORDER BY days)
    FROM valid
    GROUP BY ats
) t
ORDER BY ord, n DESC, ats;
