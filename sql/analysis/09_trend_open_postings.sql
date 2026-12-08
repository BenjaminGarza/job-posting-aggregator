-- Trends over a fixed cohort, so a growing watchlist does not read as growing hiring.
-- Warm-up: the first 14 days of the dataset are mostly backlog found on first poll, so
-- trend counts start after it. Cohort: companies first seen inside the warm-up and still
-- seen in the last 7 days. Companies passed as --exclude-company are left out.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
bounds AS (
    SELECT min(first_seen) + interval '14 days' AS warm_end,
           max(last_seen) - interval '7 days'   AS tail_start,
           max(last_seen)                        AS data_end
    FROM postings
),
cohort AS (
    SELECT p.company
    FROM postings p, bounds b
    GROUP BY p.company, b.warm_end, b.tail_start
    HAVING min(p.first_seen) < b.warm_end AND max(p.last_seen) >= b.tail_start
),
c AS (
    SELECT p.* FROM postings p JOIN cohort USING (company), bounds b
    WHERE p.first_seen >= b.warm_end
),
company_open AS (
    SELECT p.company,
           count(*) FILTER (WHERE p.first_seen <= b.warm_end
                            AND coalesce(p.closed_at, p.last_seen + interval '1 day') > b.warm_end) AS open_start,
           count(*) FILTER (WHERE p.first_seen <= b.tail_start
                            AND coalesce(p.closed_at, p.last_seen + interval '1 day') > b.tail_start) AS open_end
    FROM postings p JOIN cohort USING (company), bounds b
    WHERE NOT p.partial_board
    GROUP BY p.company
),
top4 AS (
    SELECT company FROM company_open ORDER BY open_end - open_start DESC, company LIMIT 4
)
-- Postings up on the cohort's full boards every 14 days, split into the four companies
-- that grew the most and everyone else. A posting counts from first_seen until closed_at,
-- or until a day after its last sighting if it was never seen closing.
SELECT d::date AS as_of,
       count(*) FILTER (WHERE p.company IN (SELECT company FROM top4))     AS top4_open,
       count(*) FILTER (WHERE p.company NOT IN (SELECT company FROM top4)) AS others_open,
       count(*) AS open_postings
FROM bounds b
CROSS JOIN LATERAL generate_series(b.warm_end, b.tail_start, interval '14 days') AS d
JOIN postings p ON p.first_seen <= d
               AND coalesce(p.closed_at, p.last_seen + interval '1 day') > d
               AND NOT p.partial_board
JOIN cohort USING (company)
GROUP BY 1
ORDER BY 1;
