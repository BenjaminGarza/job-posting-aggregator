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
)
-- Monthly share of new postings by title keywords (word matches on title_norm).
SELECT to_char(first_seen, 'YYYY-MM') AS month,
       count(*) AS new_postings,
       round(100.0 * avg((title_norm ~ '\m(ai|ml|machine learning|llm|genai|generative|agentic)\M')::int), 1) AS ai_title_pct,
       round(100.0 * avg((title_norm ~ '\m(senior|sr|staff|principal|lead)\M')::int), 1) AS senior_title_pct,
       round(100.0 * avg((title_norm ~ '\m(junior|jr|entry|associate|intern|internship|new grad|graduate|apprentice)\M')::int), 1) AS junior_title_pct,
       round(100.0 * avg((title_norm ~ '\m(engineer|developer|swe|sre|devops)\M')::int), 1) AS engineering_title_pct,
       round(100.0 * avg((location ~* 'remote')::int), 1) AS remote_location_pct
FROM c
GROUP BY 1
ORDER BY 1;
