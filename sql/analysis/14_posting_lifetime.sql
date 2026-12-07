-- How long postings stay up: share of full-board postings still up N days after they
-- started, weekly from 0 to 126 days (past that the sample is small and skews to the oldest postings). Same rules as 04_still_open.sql: start is posted_at
-- when the board gives one, else first_seen; a posting counts toward N only once the
-- dataset covers start + N days; a posting with no closed_at whose last sighting is before
-- start + N was lost track of, so it is left out at that N instead of counted as up.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
bounds AS (
    SELECT min(first_seen) AS t0, max(last_seen) AS t_end FROM postings
),
base AS (
    SELECT COALESCE(p.posted_at, p.first_seen) AS started, p.closed_at, p.last_seen, b.t_end
    FROM postings p, bounds b
    WHERE NOT p.partial_board
      AND NOT (p.posted_at IS NULL AND p.first_seen < b.t0 + interval '2 days')
      AND (p.closed_at IS NULL OR p.closed_at >= COALESCE(p.posted_at, p.first_seen))
)
SELECT d AS day,
       count(*) AS observable,
       round(100.0 * avg((closed_at > started + make_interval(days => d)
                          OR (closed_at IS NULL AND last_seen >= started + make_interval(days => d)))::int), 1)
           AS still_up_pct
FROM generate_series(0, 126, 7) AS d
JOIN base ON started + make_interval(days => d) <= t_end
         AND NOT (closed_at IS NULL AND last_seen < started + make_interval(days => d))
GROUP BY d
ORDER BY d;
