-- Reposting cadence: the same (company, title_norm) under more than one posting_key.
-- Partial-board rows count here as sightings: a repost is a new key appearing,
-- which does not depend on whether absence can be trusted to mean "closed".
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
ordered AS (
    -- gap to the previous posting of the same role, by first_seen
    SELECT company, title_norm,
           first_seen - lag(first_seen) OVER (
               PARTITION BY company, title_norm ORDER BY first_seen, posting_key
           ) AS gap
    FROM postings
),
gaps AS (
    SELECT EXTRACT(EPOCH FROM gap)::float8 / 86400.0 AS days
    FROM ordered
    WHERE gap IS NOT NULL
),
role_counts AS (
    SELECT company, title_norm, count(*) AS keys
    FROM postings
    GROUP BY company, title_norm
)
SELECT (SELECT count(*) FROM role_counts)                       AS distinct_roles,
       (SELECT count(*) FROM role_counts WHERE keys > 1)        AS reposted_roles,
       count(*)                                                 AS gaps,
       percentile_cont(0.25) WITHIN GROUP (ORDER BY days)       AS p25_days,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY days)       AS median_days,
       percentile_cont(0.75) WITHIN GROUP (ORDER BY days)       AS p75_days,
       -- gaps under one day are usually several openings of the same title
       -- at once, not a repost, so the cadence is shown without them too
       count(*) FILTER (WHERE days < 1)                         AS same_day_gaps,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY days) FILTER (WHERE days >= 1)
                                                                AS median_days_over_1d
FROM gaps;
