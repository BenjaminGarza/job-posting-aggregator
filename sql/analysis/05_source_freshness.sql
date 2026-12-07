-- Source freshness per ATS.
--   posted_pct     : share of all postings that carry a posted_at at all
--   lag_*          : days from posted_at to first_seen, only for postings first
--                    seen after the first 7 days of the dataset, so the initial
--                    backfill (everything already on the boards) does not dominate.
--                    This is how long after publication the aggregator saw it.
--   age_first_sight: median age of a posting at first sight, over ALL postings
--                    with a posted_at, backfill included. It shows how old the
--                    boards' content was when polling began plus afterwards.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
bounds AS (
    SELECT min(first_seen) AS t0 FROM postings
),
base AS (
    SELECT p.ats,
           p.posted_at IS NOT NULL AS has_posted,
           CASE WHEN p.posted_at IS NOT NULL
                THEN EXTRACT(EPOCH FROM (p.first_seen - p.posted_at))::float8 / 86400.0
           END AS age_days,
           p.first_seen >= b.t0 + interval '7 days' AS after_backfill
    FROM postings p, bounds b
)
SELECT ats,
       count(*)                                                    AS postings,
       round(100.0 * count(*) FILTER (WHERE has_posted) / count(*), 1) AS posted_pct,
       count(*) FILTER (WHERE has_posted AND after_backfill)       AS lag_n,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY age_days) FILTER (WHERE after_backfill) AS lag_median_days,
       percentile_cont(0.75) WITHIN GROUP (ORDER BY age_days) FILTER (WHERE after_backfill) AS lag_p75_days,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY age_days)      AS age_first_sight_median_days
FROM base
GROUP BY ats
ORDER BY postings DESC, ats;
