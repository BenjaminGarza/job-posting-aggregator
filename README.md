# job-posting-aggregator

A Python service that polls public company job boards, normalizes postings into one schema, tracks each posting from first seen to closed, and keeps a scored queue of fresh leads.

It runs against a watchlist of 316 employers across 10 applicant tracking systems (ATS). Every source is a public career site or public posting API, and no login is involved.

## What it does

- **Polls ten ATS families through one adapter interface:** Greenhouse, Lever, Ashby, SmartRecruiters, Remotive, Workday, Oracle HCM, Radancy TalentBrew, NEOGOV (government jobs) and USAJobs. Each adapter returns the same `Job` record.
- **Discovers endpoints.** It derives the API URL for each watchlist entry (board slug, Workday tenant/host/site, Oracle HCM host/site) and tests that it answers before polling.
- **Filters and checks eligibility.** Title keyword groups, location rules, required years of experience, posted pay ranges and required languages are all parsed from the description text. A role with "5+ years required" or "must reside in Canada" is filtered with a stated reason, not just ranked low.
- **Scores leads** against a profile file (`config/profile.example.yaml`): title group, skills overlap, experience fit and freshness decay.
- **Manages the lead lifecycle.** New, refreshed, expired (the posting disappeared from its board), and stale (older than 21 days, which is a hard maximum age).
- **Monitors health.** Per-endpoint backoff, parking for permanent failures, per-family rate budgets, a circuit breaker on HTTP 429, and alerts when a source quietly drops to zero postings.

## Architecture

```
config/sources.yaml ──> ats_discovery ──> runtime/ats_endpoints.json
                                              │
                                              v
                ┌──────────────────────── ats_poller ─────────────────────────┐
                │  per-family budgets · 429 breaker · backoff · parking       │
                │                                                             │
                │  ats_adapters (Greenhouse, Lever, Ashby, SmartRecruiters,   │
                │    Remotive, Workday, Oracle HCM, TalentBrew)               │
                │  ats_adapter_neogov · ats_adapter_usajobs                   │
                └──────────────┬──────────────────────────────────────────────┘
                               │ Job records
                               v
            ats_filters ──> eligibility ──> ats_scoring ──> ats_leads
                                                              │
         store.py (Postgres or JSON postings) <── ats_poller    │
         posting_presence (closed postings) <─────────────────┤
         source_health (silent zero-posting sources) <────────┤
                                                              v
                                            output/fresh_leads.{md,json}
```

`posting_text.py` holds the offline text tools: HTML to text, "posted vs reposted" parsing, applicant count parsing, and a check that rejects a description that has absorbed other listings from the page around it.

## Design notes

**Per-family rate budgets.** Workday and Oracle HCM tenants are expensive to crawl: one request per search page plus one per detail page. The poller polls at most 4 Workday tenants per run, chosen least-recently-polled first so every tenant gets covered over a few runs. Each tenant also has a 12-hour minimum interval. Oracle HCM and NEOGOV have their own budgets and state keys.

**A breaker per family.** One HTTP 429 or 403, or a non-JSON body where JSON was expected, from any Workday tenant trips a 6-hour cooldown for the whole Workday family. Rate limiting tends to happen per platform, not per tenant, so continuing to the next tenant only makes it worse. The breakers are independent: a Workday cooldown does not stop Oracle HCM polling, and the reverse is also true (both are covered by tests).

**Telling permanent failures from transient ones.** A 404 or 410 counts toward parking: after 6 consecutive permanent failures the endpoint is parked for review instead of being retried forever. Network errors and 5xx responses back off but never park. A success resets everything.

**Description contamination.** Scraping the largest text block on a board page often captures the search results list instead of the posting. In the private pipeline this project came from, that happened to 17 of 17 LinkedIn captures and 18 of 30 ZipRecruiter captures before the fix. `description_noise` is the check that came out of that: a description that contains other listings' cards is rejected, never scored.

**Freshness with a hard cap.** Scores decay with posting age, and anything past 21 days drops out of the fresh queue no matter how well it scores.

## Running it

```
python -m pip install -r requirements.txt
python -m pytest                                   # offline test suite
python aggregator/ats_poller.py --refresh-endpoints --bootstrap   # discover, then baseline
python aggregator/ats_poller.py                    # incremental poll
python aggregator/ats_poller.py --show-leads
```

`--company <text>` (repeatable) restricts a run to matching employers, and `--limit N` caps discovery for a quick check. Set `AGGREGATOR_USER_AGENT` to identify your client. USAJobs needs `USAJOBS_API_KEY` and `USAJOBS_USER_AGENT` (a free key from developer.usajobs.gov).

To use your own profile and eligibility rules, copy `config/profile.example.yaml` to `config/profile.yaml` and `config/eligibility.example.yaml` to `config/eligibility.yaml`. Both copies are gitignored.

### Storage

Every poll also records postings in a store (`aggregator/store.py`): one row per posting with `first_seen`, `last_seen` and `closed_at`. With `DATABASE_URL` set it writes to Postgres (`docker compose up -d`, schema in `sql/schema.sql`); without it, it writes `runtime/postings.json` with the same rules. A posting missing from a full board is closed, a posting missing from a keyword-scoped slice never is, and a posting that returns is reopened. A store failure is logged and counted as `store_errors` in the run summary, and the JSON state path keeps going. Set `TEST_DATABASE_URL` to run the store tests against Postgres too.

### Sample run

Discovery and a bootstrap poll over five boards from the watchlist (2026-12-07):

```
Airtable      greenhouse  ok     9 postings
Asana         greenhouse  ok   111 postings
Cloudflare    greenhouse  ok   539 postings
Contentsquare lever       ok    28 postings
Aircall       lever       HTTP 404 (board moved off Lever)
run complete: checked=4 fetched_jobs=687 errors=1
```

On the next run the dead Aircall board was reported as a stuck endpoint, which is how the watchlist gets corrected.

## Tests

`python -m pytest` runs the offline suite. It covers the Workday, Oracle HCM, NEOGOV and USAJobs adapters against saved responses, the poller's budgets, breakers, backoff and parking, eligibility parsing regressions (company-age years vs required years, pay ranges, senior titles), lead lifecycle and scoring, posting presence, source health, and atomic file writes.

`scripts/check_public.py` is a publish gate, wired as a pre-commit hook (`git config core.hooksPath .githooks`). It fails the commit if any file holds personal data or private paths.

## How this was built

This repo is a curated, public snapshot of the data-collection side of a larger personal job search pipeline. The code was written with AI coding agents (Claude Code and Codex). I designed the architecture, set the rules the system enforces (eligibility gates, the 21-day cap, fail-closed capture, per-family rate budgets), and did the debugging against live sources. That meant reading the 429s, the contaminated descriptions and the dead boards, and deciding what each fix should be. The parts of the private pipeline that deal with my own documents and accounts are not included.
