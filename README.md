# job-posting-aggregator

A Python service that polls public company job boards, normalizes postings into one schema, tracks each posting from first seen to closed, and keeps a scored queue of fresh leads.

It runs against a watchlist of 316 employers across 10 applicant tracking systems (ATS). Every source is a public career site or public posting API, and no login is involved.

## What it does

- **Polls ten ATS families through one adapter interface:** Greenhouse, Lever, Ashby, SmartRecruiters, Remotive, Workday, Oracle HCM, Radancy TalentBrew, NEOGOV (government jobs) and USAJobs. Each adapter returns the same `Job` record.
- **Discovers endpoints.** It derives the API URL for each watchlist entry (board slug, Workday tenant/host/site, Oracle HCM host/site) and tests that it answers before polling.
- **Filters and checks eligibility.** Title keyword groups, location rules, required years of experience, posted pay ranges and required languages are all parsed from the description text. A role with "5+ years required" or "must reside in Canada" is filtered with a stated reason, not just ranked low.
- **Scores leads** against a profile file (`config/profile.example.yaml`): title group, skills overlap, experience fit and freshness decay.
- **Manages the lead lifecycle.** New, refreshed, expired (the posting disappeared from its board), and stale (older than 21 days, which is a hard maximum age).
- **Grades leads with an LLM (optional).** A three-stage grader reads each posting, matches it to a resume, and code checks every quote the model gives (see [LLM grading](#llm-grading-optional)).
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

### Demo

`make demo` starts Postgres, polls the five boards in `config/sources.demo.yaml` into it, and runs the analyses. Without `make` (on Windows, for example):

```
docker compose up -d --wait
set DATABASE_URL=postgresql://aggregator:aggregator@localhost:5433/aggregator
set AGGREGATOR_SOURCES=config/sources.demo.yaml
python aggregator/ats_poller.py --refresh-endpoints --bootstrap
python scripts/analyze.py
```

`scripts/import_state.py runtime/poller_state.json --sources config/sources.yaml` loads a poller's whole JSON history into Postgres. `scripts/analyze.py --exclude-company NAME` (repeatable) leaves a source out of every analysis.

### LLM grading (optional)

`aggregator/llm_grader.py` grades leads against a resume with any OpenAI-compatible chat API (`LLM_API_URL`, `LLM_API_KEY`, `LLM_MODEL`). It runs in three stages:

1. **Extract.** The model reads only the posting and lists its requirements as structured data: kind (years, degree, skill, language, ...), required or preferred, and which ones are core to the job.
2. **Match.** The model compares the resume to each requirement and must quote the resume as evidence. Code then checks every quote: normalized for case, punctuation and whitespace, it has to appear in the resume as whole words. A quote that is not there turns the match into "not met", so an invented quote can never raise a grade.
3. **Decide, then judge.** Code grades the clear cases: no US work, a senior title, a required degree or language the profile lacks, too large a years gap, or two core requirements missed is "poor"; every required item met with no gap is "strong". Only the rest go to the model as judge, and code still caps its answer (a missed core requirement caps it at long shot, needed relocation caps it at plausible).

Any malformed model output or API failure becomes grade "error" with the reason, never a guess. A lead whose full description is missing is left ungraded rather than graded from a truncated excerpt.

```
cp config/resume.example.md config/resume.md      # your resume; gitignored
python aggregator/llm_grader.py                    # grade the fresh queue
python aggregator/llm_grader.py --registry --limit 10   # grade any registry lead, fresh or not
```

A live run over the 16 leads from the demo boards, graded against the invented resume in `config/resume.example.md` with DeepSeek: code decided 9 (postings in Dublin, Vancouver, Korea and Bengaluru, a senior title, a three-year gap, two core misses), the judge decided 6 (2 plausible, 2 long shot, 2 poor), and 1 came back as an error because the model put a degree level on a non-degree requirement. The first version of the extract prompt listed "willingness to learn Rust" as a requirement, which no resume can show, and it sank a lead on its own; the prompt now leaves out attitudes and soft traits.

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

## What six months of data showed

I imported my own poller's history into Postgres: 228,990 postings from 325 companies, first seen between 2026-05-30 and 2026-12-07. The queries are in `sql/analysis/`. "Closed" means the posting disappeared from its employer's board, which is not the same as filled.

**One source distorted everything at first.** The first pass said the median posting closed in 7.6 days, and Lever postings almost all closed at exactly 7 days. That looked like a collector bug. The cause was one company: Jobgether, itself a job aggregator, accounted for 107,231 of the 112,204 Lever rows and rotates its listings about weekly. The numbers below exclude it (`--exclude-company Jobgether`).

**Postings stay up a long time.** The median closed posting was up for 42 days (middle half: 17 to 67 days). By platform: Lever 64, Greenhouse 55, Ashby 49, SmartRecruiters 26. Among postings that could be watched for long enough, 74% were still up after 30 days, 47% after 60 and 39% after 90. For Greenhouse boards those shares were 83%, 66% and 53%.

**Roles get reposted.** 17,164 of 75,506 distinct (company, title) pairs appeared under more than one job id. Many of those are several openings posted the same day. Leaving same-day duplicates out, the median gap before the same title appears again is 19 days.

**Most boards are fresh, some are not.** For Greenhouse, Ashby and SmartRecruiters, the median posting was first seen about 0.1 days (a few hours) after its published date, and Workday was at 0.7 days. Oracle HCM posting dates were already 13 days old when first seen. Sources added partway through the window count their existing backlog here, so this number is an upper bound.

**Losing track is its own state.** 18,716 postings were never seen closing, because their source stopped being polled (the board moved or was dropped). The analyses treat them as censored at their last sighting rather than as still open. Before that fix, SmartRecruiters looked like a third of its postings were still up after 90 days; the real figure was under 4%.

### Trends

The watchlist grew during the window, so a raw count of postings over time mostly measures how many boards were being polled. The trend queries (`sql/analysis/07` to `13`) use a fixed cohort instead: the 186 companies polled from the first two weeks through the final week. They skip the first 14 days, when most postings found were the backlog already up on first poll.

**New postings were flat, and open postings crept up.** The cohort posted about 1,800 to 2,000 new roles a week from mid-June to mid-November, with no upward or downward trend. The busiest week was the one before Thanksgiving (2,278), and Thanksgiving week itself fell to 1,245, about a third below normal.

```mermaid
xychart-beta
    title "New postings per week, 186-company cohort"
    x-axis ["Jun 15", "Jun 22", "Jun 29", "Jul 6", "Jul 13", "Jul 20", "Jul 27", "Aug 3", "Aug 10", "Aug 17", "Aug 24", "Aug 31", "Sep 7", "Sep 14", "Sep 21", "Sep 28", "Oct 5", "Oct 12", "Oct 19", "Oct 26", "Nov 2", "Nov 9", "Nov 16", "Nov 23", "Nov 30"]
    y-axis "New postings" 0 --> 2400
    line [1746, 1893, 1627, 1909, 1833, 1961, 1753, 1893, 1825, 1803, 1752, 1860, 1653, 1934, 1989, 1812, 1991, 1850, 1915, 1807, 2060, 2034, 2278, 1245, 1568]
```

The number of open postings on those boards rose 8% over the window, from 15,992 to 17,309.

```mermaid
xychart-beta
    title "Open postings, 186-company cohort (axis starts at 15,000)"
    x-axis ["Jun 13", "Jun 27", "Jul 11", "Jul 25", "Aug 8", "Aug 22", "Sep 5", "Sep 19", "Oct 3", "Oct 17", "Oct 31", "Nov 14", "Nov 28"]
    y-axis "Open postings" 15000 --> 18000
    line [15992, 16159, 16201, 16448, 16532, 16676, 16605, 17059, 17107, 17269, 17341, 17473, 17328]
```

**Four companies account for all of the growth.** 67 companies ended with more open postings than they started with and 101 ended with fewer. ServiceNow, Cloudflare, Stripe and Anthropic together added 1,393 open postings, more than the cohort's whole net gain of 1,317. The other 182 companies combined ended slightly below where they started.

```mermaid
xychart-beta
    title "Change in open postings, mid-June to end of November"
    x-axis ["ServiceNow", "Cloudflare", "Stripe", "Anthropic", "Qualtrics", "Formlabs"]
    y-axis "Added postings" 0 --> 600
    bar [537, 347, 269, 240, 130, 116]
```

**About half of postings are gone by eight weeks, and about a third never seem to come down.** The share of postings still up drops steadily for the first two months (76% at four weeks, 49% at eight) and then flattens: 39% were still up at 13 weeks and 36% at 18. Postings that stay up for months are probably evergreen roles that a company keeps open all year, though the data cannot tell those apart from roles that are slow to fill. This curve counts every full board, not only the cohort, and uses the same lost-track rule as above.

```mermaid
xychart-beta
    title "Share of postings still up, by days since posted"
    x-axis "Days since posted" ["0", "7", "14", "21", "28", "35", "42", "49", "56", "63", "70", "77", "84", "91", "98", "105", "112", "119", "126"]
    y-axis "Still up (%)" 0 --> 100
    line [100, 93.4, 87.4, 82.0, 76.2, 70.9, 66.1, 56.3, 49.1, 46.3, 43.9, 41.9, 40.3, 39.0, 38.0, 37.0, 36.2, 35.9, 35.6]
```

**Security engineers and recruiters rose; backend, DevOps and sales prospecting roles fell.** Titles are grouped into families (level words, numbers and team suffixes removed, so "Senior Software Engineer II, Payments" counts as "software engineer"), and each family's new postings are compared between the first and second half of the window, which had nearly equal totals (21,907 and 22,568). The table keeps families with at least 60 postings across 5 or more companies, and leaves out changes where one employer made up more than half of the swing (that dropped "analyst", which rose 250% almost entirely at one company).

| Rising | First half | Second half | Change | Companies |
| --- | ---: | ---: | ---: | ---: |
| security engineer | 59 | 99 | +68% | 40 |
| strategic account executive | 81 | 126 | +56% | 27 |
| recruiter | 39 | 61 | +56% | 30 |

| Falling | First half | Second half | Change | Companies |
| --- | ---: | ---: | ---: | ---: |
| backend engineer | 110 | 55 | -50% | 20 |
| sales development representative | 107 | 61 | -43% | 49 |
| devops engineer | 41 | 27 | -34% | 24 |
| electrical engineer | 37 | 27 | -27% | 9 |
| commercial account executive | 62 | 49 | -21% | 16 |
| solution architect | 35 | 28 | -20% | 9 |
| business development representative | 109 | 90 | -17% | 44 |

Sales development and business development representatives are the entry-level prospecting roles on a sales team, and both fell across more than 40 companies each. Half a year is short, and a title family is a rough grouping, so read these as what this watchlist did, not as the job market.

**The title mix barely moved.** Month by month, titles naming AI or ML stayed near 6% of new postings (drifting from 6.3% to 5.5%), senior, staff, principal and lead titles stayed between 27% and 31%, entry-level titles went from 5% to about 7%, engineering titles held near 23%, and locations saying "remote" held near 22%. These are keyword matches on titles, not a real classification, and six months is a short window.

**Employers publish on weekdays.** 94% of published dates fall Monday through Friday.

## Tests

`python -m pytest` runs the offline suite. With `TEST_DATABASE_URL` set, the store and analysis tests also run against Postgres, each in a throwaway schema. The suite covers the Workday, Oracle HCM, NEOGOV and USAJobs adapters against saved responses, the poller's budgets, breakers, backoff and parking, eligibility parsing regressions (company-age years vs required years, pay ranges, senior titles), lead lifecycle and scoring, posting presence, source health, and atomic file writes.

`scripts/check_public.py` is a publish gate, wired as a pre-commit hook (`git config core.hooksPath .githooks`). It fails the commit if any file holds personal data or private paths.

## How this was built

This repo is a curated, public snapshot of the data-collection side of a larger personal job search pipeline. The code was written with AI coding agents (Claude Code and Codex). I designed the architecture, set the rules the system enforces (eligibility gates, the 21-day cap, fail-closed capture, per-family rate budgets), and did the debugging against live sources. That meant reading the 429s, the contaminated descriptions and the dead boards, and deciding what each fix should be. The parts of the private pipeline that deal with my own documents and accounts are not included.
