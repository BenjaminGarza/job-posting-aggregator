-- Share of full-board postings still open N days after they started.
-- A posting only counts toward N once it has been observable for N days
-- (start + N days <= end of the dataset); otherwise a young open posting
-- would look like a survivor. Same start rule and same first-2-days exclusion
-- as 03_time_to_close.sql.
-- Lost-track rule: a posting with no closed_at is open at N days only if it was
-- actually seen at or after start + N days (last_seen >= start + N). If its
-- last_seen is before start + N and it has no closed_at, we lost track of it
-- (its source stopped being polled), so it is censored and left out of that
-- N's denominator instead of being counted as still open.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
bounds AS (
    SELECT min(first_seen) AS t0, max(last_seen) AS t_end FROM postings
),
base AS (
    SELECT p.ats,
           COALESCE(p.posted_at, p.first_seen) AS started,
           p.closed_at,
           p.last_seen,
           b.t_end
    FROM postings p, bounds b
    WHERE NOT p.partial_board
      AND NOT (p.posted_at IS NULL AND p.first_seen < b.t0 + interval '2 days')
      AND (p.closed_at IS NULL OR p.closed_at >= COALESCE(p.posted_at, p.first_seen))
),
flags AS (
    -- obsN: old enough to judge at N days and not censored (see lost-track rule above)
    SELECT ats,
           started + interval '30 days' <= t_end
               AND NOT (closed_at IS NULL AND last_seen < started + interval '30 days') AS obs30,
           started + interval '60 days' <= t_end
               AND NOT (closed_at IS NULL AND last_seen < started + interval '60 days') AS obs60,
           started + interval '90 days' <= t_end
               AND NOT (closed_at IS NULL AND last_seen < started + interval '90 days') AS obs90,
           -- open at N days = closed after N days, or seen alive at or after N days
           (closed_at > started + interval '30 days' OR (closed_at IS NULL AND last_seen >= started + interval '30 days')) AS open30,
           (closed_at > started + interval '60 days' OR (closed_at IS NULL AND last_seen >= started + interval '60 days')) AS open60,
           (closed_at > started + interval '90 days' OR (closed_at IS NULL AND last_seen >= started + interval '90 days')) AS open90
    FROM base
)
SELECT ats,
       count(*) FILTER (WHERE obs30) AS n_30,
       round(100.0 * count(*) FILTER (WHERE obs30 AND open30) / NULLIF(count(*) FILTER (WHERE obs30), 0), 1) AS open_30_pct,
       count(*) FILTER (WHERE obs60) AS n_60,
       round(100.0 * count(*) FILTER (WHERE obs60 AND open60) / NULLIF(count(*) FILTER (WHERE obs60), 0), 1) AS open_60_pct,
       count(*) FILTER (WHERE obs90) AS n_90,
       round(100.0 * count(*) FILTER (WHERE obs90 AND open90) / NULLIF(count(*) FILTER (WHERE obs90), 0), 1) AS open_90_pct
FROM (
    SELECT 0 AS ord, 'ALL' AS ats, obs30, obs60, obs90, open30, open60, open90 FROM flags
    UNION ALL
    SELECT 1, ats, obs30, obs60, obs90, open30, open60, open90 FROM flags
) f
GROUP BY ord, ats
ORDER BY ord, count(*) DESC, ats;
