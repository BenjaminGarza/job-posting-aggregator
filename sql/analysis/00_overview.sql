-- Dataset shape, so every other table can be read against the observation window.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[]))
SELECT count(*)                                   AS postings,
       count(*) FILTER (WHERE partial_board)      AS partial_board,
       count(*) FILTER (WHERE closed_at IS NOT NULL) AS closed,
       count(DISTINCT company)                    AS companies,
       min(first_seen)::date                      AS first_seen_min,
       max(last_seen)::date                       AS last_seen_max,
       -- lost track: full-board, never closed, but last seen more than 3 days
       -- before the end of the dataset (the source stopped being polled)
       count(*) FILTER (WHERE NOT partial_board AND closed_at IS NULL
                          AND last_seen < (SELECT max(last_seen) FROM postings) - interval '3 days')
                                                  AS lost_track
FROM postings;
