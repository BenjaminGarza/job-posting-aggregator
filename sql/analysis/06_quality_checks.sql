-- Timestamp sanity counts, so odd values are visible instead of silently shaping the stats.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[]))
SELECT count(*) FILTER (WHERE closed_at IS NOT NULL
                          AND closed_at < COALESCE(posted_at, first_seen))  AS closed_before_start,
       count(*) FILTER (WHERE closed_at IS NOT NULL
                          AND closed_at < first_seen)                       AS closed_before_first_seen,
       count(*) FILTER (WHERE posted_at > first_seen)                       AS posted_after_first_seen,
       count(*) FILTER (WHERE posted_at > first_seen + interval '1 day')    AS posted_over_1d_after_first_seen,
       count(*) FILTER (WHERE closed_at IS NOT NULL
                          AND closed_at > last_seen + interval '1 day')     AS closed_over_1d_after_last_seen
FROM postings;
