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
)
-- The six companies whose open postings grew most and the six that shrank most.
(SELECT company, open_start, open_end, open_end - open_start AS delta
 FROM company_open ORDER BY delta DESC, company LIMIT 6)
UNION ALL
(SELECT company, open_start, open_end, open_end - open_start AS delta
 FROM company_open ORDER BY delta ASC, company LIMIT 6);
