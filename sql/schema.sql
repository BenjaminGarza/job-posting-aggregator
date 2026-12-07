-- One row per posting the aggregator has ever seen.
--
-- posting_key is "<company>:<ats job id>", the same key the poller's JSON
-- state uses, so a JSON state file can be imported without remapping.
-- A posting that disappears from its board gets closed_at set; if it comes
-- back, the upsert clears closed_at again.

CREATE TABLE IF NOT EXISTS postings (
    posting_key       text PRIMARY KEY,
    company           text        NOT NULL,
    ats               text        NOT NULL,
    ats_job_id        text        NOT NULL,
    title             text        NOT NULL,
    -- lowercased, whitespace-collapsed title: lets the analysis spot the same
    -- role reposted under a new job id
    title_norm        text        NOT NULL,
    location          text        NOT NULL DEFAULT '',
    department        text        NOT NULL DEFAULT '',
    url               text        NOT NULL DEFAULT '',
    -- when the employer says it was published; NULL when the board does not say
    posted_at         timestamptz,
    first_seen        timestamptz NOT NULL,
    last_seen         timestamptz NOT NULL,
    closed_at         timestamptz,
    -- keyword-scoped sources (Workday, Oracle HCM, NEOGOV, USAJobs searches)
    -- only show a slice of the board, so absence there never closes a posting
    partial_board     boolean     NOT NULL DEFAULT false,
    -- sha1 of the description text, to tell an edited posting from an unchanged one
    description_hash  text,
    CHECK (last_seen >= first_seen)
);

CREATE INDEX IF NOT EXISTS postings_company_title_idx ON postings (company, title_norm);
CREATE INDEX IF NOT EXISTS postings_open_idx ON postings (company) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS postings_ats_idx ON postings (ats);

-- the analyses scan and bucket by these timestamps
CREATE INDEX IF NOT EXISTS postings_first_seen_idx ON postings (first_seen);
CREATE INDEX IF NOT EXISTS postings_closed_at_idx ON postings (closed_at);
