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
-- Title family: the title up to the first comma, " - " or "(", with level words and
-- numbers removed, so "Senior Software Engineer II, Payments" is "software engineer".
fam AS (
    SELECT c.company, c.first_seen,
           trim(regexp_replace(regexp_replace(regexp_replace(
               split_part(split_part(split_part(c.title_norm, ',', 1), ' - ', 1), '(', 1),
               '\m(senior|sr|staff|principal|lead|junior|jr|associate|entry level|mid level|i|ii|iii|iv|v|1|2|3|4)\M', ' ', 'g'),
               '[^a-z0-9/&+ ]', ' ', 'g'), '\s+', ' ', 'g')) AS family,
           c.first_seen < b.warm_end + (b.tail_start - b.warm_end) / 2 AS early
    FROM c, bounds b
    WHERE c.first_seen < b.tail_start
),
by_company AS (
    SELECT family, company, count(*) FILTER (WHERE early) AS a, count(*) FILTER (WHERE NOT early) AS b
    FROM fam WHERE family <> '' GROUP BY family, company
),
t AS (
    SELECT family, sum(a) AS first_half, sum(b) AS second_half, count(*) AS companies,
           -- the largest single company's share of the change, to spot one employer driving it
           round(100.0 * max(abs(b - a)) / nullif(abs(sum(b) - sum(a)), 0), 0) AS top_company_share_pct
    FROM by_company GROUP BY family
    HAVING sum(a) + sum(b) >= 60 AND count(*) >= 5
),
ranked AS (
    SELECT *, (second_half + 5.0) / (first_half + 5) AS ratio FROM t
)
-- New postings per title family in the first and second half of the trend window
-- (smoothed ratio, so a family going from 1 to 3 does not top the list).
(SELECT 'rising' AS direction, family, first_half, second_half,
        round(100.0 * (second_half - first_half) / first_half, 0) AS change_pct, companies, top_company_share_pct
 FROM ranked ORDER BY ratio DESC, family LIMIT 10)
UNION ALL
(SELECT 'falling', family, first_half, second_half,
        round(100.0 * (second_half - first_half) / first_half, 0), companies, top_company_share_pct
 FROM ranked ORDER BY ratio ASC, family LIMIT 10);
