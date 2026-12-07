-- Top 15 companies by number of role titles that appear under more than one posting_key.
-- Scope: postings from companies passed as --exclude-company are left out of every
-- analysis. The CTE shadows the table name, so the queries below read unchanged.
WITH postings AS (SELECT * FROM postings WHERE company <> ALL(%(excluded)s::text[])),
role_counts AS (
    SELECT company, title_norm, count(*) AS keys
    FROM postings
    GROUP BY company, title_norm
)
SELECT company,
       count(*) FILTER (WHERE keys > 1)         AS reposted_roles,
       count(*)                                 AS distinct_roles,
       sum(keys) FILTER (WHERE keys > 1)        AS postings_in_reposted_roles
FROM role_counts
GROUP BY company
HAVING count(*) FILTER (WHERE keys > 1) > 0
ORDER BY reposted_roles DESC, company
LIMIT 15;
