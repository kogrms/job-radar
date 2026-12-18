# Agent log

Mistakes made by the coding agent (Claude Code), how they were caught, and what changed afterwards.
Raw material for the "how I work with coding agents" interview story.

Format: date — what happened — how it was caught — fix — rule going forward.

## Review scoreboard

One row per independent review; counts from the review tables below. **Escaped** = a defect found later in
code that this review had passed (live run, owner, a later review). It is the number that says where review
is weak: an area that keeps escaping gets its own reviewer lens. Pre-review catches (tests, live runs before
the review) are not escapes.

| Date | PR | Reviewer | Findings | Real bugs | Test gaps | Design / NIT | False alarms | Escaped later |
|---|---|---|---|---|---|---|---|---|
| 2026-11-11 | 2 storage | Sonnet 5.5 | 11 | 3 | 4 | 4 | 0 | 0 known |
| 2026-11-11 | 3 ATS collectors | Sonnet 5.5 | 10 | 3 | 3 | 4 | 0 | 0 known |
| 2026-11-11 | 3b Himalayas | Sonnet 5.5 | 9 | 4 | 4 | 1 | 0 | 0 known |
| 2026-11-16 | 5 eligibility rules | Sonnet 5.5 | 13 | 9 | 1 | 3 | 0 | 0 known |
| 2026-11-16 | 6 step pipeline | Sonnet 5.5 | 17 | 3 | 3 | 11 | 0 | 0 known |
| 2026-11-17 | 7 LLM client + extract | Sonnet 5.5 | 9 | 5 | 2 | 2 | 0 | 0 known |
| 2026-12-07 | 9a notifications outbox + sender | Sonnet 5.5 | 12 | 3 | 5 | 4 | 0 | 0 known |
| 2026-12-07 | 9b bot process | Sonnet 5.5 | 7 | 0 | 5 | 2 | 0 | 0 known |
| 2026-12-07 | 10a buttons, events, edits | Sonnet 5.5 | 7 | 1 | 4 | 2 | 0 | 0 known |
| 2026-12-07 | 10b recall report | Sonnet 5.5 | 5 | 1 | 3 | 1 | 0 | 0 known |
| 2026-11-16 | spec week 2 (draft 1) | Sonnet 5.5 | 12 groups, ~40 items | 2 design bugs (outbox cursor loses events; arq redelivery makes kill -9 recovery 10 min) | — | 5 gaps, 2 contradictions, scope, security | 0 | — |
| 2026-12-14 | spec week 3 (draft 1, fit gate) | Sonnet 5.5 | 14 | 8 design bugs | 1 | 5 | 0 | — |
| 2026-12-14 | spec week 3 (draft 2, fit gate) | Sonnet 5.5 | 7 new + 6 partial closes | 4 (B1–B4) | 1 | 2 | 0 | — |
| 2026-12-14 | spec week 3 (draft 3, fit gate) | Sonnet 5.5 | 4 | 0 | 1 | 3 | 0 | — |
| 2026-12-14 | 18a record the fit at enqueue | Sonnet 5.5 | 4 | 0 | 3 | 1 | 0 | 0 known |
| 2026-12-15 | 18b the fit gate | Sonnet 5.5 | 15 | 2 | 10 | 3 | 0 | 0 known |
| 2026-12-17 | spec week 4 (draft 1, RAG + letter agent) | Sonnet 5.5 | 30 | 6 design bugs (#1, #2, #4, #6, #12, #16) | 1 | 23 | 0 | — |
| 2026-12-17 | spec week 4 (draft 2, RAG + letter agent) | Sonnet 5.5 | 14 new + 13 partial closes | 4 (N1 metric bypass, N2 tool cap, N3 api env, N5 run cost) | 0 | 10 | 0 | — |
| 2026-12-17 | spec week 4 (draft 3, RAG + letter agent) | Sonnet 5.5 | 10 | 3 (F1 cap double count, F2 chain order, F3 prep after done) | 0 | 7 | 0 | — |
| 2026-12-17 | 19a the RAG index | Sonnet 5.5 | 8 groups (14 surviving mutants in one) | 5 | 2 | 1 | 0 | 0 known |
| 2026-12-17 | 19b retrieval and its eval | Sonnet 5.5 | 7 groups (20 surviving mutants in one) | 3 | 1 | 3 | 0 | 0 known |
| 2026-12-17 | 19b rework: judge, labels, blind check | Sonnet 5.5 | 8 groups (8 surviving mutants in one) | 2 | 1 | 5 | 0 | 0 known |
| 2026-12-17 | 19c the letter agent | Sonnet 5.5 | 9 groups (11 surviving mutants in one) | 4 | 1 | 3 | 1 | 0 known |
| 2026-12-18 | 19d the judge and the letter eval | Sonnet 5.5 | 7 groups (8 surviving mutants in one) | 2 | 1 | 4 | 0 | 0 known |

Caveat: "0 known" escapes because nobody was looking until 2026-11-16. From now on every later-found defect in
reviewed code is logged here against the review that passed it. All four reviews used one model family, the
implementer's (docs/tasks/0002).

## 2026-11-05 — import re-ran a destructive script

- **What:** to reuse a helper (`jsonld_job`), the agent ran `from fix_jd import jsonld_job`. `fix_jd.py` had no
  `if __name__ == '__main__'` guard, so the import re-ran the whole cleanup pass. It deleted 4 valid vacancy
  files because its validation rules were stricter than those of the first run.
- **Caught:** by the agent itself, from the output of a command that was only supposed to import; it stopped
  the process.
- **Fix:** `main()` guard in every script; the dataset was rebuilt from scratch with an idempotent `rebuild_jd.py`.
  All files recovered.
- **Rule:** any script that deletes or rewrites data gets a `main()` guard and must be idempotent, so a re-run is
  harmless.

## 2026-11-05 — over-strict validation dropped valid texts

- **What:** a "does the page mention the role words" check plus a 1200-character minimum dropped 5 valid pages
  (Infostud, hh) whose structured JobPosting summary was short.
- **Caught:** while checking the rebuilt dataset by source: known-good Infostud and hh pages were missing.
- **Fix:** separate thresholds — 400 characters for structured (API / JSON-LD) text, 1200 for plain page text;
  a page with a JobPosting block counts as a job page even with a short description.
- **Rule:** after any filtering step, compare counts per source before and after; a drop in a trusted source is a bug.

## 2026-11-11 — PR 2 independent review (reviewer: Claude Sonnet 5.5, read-only session; implementer: Claude Opus 5.5)

Reviewer got the spec and the diff, not the implementer's reasoning. 11 findings; each re-checked by the
implementer before acting.

| # | Finding | Verdict | Action |
|---|---|---|---|
| 1 | Reopened posting with new content emitted `reopened` only, no `changed` → extraction (runs on opened/changed) would never see the new text. The test model had the **same** bug, so property tests passed | **Real bug** (reproduced) | Emit both events; model fixed; mutant "reopen hides change" now fails 2 tests |
| 2 | Concurrency test passes with the `FOR UPDATE` removed | **Real test gap** (reproduced) | Rewritten — see next entry: the first rewrite still missed it |
| 3 | `D.O.O.`, `d.o.o`, `B.V.`, `S.A.` not folded → same company, different keys | **Real bug** (reproduced) | Dotted abbreviations folded; tests added |
| 4 | Cyrillic names normalized to empty string: "Яндекс" and "Озон" got the same key; C++/C#/C collided | **Real bug** (reproduced). Would have hit the hh.ru collector | Unicode tokens kept; C++/C#/F#/.NET mapped to tokens; tests added |
| 5 | "Front-end" ≠ "Frontend", "Dev Ops" ≠ "DevOps" | Real, minor | Compound joins; tests added |
| 6 | Properties compared only hash, open set and event counts | Real test gap | `db_state` now compares every stored column the model predicts (text, payload, dedup_key, first/last seen, closed_at); generator varies the title |
| 7 | No test for the rollback path | Real test gap | Test: rolled-back fetch leaves no trace and its retry is applied, not stale |
| 8 | Out-of-order property never states "open set = newest complete fetch" | Minor test gap | Assertion added for complete-only sequences |
| 9 | `seen_at` semantics and "empty complete fetch closes everything" undocumented | Real, design | Caller contract in `store.py` docstring; guard goes into PR 3 |
| 10 | NUL characters break TEXT/JSONB inserts | Real, low | Moved to PR 3 (collector sanitizes) |
| 11 | Unused partial index; heavy columns loaded; flush per insert; `org` case-sensitive; no `events(kind, at)` index | Mixed | Index dropped, heavy columns deferred; flush-per-insert kept (boards are small); `org` casing → PR 3; events index → PR 4 |

False alarms: none. Counted for the eval table: 11 findings, 5 real bugs, 4 real test gaps, 2 design notes.

## 2026-11-11 — the first lock-test rewrite still could not see a missing FOR UPDATE

- **What:** after finding #2, the implementer rewrote the test so worker A holds its transaction while B waits.
  Mutation check: removing `FOR UPDATE` still passed. Cause: A held the transaction *after* updating the board
  row, and Postgres makes a concurrent `INSERT ... ON CONFLICT` wait on that row anyway. The explicit lock only
  matters in the window between A's `SELECT ... FOR UPDATE` and its first write.
- **Caught:** by re-running the mutation check after the fix, not by the green test run.
- **Fix:** A now takes the lock and holds it before writing anything. Without `FOR UPDATE` the test fails 3/3,
  with it passes 3/3.
- **Rule:** after fixing a test gap, re-run the mutation that exposed it. A green test after a fix proves nothing.

## 2026-11-11 — mutation script mutated the real file and failed to restore it

- **What:** a shell one-liner chained `ruff check && S=<backup dir>; cp ... "$S/..."`. Ruff failed, so `S` stayed
  empty; the backup `cp` failed, the mutation was applied to the real `store.py`, and the restore `cp` failed too.
  Two "real code" test runs were in fact runs against the mutant.
- **Caught:** "cp: /store.orig.py: Read-only file system" in the output and real-code runs failing.
- **Fix:** restored from the previous verified backup after diffing it against the mutant (only the lock line
  differed). Mutation runs now set the backup path first and restore via `trap ... EXIT`.
- **Rule:** never chain setup of a safety net (variables, backups) after a command that can fail; restore in a
  trap; compare the file with the backup at the end.

## 2026-11-11 — false alarm raised by the implementer itself during the code walkthrough

- **What:** while walking the owner through `store.py`, the agent claimed the bulk `UPDATE ... closed_at` left
  stale `closed_at = None` on the in-memory ORM objects, and the owner agreed to a fix.
- **Caught:** the agent checked the claim before editing: SQLAlchemy 2 runs ORM-enabled bulk updates with
  `synchronize_session="auto"`, and a script showed the in-memory object did get the new `closed_at`.
  **Verdict: false alarm.**
- **Change made anyway, labeled as simplification, not a fix:** close postings via `v.closed_at = seen_at`, so every
  write in `apply_fetch` goes through the unit of work and nothing relies on implicit synchronization.
- **Rule:** verify a claimed defect before presenting it as one, even in an explanation. "I think it's stale" goes
  to the owner as a hypothesis, with the check that would settle it.

## 2026-11-11 — an unverified API claim written into upstream-bugs.md in week 0

- **What:** the week-0 note said Greenhouse EU boards need `boards-api.eu.greenhouse.io`. The host does not resolve;
  EU boards are served by the regular API. The week-0 script tried the EU host first and silently fell back, so the
  claim was inferred from code, never observed.
- **Caught:** probing the live APIs before writing the PR 3 collectors (`dig`, `curl`).
- **Fix:** note corrected; collector uses one host.
- **Rule:** a behaviour claim about an external API goes into the docs only with the request that showed it.

## 2026-11-11 — Greenhouse HTML-escaped content (caught by a test, not shipped)

- **What:** the first Greenhouse parser stripped tags and then unescaped entities, so `&lt;p&gt;` became `<p>` in
  the stored text. Same order as the generic HTML helper; Greenhouse is the only API that double-encodes.
- **Caught:** the synthetic fixture built with `html.escape(...)`, mirroring the live response, failed the test.
- **Fix:** unescape first for Greenhouse. Live check after the fix: 0 Greenhouse texts with leftover tags.

## 2026-11-11 — PR 3 independent review (reviewer: Claude Sonnet 5.5 with `.claude/agents/pr-reviewer.md` instructions)

The reviewer found no path from a failed or truncated fetch to `apply_fetch(complete=True)`; it live-checked that
missing boards are 404 on all four ATS and that Lever/Greenhouse return full listings (302 and 783 postings).
New agent definitions are not picked up mid-session, so it ran as a general-purpose agent told to follow the file.

| # | Finding | Verdict | Action |
|---|---|---|---|
| 1 | `BOARDS_FILE=` (empty, as in `.env.example`) parsed as `Path('.')` → `IsADirectoryError` every cron tick | **Real bug** (reproduced) | `env_ignore_empty=True`; test |
| 2A | Mutant `complete=True` in `collect_board` survived: nothing checked that incompleteness reaches storage | **Real test gap** | Test: truncated Greenhouse listing through `collect_board` closes nothing |
| 2B | Shape guards of Greenhouse/Workable/Lever untested; failure table ran on Ashby only | **Real test gap** | Failure table × all four sources (+ bad shape and missing id per ATS) |
| 2C | Mutant "seen_at after the fetch" survived | **Real test gap** | Test: slow older fetch loses to a faster newer one → `stale`, closes nothing |
| 3 | Greenhouse without `meta.total` counted as complete (fail-open) | Real, low likelihood | Missing total → not complete; test |
| 4 | Complete empty listing on a board with open postings closes all of them | Design residual | Decision record: accepted for now, revisit in week 2 |
| 5 | `TooManyRedirects` / `DecodingError` escape as exceptions | Real, minor (fail-safe) | Redirect loop → failed fetch; decoding error retried; tests |
| 6 | Lever `region` not in the board key | NIT, no live case | Decision record |
| 7 | Retry budget close to arq's default 300 s job timeout | Real, minor | `job_timeout = 600` |
| 8 | Spec named `boards.example.yml`; manual `collect_all` in a cron hour queues 0 | NIT | Spec fixed; noted in CLAUDE.md commands |

False alarms: none. Mutation re-check after fixes (in a temp copy): six mutants, each fails at least one test.

## 2026-11-11 — second mutation-script accident: zsh does not word-split `$FILES`

- **What:** `FILES="a b c"; for f in $FILES` is one iteration in zsh. The backup `cp` failed, the restore failed,
  and five mutants accumulated in the real `worker.py`, `greenhouse.py`, `workable.py` (the latter two untracked,
  so git could not restore them). The reported mutation results were invalid.
- **Caught:** `cp: ... No such file or directory` in the output and failure counts growing 1→5 across "independent"
  mutants.
- **Fix:** each mutation reversed by an exact one-occurrence replacement in reverse order; then `ruff format
  --check` (no diff), 72 tests green. The mutation check was redone with a Python script that works on a temporary
  copy of the repo and asserts the working tree is unchanged; a baseline run of the copy passes first.
- **Rule (replaces the 'trap' rule):** mutation checks never touch the working tree — copy the repo to a temp dir,
  mutate there, run a baseline first. Second shell accident of the day: stop using ad-hoc shell loops for anything
  that writes files.

## 2026-11-11 — PR 3b: two problems found only by the live run

- **Old worker, new job signature.** A `collect_board` job with the new `queries` argument was picked up by the
  worker container still running PR 3 code → `TypeError: takes from 4 to 5 positional arguments but 6 were given`.
  Nothing was written. Fix: rebuild the worker before enqueueing jobs with a new signature. Rule added to CLAUDE.md.
  For real deployments: job arguments are an API between versions; add new ones as keyword args with defaults and
  roll workers first.
- **Exact `totalCount` match made Himalayas never complete** (the API counts 0-2 jobs it does not return). All unit
  tests passed: the synthetic fixtures had consistent counters. Found by checking `complete` in the live result, not
  just the counts. Fix and its cost: `docs/decisions.md`.

## 2026-11-11 — PR 3b independent review (reviewer: Claude Sonnet 5.5 with pr-reviewer instructions)

No data loss beyond accepted risks; migration checked up/down on a scratch DB; terms compliance confirmed in code.
The reviewer's own first mutation run was invalid (its copy imported the real repo's code, so every mutant
"survived") — it noticed, discarded it and redid the run. Our mutation script now asserts the copy imports itself.

| # | Finding | Verdict | Action |
|---|---|---|---|
| 1 | Nothing checked the arguments `collect_all` enqueues (dropping `queries` survived) | **Real test gap** | Test inspects queued jobs' args/kwargs |
| 2 | "ATS boards are not throttled by MIN_INTERVAL" untested | **Real test gap** | ATS rows with recent fetch still enqueued |
| 3 | Per-query completeness could be padded by earlier queries' guids | **Real test gap** | Overlap test with a truncated second query |
| 4 | Tolerance upper bound and missing `totalCount` untested | **Real test gap** | Boundary 980/979 of 1000; missing total |
| 5 | A query answering `{"jobs": [], "totalCount": 0}` counted as complete → closes everything only it finds | **Real bug** (reproduced) | Empty first page → incomplete; decision recorded |
| 6 | `queries` enqueued positionally for every board — old workers fail even on ATS jobs | Real, low | Keyword, only when set; test asserts ATS jobs keep the old shape |
| 7 | Incomplete fetch still moves `last_fetch_at` → next Himalayas try ~a day later | Design, accepted | `decisions.md` |
| 8 | Loose config (empty query, queries on ATS, region on Himalayas) | Real, minor | Validation + tests |
| 9 | One malformed job raised out of the task; page delay untested | Real, minor | Fails the fetch cleanly; delay test |

False alarms: none. After fixes: 90 tests; eight mutants (on a temp copy, baseline first), each caught.

## 2026-11-12 — branch from main could not run tests: the shared DB was migrated by another branch

- **What:** the eligibility branch started from `main`, but the dev and test databases were already at the
  Himalayas migration from `pr3b-himalayas`. Alembic: "No such revision '6ba46df4d571'"; 10 test errors.
- **Fix:** rebased the uncommitted work onto `pr3b-himalayas` (which merges first anyway).
- **Rule:** one local Postgres serves every branch. Start a new branch from the branch with the newest migration,
  or downgrade both DBs before switching.

## 2026-11-16 — eligibility baseline independent review (reviewer: Claude Sonnet 5.5 with pr-reviewer instructions)

Run as a general-purpose subagent reading `.claude/agents/pr-reviewer.md`: the project agent type is not loaded
when the session starts outside the repo. ~450 hand-built strings, every live wording, 34 mutants on a temp copy
(baseline first, import path checked). Every finding below was reproduced by the implementer before a verdict.

| # | Finding | Verdict | Action |
|---|---|---|---|
| A1 | `[+-−]` is a code-point range, not three signs: en dash / non-breaking hyphen in "UTC –1 to UTC +1" → `ValueError` | **Real bug, crash** | Signs listed explicitly (`[+\-−–‑]`); parser cannot fail by construction; fuzz-ish test |
| A2 | Silent drops (yes → no): "non-EU", "not US", "work with us" (`\busa?\b` with IGNORECASE), "no Serbian language required", "except Belarus", first TZ range only | **Real bugs** | Negated geography stripped first; `US` case-sensitive; `serbia\b`; Belarus and Russia-as-location exclusions no longer "no" (owner ruling); every band checked |
| A3 | Wasted applications (no → yes): "anywhere in the US", "global team, US only", "not worldwide", "Serbia excluded", "candidates from Russia are not accepted", "US, CET overlap" | **Real bugs** | "anywhere in X" and "not worldwide" stripped; "global" + a place → unclear; wider Serbia negation; "from Russia … not accepted" is a location exclusion → neutral; CET + a country → unclear |
| A4 | Relocation rule fires on "no relocation assistance"; `\bremote\b` misses "remotely" | **Real bug** | "no relocation …" stripped; `remote(ly)` |
| A5 | Novi Sad spelling variants, "remote" as a substring escape | Real, low (safe direction) | `novi[\s-]*sad`; substring escape left as is |
| B1 | Eval crashes on empty / unlabeled / malformed CSV (ZeroDivisionError, KeyError) | Real, medium | Clear errors for missing file/columns, no labeled rows, bad `n_postings` |
| B2 | Labels like " Yes" silently dropped; half-labeled file gives a confident report | **Real bug** (could mislead a result) | Labels normalised; skipped rows counted and printed |
| B3 | Freeze check silently skipped without `.meta` | Real, low | Held-out files without `.meta` say "freeze NOT checked" |
| B4 | Sampler can draw one wording twice from two sources | Real, did not bite this time | Cross-source dedupe (posting counts summed); all earlier held-out batches excluded |
| B5 | `_allocate` edge cases, overwrite guard not atomic, name shadowing | NIT | Allocation validates totals; `open("x")` for CSV and `.meta`; renamed counter |
| C | One synthetic case per rule; 13 surviving mutants; no test of any wrong-answer input; two loose `!=` asserts | **Real test gap** | Tests now run the 100-row challenge set; 43 mutants on a temp copy, 0 survive (2 survivors were dead patterns — deleted) |
| D | No personal data in tracked files | OK | — |
| E | "0 costly errors" on 60 rows says nothing about wording shapes absent from the sample | Real, framing | decisions.md caveat |

False alarms: none. Lesson for the implementer (me): the held-out sample confirmed the rules on the shapes it
happened to contain; an adversarial set built by a second model found more costly errors in 5 minutes than the
labeled sample did. Both are needed.

## 2026-11-16 — a company name from the owner's applications reached a pushed commit

- **What:** `docs/decisions.md` quoted a private label row that names a payroll platform ("B2B via <platform>").
  The same company is in the owner's applications. The pre-commit scan printed the hit, but the scan and
  `git commit && git push` were chained in one command, so nothing stopped on it. Commit 0d4ce64, pushed to
  the private repo.
- **Fix:** the quote paraphrased in a follow-up; history rewrite only with the owner's OK.
- **Rule:** the personal-data scan is a gate, not a printout: it exits non-zero on any hit, and commit runs only
  after it passes. Run it as a separate step and read the result before committing. Don't quote private label
  rows in tracked files; paraphrase them.

## 2026-11-16 — week-2 spec review (draft 1): two design bugs caught before any code

- **What:** draft 1 of `docs/specs/week-2.md` proposed an event cursor over `vacancy_events.id`. Concurrent board
  fetches commit out of id order, so the cursor would skip events and lose vacancies silently. It also left step
  retries to arq, whose redelivery after `kill -9` takes `job_timeout + 10` s (610 s) and whose job-id dedup
  blocks re-enqueue for an hour. Both claims checked by the implementer (arq source in `.venv`, `store.py` flush
  and commit points).
- **Also found:** no fenced commit (a worker whose lease expired could overwrite another's result); content
  changes would store a result under the wrong input hash; the prompt author has seen every existing eval set;
  "no duplicate Telegram messages" is impossible as stated; the owner profile would have landed in a tracked prompt
  file; the 15% unfiltered sample was not measurable as specified.
- **Fix:** draft 2 of the spec (state-based reconcile, cron drain with leases and fenced commits, input check at
  commit, prompt freeze before scoring a fresh batch, at-least-once sends stated honestly, profile in the private
  dir, sample drawn among rejected vacancies with stored probability).
- **Lesson:** the spec review paid for itself on the first try: both design bugs would have been expensive after
  PR 6 was written. Concurrency claims in a spec need the same "how does this commit?" check as code.

## 2026-11-16 — PR 6 review: step engine (17 findings, 3 real bugs, 2 of them reproduced by the reviewer)

Review of the uncommitted `w2-pipeline` tree by a read-only Sonnet session; it ran the suite, 11 own mutants
and probe scripts. Verdict: "do not merge as is" — all blockers fixed the same day, see actions.

| # | Severity | Finding | Action |
|---|---|---|---|
| 1 | blocker | New open-set invariant in `test_out_of_order_fetches_never_regress` ignored stale fetches; Hypothesis counterexample (late empty fetch applied first) failed the suite. Implementation was right, the assertion wrong. | Fixed: invariant computed over the accepted (non-stale) subsequence |
| 2 | should-fix | Lease decay on batch tails: drain claimed 10 rows but heartbeat only the running one; rows 2..N expired mid-drain, got reclaimed by an overlapping drain and double-run (reviewer reproduced: 3 executions for 2 rows). Harmless for regex, double cost for PR 7 LLM steps. | Fixed: a heartbeat per claimed row starts before the first row runs; a row whose lease is lost is not started |
| 3 | should-fix | Reconcile's multi-row INSERT and expanding `IN` binds hit asyncpg's 32767-parameter limit at ~8k rows (reviewer reproduced); reconcile would die permanently at 3 chain steps x 3000 vacancies. | Fixed: statements chunked (2000 rows / 10000 ids) |
| 4 | should-fix | Race: commit-time next-step insert landing between reconcile's chain walk and its stale SELECT was superseded spuriously (healed a minute later). | Fixed: supersede only rows whose (vacancy, step) has a desired hash that differs; underivable rows are left to the claim-time input check |
| 5 | should-fix | `updated_at` never changed: `onupdate` fires on ORM flushes only, every engine write is raw SQL; `steps status` "oldest waiting_human" actually measured age since creation. | Fixed: `updated_at=now()` on every raw UPDATE |
| 6 | should-fix | Property test never exercised partial fetches (drew a `complete` flag and ignored it). | Fixed: flag passed through |
| 7 | should-fix | Overlapping-drain pile-up concern. | No code change: arq cron jobs are unique, a running drain blocks the next enqueue; documented in worker.py |
| 8 | should-fix | Backoff untested: a mutant making pending rows ignore `lease_until` survived. | Fixed: `test_backoff_delays_the_next_claim`; mutant added to the engine mutation list (9/9 killed) |
| 9-11 | nit | Heartbeat died silently on a DB error; error paths recorded no latency; exhaustion overwrote the last real error message. | All three fixed |
| 12-17 | nit | Reconcile scale (per-vacancy queries, unbounded skipped scan), `ORDER BY id` starving new rows during a backfill, baseline flap edge, migration importing the whole chain, dangling decisions.md reference, claim subquery hardening. | Migration now imports the step directly; claim uses a MATERIALIZED CTE; two-empty decision recorded and the 2026-11-11 one marked superseded; the rest accepted as PR 7+ scale work |

Clean per the reviewer: fencing (every post-claim write), crash safety (single-transaction commits), the
migration backfill (verified on a scratch DB with pre-seeded vacancies), two-empty-listings implementation,
CLI injection surface, mypy/ruff. Note for the story: findings 2 and 3 were both *reproduced with probe
scripts by the reviewer* before I touched anything — that is the review style worth keeping.


## 2026-11-17 — PR 7 review: LLM layer and `extract` (9 findings, 5 real bugs, 2 decisions.md claims were false)

Review of the uncommitted `w2-llm` tree by a read-only Sonnet session, barred from calling the API. It ran the
suite, mypy, ruff, its own mutants and probe patches in a temp copy. The budget gate, the baseline protection
(no key = rules-only chain) and the SDK facts were checked and found clean.

| # | Severity | Finding | Action |
|---|---|---|---|
| 1 | bug | A ledger write failure (raw SQLAlchemy error) reached the engine as an unclassified exception = permanent: a billed valid result was thrown away; a ledger failure on the *shadow* call failed the whole step, contradicting decisions.md. Reviewer reproduced all three cases with a patched ledger. | Fixed: `LedgerError(TransientStepError)` wraps ledger DB errors and carries the spend so far; the shadow path catches every exception. Tests for both |
| 2 | bug | The out-of-credits pause still burned an attempt per hourly probe: after 5 hours without a top-up rows went `failed/exhausted` — decisions.md said the opposite. | Fixed: `StepError.counts_attempt`; `OutOfCreditsError` hands the attempt back. Test: 5 probes, attempts stay 0 |
| 3 | test gap | Nothing tested the advisory lock: replacing it with `pass` passed every test. Reviewer wrote a 4-engine `gather` test that fails without the lock. | Fixed: concurrent-claimers test; lock mutant added |
| 4 | bug | Email regex quadratic, run on the full untruncated text at every reconcile: 50 000-char token = 7.4 s, enough to stall reconcile past its cron timeout. | Fixed: bounded patterns, cut before masking; linearity test on 400k chars |
| 5 | bug (minor) | PII false positives ("+20 000 - 30 000 EUR" became `[phone]`, a phone's `\s` ate the next line's digit) and misses (Russian "8 (495) ..."). | Fixed: digit-count threshold, no newline/" - " joins, Russian pattern; tests per case. Remaining misses documented |
| 6 | test gaps | Surviving mutants: cost formula (tests used `cost_usd` as their own oracle), chain wiring `if True`, shadow cost, transient shadow, blank-quote branch, 408, ignored `failed` status, `spent_today` time zone; near-tautological marker test. | All covered by new tests; 13 of them added to the mutation list |
| 7 | bug (minor) | `compose.yml` passed only the key to the worker: the cap/model settings in `.env` silently did nothing in Docker. | Fixed: LLM settings passed through, empty = config default |
| 8 | nit | Timeouts and `failed` responses wrote cost 0 over the estimate though they may be billed; a shadow hanging past the hard timeout discards the primary result. | Timeouts keep the estimate; `failed` goes through the billed invalid-output path. Shadow hang accepted (needs a stuck DB under 4x60 s request timeouts) |
| 9 | nit | Retry after truncation reuses the same output limit; `stack` max 20 unenforced; title/location untruncated; multi-LLM-step starvation; reservations double-count started calls; `AsyncOpenAI` never closed; bad key fails rows one by one; model/price assumptions unverified live. | Title/location cut to 500 chars; client closed at shutdown; live eval (76/76 valid) verified models and prices; the rest accepted for now (one LLM step, conservative counting, `retry-failed` recovers) |

Lesson: two of the five bugs were **claims in decisions.md that the code did not do** ("a shadow failure
never fails the step", "out of credits does not burn attempts"). The reviewer read the decision record as a
spec and tested it. Rule kept: a decisions.md claim about failure behaviour needs a test that would fail if
the claim were false.

## 2026-11-23 — PR 7 failed CI on lint: the agent linted a narrower set of files than CI

- **What:** before committing PR 7 the agent ran `ruff check src tests scripts`; CI runs `ruff check` over the
  whole repo. The Alembic-autogenerated `llm_calls` migration (old-style `typing` imports, an over-long CHECK
  line, unformatted) passed locally and failed CI's first lint step, so mypy and the tests never ran there.
- **Caught by:** CI on PR #9, step "uv run ruff check"; the failing step was read from the public Actions API.
- **Fix:** migration autofixed and formatted (no schema change; the CHECK text still matches the model).
- **Rule:** before a commit, run the CI steps exactly as `ci.yml` does (added to CLAUDE.md).


## 2026-12-04 — PR 8 prompt session (task 0006): its own slips, as it reported them

- **Budget:** the eval script's cost cap first dropped rows instead of waiting for reservations to settle;
  caught on a sol slice, $0.003 lost; fixed before the reported runs.
- **Shell:** twice hit zsh word splitting in a loop; both runs failed before any API call, nothing spent.
- **Privacy:** one prompt example quoted a whole private label row. Caught by the orchestrator's pre-commit
  scan, after the first held-out scoring; replaced and re-scored (decisions.md, 2026-12-04).

## 2026-12-04 — a compressed view of the labeling batch hid what the owner was labeling

- **What:** to label the fresh batch in chat, the orchestrator printed long Himalayas time-zone lists as a
  min…max range. Two "No location restrictions" rows then looked identical, though one list skips UTC+4…+11.
  The owner labeled them differently; the review found it and the row was relabeled (it covers Serbia).
- **Rule:** a view made for labeling must not drop information a label can depend on; compress only what the
  labeling rules make irrelevant (e.g. long country lists that name Serbia), and say what was compressed.

## 2026-12-04 — PR 8 independent review (reviewer: Claude Sonnet 5.5 with pr-reviewer instructions)

Read-only general-purpose subagent, barred from the API and the private dir; 55 mutants on a temp copy (25
survived), read-only counts from the dev DB. Every finding below was reproduced by the implementer first.

| # | Finding | Verdict | Action |
|---|---|---|---|
| 1 | The step cut `location_raw` at extract's 500 characters; the eval scored whole texts. 547 live Himalayas vacancies name Serbia only after character 500 | **Real bug, high** (not deployed yet) | `LOCATION_CHARS` = 8000 in step and eval; test with a long list naming Serbia last; held-out numbers still apply (longest row 3 387) |
| 2 | Freeze gate keyed on `"heldout" in path.name`: symlink, case, `held_out` bypass it | **Real bug** | Real path, any case/spelling, or a sidecar `.meta`; tests per variant |
| 3 | `.meta` duplicate keys: last wins; model and effort not enforced | Real bug, low | Duplicates refused; `prompt_models` / `prompt_reasoning_effort` enforced |
| 4 | No test that `PROMPT_SHA` covers instructions, schema, template | Test gap | Sha pinned; one test per part |
| 5 | Cost reservation as an upper bound untested | Test gap (bound holds) | Costliest-run test: 4 calls at max output under the reservation |
| 6 | Chain-reorder claims untested | Test gap (code fine) | Deploy test: done extract kept, pending one waits, no double billing |
| 7 | A pending extract claimed before its decision shows as superseded | NIT | Written into decisions.md |
| 8 | Failed shadow's spend not asserted | Test gap | Test with a billed invalid answer then a transient error |
| 9–10 | Settings, wiring, `STEP_NAMES`, backfill preview untested | Test gap | Settings-to-step test; backfill cost from one function, tested against the chain |
| 11–12 | Blank-space evidence, ledger prompt version, eval survivors (sha prefix, budget waits, two-attempt worst case, label case) | Test gaps | One test each |
| 13 | Result lacks rules evidence/version; `vetoed` true when nothing changed; failed decision leaves PR 9 nothing | Real, design | Rules run stored whole; `vetoed` only when the answer changed; docs/tasks/0010 |
| 14 | compose missing two settings | NIT | Added |

All 25 surviving mutants rerun after the fixes: killed, plus 10 new ones on the fixes (one survived — the
case-insensitive name match was masked by a `.meta` in the test — test split, killed).

Lesson for the implementer (me): the step copied extract's input cut without asking what the eval had fed the
model. "Production sees what was measured" has to be checked field by field, input limits included.

## 2026-12-06 — PR 9/10 spec review, draft 3 (reviewer: Claude Sonnet 5.5, pr-reviewer spec-review mode)

Read-only; engine, models, ops, the eligibility_llm step, collectors and the PR 6 baseline migration read against
the spec. 21 findings; the three about the engine and the token leak were reproduced by the author before the
verdict (revive path, claim gate scope, httpx logging the URL with the token at INFO and in its exception text).

| # | Finding | Verdict | Change in draft 4 |
|---|---|---|---|
| 1 | Notify hash covered the decision: any re-run decision, p change or title change resends | **Real, high** | Hash = vacancy id + version; decision snapshot at send time |
| 2 | Close → reopen revives the row to `pending` → resend | **Real, high** | Revive restores a delivered side-effect row to `waiting_human`/`done` |
| 3 | "At most two messages" false: every attempt can resend | **Real, high** | Outbox per attempt, tag `#run.attempt`, bound = attempt cap 3 |
| 4 | Claim gate only exists for costly steps; no sample flag for an exemption | **Real, high** | Step-specific gate under its own lock; sample exemption dropped (cap delays, never drops) |
| 5 | No baseline mechanism for `notify` | **Real, high** | `NOTIFY_SINCE` in `build_input`; unset = step off |
| 6 | Bot token in httpx INFO logs and exception text → DB | **Real, high** | Client without URLs in errors; httpx loggers at WARNING; test |
| 7 | Plain text still auto-links URLs, mentions, commands | Real | Fields neutralised; previews off; https-only vacancy URL |
| 8 | Sample formula, salt, independence unspecified | Real | `decision=='no' and draw<p`, own salt, independence test |
| 9 | Cap exemption makes the sample distinguishable by timing | Real | Same queue for all |
| 10 | Retry of a failed decision → second message; failed-upstream lookup unspecified | Real | Stable hash; one lookup rule for reconcile/claim/commit; failed rules via /status |
| 11 | Outage / 403 burns attempts; `retry_after` cannot be expressed | Real | `retry_after_s`, `pause_step_s` |
| 12 | Window: time zone, clock seam, morning burst | Real | zoneinfo + tzdata, injected clock, cap applies at 09:00 |
| 13 | PR 9 would ship messages without buttons | Real | Merges with notify off; `bot test-message` |
| 14 | Poison update stops the bot; no startup hygiene | Real | Known 400s handled, 3 tries then skip, `allowed_updates`, `deleteWebhook`, 409 exit |
| 15 | Two-tap skip vs first-write-wins undefined | Real | State table |
| 16 | Labels lack p/draw, veto, timings | Real | Added; unique per vacancy |
| 17 | "Sampled apply / p" is missed positives, not recall; 30-decision floor wrong | Real | TP/(TP+FN̂), Wilson, rule of three, ≥ 5 positives |
| 18 | Per-chat rate, 4096 cut vs tag | Real | ≥ 1.1 s spacing; cut before the tag |
| 19 | Owner id unset, setup mode spoofable, DB role | Real | Step off without config; log name + username; same DB user stated |
| 20 | Docs drift (architecture.md, PR refs, must-have line) | NIT | Fixed / listed for the PR |
| 21 | Weak verify items | Real | Verify lists rewritten |

False alarms: none. Lesson for the spec author (me): a step with a side effect cannot reuse the engine's
"input changed → re-run" identity; its identity is the effect (one message per vacancy), and every engine path that
re-queues a row (revive, retry, reclaim, transient error) has to be checked against it.

## 2026-12-06 — PR 9/10 spec review, round 2 (draft 4; same reviewer setup)

Of the 21 first-round findings, 8 were not really closed; 17 new ones. Nearly all came from one root: draft 4 kept
`notify` as a step of the PR 6 engine. The engine re-runs a step when its input changes, skips it on close,
revives it on reopen, reclaims it on lease loss, counts attempts at claim — each correct for a pure computation and
each a duplicate, a lost message or a burned attempt for a step with a side effect. Patching path by path did not
converge (round 1 → draft 4 added seven engine changes; round 2 found holes in five of them).

| Group | Findings | Verdict | Draft 5 |
|---|---|---|---|
| Side effect inside the engine | 2, 3, 4, 15 (open), B1–B5, B9, B10, B12, B13, B16 | **Real** | Transactional outbox: `notifications` (unique per vacancy, enqueued by a state-based cron) + `notification_sends` (one row per send, serial id = tag); its own sender and gate; engine unchanged |
| Failed-decision messages | B6 | **Real** | No per-vacancy message; counts in `/status` and a daily line |
| Order / release path / labels | B7, B8, B16 | Real | Oldest first-seen in the sender; release = lower `NOTIFY_SINCE`; tap events with unique `update_id`, label = latest |
| Neutralisation | 7, B11 | Real | Word joiner after `.@/:#$+`; host shown before the vacancy link; fuzz test |
| Recall maths | 17, B14 | Real | Horvitz–Thompson FN̂ = k/p, delta-method interval, unanswered both ways |
| Off switch | B15 | **Real, pre-existing** | Claim filtered by the chain's steps (also hits a worker without an API key today) |
| Docs drift | 20, B17 | NIT | Fixed |

Lesson for the spec author (me): when a design needs one exception per engine path, the design is in the wrong
place. Side effects get their own durable state (an outbox) instead of borrowing a computation engine's.

## 2026-12-06 — PR 9/10 spec review, round 3 (draft 5; same reviewer setup)

The outbox redesign held: no engine path produces a duplicate any more. 19 findings inside it, all closed in
draft 6 without changing the design. The author checked the arq claim before the verdict: cron uniqueness is per
scheduled slot (`arq/worker.py:758`), so passes can overlap, and the PR 6 comment in `worker.py` saying otherwise
is wrong (escape against the PR 6 review: the comment was never tested; nothing broke because the drain claims with
`SKIP LOCKED`).

| # | Finding | Verdict | Draft 6 |
|---|---|---|---|
| 1–2 | Lock kind unspecified; arq does not prevent overlapping passes; "in flight" vs "crashed" undecidable | **Real, high** | Session-level `pg_try_advisory_lock` held for the pass, no transaction across network calls; 45 s pass deadline; `worker.py` comment fixed |
| 3 | 5xx / timeouts burn the 3-send bound in seconds; failed is final | **Real, high** | Pause on `unknown` (60 s doubling to 30 min); pre-request errors `rejected`; `notifications retry` |
| 4 | "Why" before a decision reveals the sample (snapshot is always `no`) | **Real, high** | Before a decision "why" shows vacancy facts only; recall uses the first decision |
| 5 | An edit without `reply_markup` drops the buttons; `unknown`-delivered copies have no id; appended lines overflow | **Real** | Edits always carry the keyboard; id learned from the first tap; cut at 3800; edits via the sender's gate |
| 6 | Daily line outside the machinery; cron time zone is UTC | Real | `summary` notification, unique per Belgrade date, same sender and gate |
| 7 | Enqueue input cost and a keyless worker | Real | Candidates only; off switch needs `eligibility_llm` in the chain |
| 8 | `cancelled_closed` final on a flapping board | Real | Re-queued on reopen if never sent |
| 9 | Recall: "both ways" vacuous; wrong gate; per-row p; k = 0 bound | Real | Garwood limits, gate on k ≥ 5, sums over 1/pᵢ, exact k = 0 bound, unanswered as worst case; coverage simulation |
| 10 | "No decision" counted only failed runs | Real | Counted by cause: failed, held pending, step absent, failed rules |
| 11 | Label view ambiguous (reason after apply; ordering) | Real | Ordered by `update_id`; ignored taps stored with a flag |
| 12 | Bot's table list wrong | Real | Listed per read / write |
| 13 | Engine fix must cover three statements | Real | Both claim paths and the exhaustion sweep; starvation test |
| 14 | No HTTP timeouts / pass deadline | Real | 5 s / 15 s, 45 s pass, cron timeout 60 s |
| 15 | Released backlog starves fresh vacancies | Real | `backlog` flag sorts after fresh |
| 16 | A DB blip drops a tap | Real | Transient errors retried, offset kept |
| 17 | Bot's 429s invisible to the sender | Real | Bot writes the pause too |
| 18 | `#` tag is a hashtag; host parsing | NIT | Reference without `#`; `urlsplit().hostname` |
| 19 | Backlog arithmetic, 0010 wording | NIT | Fixed |

False alarms: none. The rounds converge: round 1 (21) → round 2 (25, a redesign) → round 3 (19, all local).

## 2026-12-06 — PR 9/10 spec review, round 4 (draft 6; same reviewer setup)

8 of the 19 round-3 changes were not sufficient; 12 findings in all. Two were design-level, the rest schema and
wording. All closed in draft 7.

| # | Finding | Verdict | Draft 7 |
|---|---|---|---|
| B1–B2 | A session advisory lock on a pooled connection survives a cancelled pass (sender silent until the connection is recycled), is re-entrant on one connection, and nothing notices the lock connection dying | **Real, high** | Lease row in `sender_state` (`holder`, `lease_until`), renewed before every send with the holder fence — the engine's own pattern; no new send after 35 s |
| B3 | "10-minute outage loses nothing" contradicted the 3-send bound (head notification failed after 3 minutes) | **Real, high** | A 5xx *answer* is `rejected`; only read timeouts / resets are `unknown`; after an `unknown` the sender probes with `getMe` before sending again |
| B4 | Edits vs sends unordered; "not modified" loops; reason row only appeared inside the window | **Real** | The bot edits the tapped copy at once; the sender only catches up other copies, one edit per send, versioned |
| B5 | Bot and sender race on shared columns | Real | `edit_version` counter; `GREATEST` for the pause; message id written only when NULL |
| B6 | A tap names the notification, not the copy | Real | `callback_data` carries the send id |
| B7 | `update_id` is not monotonic (Telegram restarts it after a quiet week) | Real | Order by event id |
| B8 | `backlog` not computable at insert | Real | `live_since` kept in `bot_state` |
| B9 | `summary` had no schema and would get buttons | Real | Nullable `vacancy_id` + `summary_date` with a CHECK and a partial unique index; no keyboard; rendered at send time |
| B10 | "Never sent" undefined for `unknown` sends | Real | Zero delivered-or-unknown sends; `enqueued_at` kept; bound spans re-queues |
| B11–B12 | Interval labelling; mixed p | NIT | One-sided / two-sided labelled; a window with changed p is refused |

False alarms: none. Lesson for the spec author (me): when the engine already has a working pattern for a problem
(a fenced lease for "exactly one worker owns this"), reuse it before inventing a second mechanism with different
failure modes (an advisory lock on a pooled connection).

## 2026-12-06 — PR 9/10 spec review, round 5 (draft 7; narrow: lease, probing, edits)

13 findings, all real, closed in draft 8.

| # | Finding | Verdict | Draft 8 |
|---|---|---|---|
| 1 | The tapped copy was never caught up; a stale sender edit could land after the bot's | **Real** | `edit_version` on every copy; editors set `edited_version` to the value they read |
| 2 | The lease was never released: sending ran every 2 minutes | **Real, blocks go-live** | Fenced release in `finally` |
| 3 | No seeded row; `NULL < now()` never matches; holder must be per pass | **Real, blocks go-live** | Seeded by the migration; `IS NULL OR <=`; uuid per pass |
| 4 | Send rows not tied to a holder; a zombie could overwrite an outcome | **Real** | Orphan sweep right after taking the lease; `holder` on the send row; fenced outcome writes |
| 5 | Lease on DB `now()` vs the injected clock: untestable | **Real** | `:now` from the injected clock everywhere |
| 6 | 502/503/504 can come after delivery but were `rejected` (unbounded duplicates) | **Real** | Those are `unknown`; other 5xx `rejected` with a cap of 10 |
| 7 | Probing claim false in a partial outage | **Real** | Pause doubles on `unknown` too; bound stated as 3 per notification; duplicate risk stated |
| 8 | Probing state, window and 401 on the probe unspecified | Real | Derived from data; gate applies; 401/403 → 1 h |
| 9 | Edit text undefined; correction could append | Real | One renderer for bot and sender; one decision line rebuilt |
| 10 | Two non-atomic edit calls | Real | One `editMessageText` with the keyboard; `editMessageReplyMarkup` dropped |
| 11 | Bot 429s could pause sending | Real | The bot backs off itself (≤ 60 s); only the sender writes the pause |
| 12–13 | Stale copies overnight; renew before every outbound call | NIT | Accepted and stated; renew before send, edit and probe |

Trend: 21 → 25 → 19 → 12 → 13, the last two rounds on progressively narrower mechanisms. Lesson for the spec
author (me): reusing a pattern (the engine's lease) means reusing all of it — seed, `IS NULL`, release, fenced
writes, testable clock — not its headline.

## 2026-12-06 — PR 9/10 design reset to at-most-once (owner decision), draft 9

Asked why findings did not fall (21 → 25 → 19 → 12 → 13), the author's answer to the owner: severity fell, but
every fix added a mechanism with its own holes, and nearly all findings of rounds 3–5 came from one requirement —
at-least-once sending (resend when unsure): copy bound, probing, lease, versioned edits of several copies. The
owner chose at-most-once: a send whose outcome is unknown is never repeated by the sender; the vacancy is listed in
`/status` and resent by the owner's command. Draft 9 removes the lease (per-notification claim with `SKIP LOCKED`
inside a short transaction under an advisory xact lock for the gate), the copy bound and the probe. Lesson for the
author (me): when review findings keep coming from one requirement, question the requirement before patching its
consequences — and put the trade-off to the owner early, not after five rounds.

## 2026-12-06 — PR 9/10 full spec review of draft 9 (at-most-once)

Full scope (PR 9, PR 10, header, questions, card 0010). Verdict on the core: claim under an advisory xact lock +
`SKIP LOCKED`, send outside any transaction, at-most-once — sound, no blocker; no earlier fix dropped that still
matters. 19 edge findings, all closed in draft 10:

| # | Finding | Verdict | Draft 10 |
|---|---|---|---|
| 1 | Cap counted send rows incl. cancellations and rejections | **Real** | Cancel without a send row; cap counts delivered / unknown / sending |
| 2 | Global rejections (403, 429, outage) failed the head notification | **Real** | Global conditions only pause; only a specific 400 fails a notification |
| 3 | Stored offset + Telegram's random `update_id` after a quiet week drops taps | **Real** | Offset in memory only, unset at start and after 6 idle days; idempotent handlers |
| 4 | Telegram has answered 500 to requests it carried out | **Real** | Every 5xx is `unknown` |
| 5 | Transport errors unmapped | Real | Closed whitelist of certain-not-delivered; everything else `unknown` |
| 6 | "≤ 20 s" false under httpx per-operation timeouts | Real | `asyncio.timeout(20)`, all four timeouts, last claim at 30 s |
| 7 | Late outcome writes unfenced | **Real** | Fenced on send id + `sending` and `current_send_id` |
| 8 | Sweep could skip at night / when paused | Real | Sweep first, every pass, before the gate |
| 9–10 | `resend` and tap transitions unconditional | Real | Conditional UPDATEs; tap marks `sent` only from `unknown` on that send |
| 11–13 | Write lists, send statuses, edit columns undefined | Real | Table list with writers; statuses enumerated; edit columns placed |
| 14 | Recall exclusions incomplete | Real | Counts per status printed; only `sent` + decided enter |
| 15–16 | Spacing loop; `FOR UPDATE` locking vacancies | Real | Wait-and-repeat with an injected sleeper; `FOR UPDATE OF n` |
| 17 | No API base URL for the fake server; compose env | Real | `TELEGRAM_API_BASE`; compose lists |
| 18 | PR 9 size | Risk | CLI listed; bot process splits off past ~1500 lines |
| 19 | k = 0 bound vs Garwood | NIT | Stated as a deliberate choice |

## 2026-12-06 — Commit made over a failing test: exit code masked by `| tail`

Committing the approved draft 10 (c4d6255, docs only), the author (me) ran the checks as
`uv run pytest -q 2>&1 | tail -1 && git commit ...`. The pipe's status is `tail`'s, so the chain went on although
the summary line said one test failed. The commit touched no code and six later full runs passed (CI green too),
so the failure is a flaky test, not a regression — but its name was cut off by `tail -1` and is unknown. Rule added
to CLAUDE.md: never pipe a check into `tail`/`grep`/`head` in a chain; run it unpiped or under `pipefail`. The
flaky test: card 0011.

## 2026-12-07 — PR 9a: mutation survivors, and `.env` copied into a scratch copy

- **Three of 24 mutants survived the first test version:** an unfenced send-row write (the stale-pass test did
  not check the old send row or the pause after the late writes), the hourly cap not counting `sending` rows
  (only a timing-dependent race test covered it), and pending work counted as "held" at once (no young pending
  run in the counts test). Each test was strengthened; the rerun killed all 24. Lesson (again): a test that
  passes is not a test that checks; the mutation run is what tells them apart.
- **Slip:** building the repo copy for the mutation run, the author (me) copied `.env` (it holds the API key)
  into the session scratchpad, out of habit, though the tests read env vars only. Removed within the same
  command sequence, never printed or read. Rule kept: the copy gets tracked files only.

## 2026-12-07 — PR 9a review (Sonnet, ~165 mutants of its own)

Verdict on the core: at-most-once holds — no sequence made the sender send one notification twice (overlapping
passes, kill after claim, cancellation mid-send and mid-record, late outcomes after a sweep and a resend). The
weak part was what the tests pin down: the whitelist, the escaping oracle and the token-in-logs guard.

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | A late `delivered` after the owner's `resend` left the notification `queued`: the next pass sent a known-delivered message again | **Real bug** | A fenced `delivered` also moves `queued` → `sent` while `current_send_id` is this send (a claim rebinds it); test |
| 2 | Closed notifications cancelled one by one inside the claim, under the lock, unbounded: ~8000 would outlive arq's 60 s and stall the queue for good; no DB timeouts, so "a pass ends in 50 s" was not guaranteed; a cancel mid-record lost a delivery | **Real bug** | One bulk UPDATE before the gate; `transaction_timeout` 4 s on every sender transaction (30 + 4 + 20 + 4 < 60, pinned by a test); `record` shielded from cancellation; tests for each |
| 3 | The escaping test's oracle imported `LINK_CHARS` from the code: removing `@` or `/` passed; cut lengths, whitespace collapse, hidden-character sets unpinned | Test gap (security) | Expected set written out, one test per character; lengths, NFKC, whitespace, `Co`/`Cn` pinned |
| 4 | "No token in logs" tested nothing: alembic's `fileConfig` disables httpx's logger in the test session; the `from None` check passed `from exc` too (my `or`) | Test gap (security) | Test re-enables the loggers; logger level asserted; `__cause__ is None` and a printed traceback checked |
| 5 | The "certainly not delivered" whitelist could widen (`WriteTimeout`, `NetworkError`) with CI green; 404 and the 429 default unpinned | Test gap | Every httpx transport error class listed with its verdict; every API status pinned |
| 6 | Gate and pause arithmetic unpinned (cap counting `unknown`, GREATEST, 30 min ceiling, sweep at 60 s, deadline, spacing over rejected, cancellation swallowed) | Test gap | A test each; the spec numbers pinned in one test |
| 7 | `https://evil.com\@good.com/x`: urlsplit says good.com, a browser goes to evil.com; fullwidth `＠ ／` passed defang | **Real (security)** | Backslash and any userinfo refused (stricter than the spec's "show the real host"); NFKC before defang |
| 8 | Huge or negative `retry_after` crashed the pass or hammered Telegram | NIT | Clamped to [1 s, 1 h] |
| 9 | A systematic 400 fails the whole queue in a pass | Design | Card 0012; recovery is `resend --failed` |
| 10 | Enqueue/ops mutants surviving (reopen while closed, rejected send blocking reopen, closed or pre-SINCE vacancies counted, `since` boundary, resend of cancelled) | Test gap | Tests added; `matching[-1]` vs `[0]` is equivalent (one run per hash) |
| 11 | The latest-run approximation misses a vacancy whose rules run is stuck, for as long as it is stuck; summaries pile up across a multi-day pause | NIT | Accepted, written into decisions.md |
| 12 | Nothing in the schema stops two `sending` rows for one notification | NIT | Partial unique index |

After the fixes: 68 mutants on a copy (the first 24 plus the review's survivors); two survived the first rerun
— the new transaction timeout and the 3800 cut (unreachable for vacancy text: the field limits keep it under
~2700) — both now have tests. The per-row "closed since the bulk cancel" fallback was removed instead of
tested: it covered a millisecond window and its worst case is one message about a just-closed vacancy.
Also found while fixing: the render tests held literal U+202E / U+200B characters (the editor tool turned
`\u` escapes into the characters) — a Trojan-Source pattern in a public repo; now escapes.
The final rerun then hung for 80 minutes on the "no transaction timeout" mutant: the test waited on the held
lock with nothing to bound it, so the regression it guards would hang CI rather than fail it. The test now
wraps the claim in `asyncio.timeout(TXN_TIMEOUT_S + 3)`, and the mutation runner has a per-mutant timeout.
Lesson: a test of a timeout needs its own outer bound.

## 2026-12-07 — PR 9b: invisible characters again; mutation survivors

- **Repeat slip:** writing `tests/test_notify_bot.py`, the `\u` escapes for U+202E, U+200B, U+2028 and
  U+2060 again came out as the characters themselves, the same mistake logged for PR 9a's render
  tests the same morning. ruff flagged only the line separator (RUF001); the bidi override passed every
  check. Found by a non-ASCII scan before commit. **Fix that holds:** `tests/test_source_hygiene.py` fails on
  any invisible character in tracked code, docs and config (it also found a literal word joiner in
  `render.py`, written in PR 9a). A lesson in a log did not stop the second slip; a test will. It fired at once: writing this very entry
  and the decisions entry through a shell heredoc produced the characters again, so the conversion happens
  in the agent's own output, not in one tool, and only a check on the written file catches it.
- **Log assertions saw nothing:** alembic's `fileConfig` disabled every logger imported before the test
  session migrated, the bot's included. PR 9a had worked around it in one test; this time it was fixed once,
  in `migrations/env.py`.
- **Mutants:** 38 on a copy; 5 survived the first test version — two owner checks each hidden behind the
  third, `from exc` on a fatal error while replying, newest-first order of listed ids (one id per list in
  the test), and setup mode's extra "ignored" line (behaviourally equivalent; pinned anyway). Tests added;
  38 of 38 killed.

## 2026-12-07 — PR 9b review (Sonnet, 31 mutants of its own)

Verdict: no defect in behaviour — no way for a non-owner to get an answer, no forged log line, no token in a
log or an error; offset, classification and SIGTERM as the spec says. The weak part was again the tests: 17
of the reviewer's 31 mutants survived, on code that was right but unpinned. My own 38 mutants had aimed
elsewhere; a second author's mutants find the blind spots of the first.

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | SIGTERM/SIGINT handling and exit codes of `bot run` untested (only checked by hand in a container) | Test gap | The process is started for real: SIGTERM and SIGINT → exit 0 within seconds; a local server answering 401 → exit 3; no token in its output |
| 2 | `classify` only partly pinned: 500 as "deterministic" would drop a `/status` after 3 tries; `retry_after: 0` would spin; several transient classes removable | Test gap | One table test over every failure class, including the 429 floor and cap |
| 3 | Escaping tested only on the setup-mode line; the ignored-message, ignored-callback and unknown-callback lines could lose it | Test gap (security) | Hostile names and callback data in all three, no raw newline or bidi character in any line |
| 4 | The token test could not catch httpx at INFO: importing langfuse sets httpx to WARNING as a side effect, so removing the client's own setting passed | Test gap (security) | Verified (level 0 after importing the client alone, 30 after langfuse); a test in a fresh process imports only the client, asserts langfuse is absent and the level is WARNING |
| 5 | A redeploy can meet 409 from the replaced bot's last long poll; the bot exits 3 and, with no restart policy, stays down | **Real risk** | A 409 is retried for 2 minutes (> the 50 s poll), then stops the bot; tested both ways |
| 6 | `forward_from`, `/STATUS`, the setup-mode warning at start, a non-list `getUpdates` result unpinned | Test gap | A case each |
| 7 | No reply when a command is skipped; setup-mode log not rate-limited; in-update transient retries forever | NIT | Accepted (the last is the spec) |

**Reviewer's own slip:** its first mutation run passed a test path that did not exist; pytest exited with
an error, and every mutant looked killed. It noticed, discarded the run and redid it with a runner that told
exit 1 (killed) from 0 (survived) and from other codes. Same class as the `| tail` rule: an exit code that
says nothing about the check. My own runner had the same flaw (any non-zero code counted as killed; only
the baseline from the CLAUDE.md rule stood between it and a false "all killed"); it now reports exit 1 as
killed, 0 as survived, anything else as an error.

**After the fixes:** 59 mutants on a copy — my 38, the reviewer's 18 survivors (one dropped as equivalent:
`TimeoutError` is an `OSError` since Python 3.11, so the code now names `OSError` alone) and 3 on the 409
grace. Three survived the first rerun, each pointing at something real:
- "endless deterministic retries" hung the test instead of failing it: a retry with no pause never yields,
  so no timeout can end it. The test bot now raises a `BaseException` past 50 handler calls (same lesson
  as 9a's hung timeout test: a test needs its own bound);
- "SIGINT handler removed" passed because `bot run` swallowed *any* cancellation, including the one
  `asyncio.run` makes on SIGINT. It now re-raises a cancellation that did not come from its own handlers
  (tested), so the mutant fails;
- "409 run not reset after a success" passed by coincidence: both versions stopped on the same backoff
  step. The test now has quiet polling between the two runs of conflicts.
After that: 59 of 59 killed.

## 2026-12-07 — PR 10a: a test reset hid a real stall

- **What happened:** after adding `sender_state.last_edit_at`, half the suite suddenly sent nothing. The test
  reset did not clear the new column, so one test's next-morning time leaked into the others as a "last edit"
  in the future. The leak was a test bug (reset fixed); what it exposed was real: the 9a sender's spacing check
  waited on every claim while the last mark was in the future, so a clock that went back would stop all
  sending. decisions.md (9a) had claimed the 1.1 s cap prevented exactly that; no test checked it. Fixed and
  tested. Lesson: a claim about failure behaviour in decisions.md needs a test (the CLAUDE.md rule) — this one
  slipped through two reviews because it read as obviously true.
- **Mutants:** 37 on a copy; all killed on the first run (the edit, why and copy tests were written against
  the mutant list before it ran).

## 2026-12-07 — PR 10a review (Sonnet, 59 mutants of its own, 9 of them on the view)

Verdict: 9a/9b's guarantees intact (at-most-once, cap, window, pause, offset, owner checks); why before a
decision does not leak the sample; one real bug; 16 of 59 mutants survived, several equivalent.

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | A resend after a decision arrived with blank buttons and no decision line, and nothing repaired it (a new send starts at version 0; bumps touched only delivered sends) | **Real bug** | The claim renders the current label (text stored bare); bumps reach every copy, so one in flight or `unknown` catches up once delivered; tests for both |
| 2 | View semantics unpinned: order by event id vs `update_id`, the latest vs the first reason, the `decisions` count | Test gap | A later tap with a lower `update_id`; two reasons in a row twice; the count asserted |
| 3 | Why's `location_raw` (shown before a decision) and the model/rules version strings could lose defang unnoticed | Test gap (security) | Hostile values in every shown field, before and after a decision |
| 4 | The `current_send_id` guard of a tap untested in the case it exists for (copy 1 unknown, resend unknown, tap on copy 1) | Test gap | That scenario: the notification stays `unknown` |
| 5 | The repair's "closed" suffix and its oldest-first order unpinned | Test gap | One test for both |
| 6 | A why reply sent before the answer could repeat on a retried update; rejected taps never answered (spinner) | NIT | Why is answered first; a repeated answer's harmless 400 no longer ends the update early; rejected taps get an empty answer (the fake now refuses a second answer, as Telegram does) |
| 7 | 13 base-36 characters can exceed bigint; other theoretical edges (Skip twice clears the reason; a reused `update_id`; a reordered pair of edits; two sender processes on one repair) | NIT | Ids above 2^63-1 refused; the rest accepted as written in the report |

My own 37 mutants had all died on the first run, and the review still found a real bug and 16 survivors: a
clean mutation score says the listed mutants die, not that the list covers the code. The reviewer's list was
built from the spec's sentences ("never a stale decision"), mine from the code's branches.
After the fixes: 54 mutants; one survived (no answer to a tap with foreign data: only the rejected-send
path had a test); test added, 54 of 54 killed.

## 2026-12-07 — The live database migrated to unmerged branches' schema

- **What happened:** repeating the CI steps before each commit of PRs 9a, 9b and 10a, the agent ran
  `alembic upgrade head` with the default settings, which point at the live `job_radar` database, not the test
  one. In CI that step migrates a throwaway database; locally it applied the 9a and 10a migrations to the
  owner's running stack. Nothing broke until Docker restarted (the Mac slept; all containers exited 255 at
  14:27 UTC): db, redis and Langfuse came back on their own, worker and api had no restart policy and stayed
  down — and api, built from main, could not have started anyway, since its `alembic upgrade head` does not
  know the live database's revision. The owner noticed the stopped containers.
- **Damage:** none to data. The new tables were empty; existing tables were not changed.
- **Fix (owner's OK):** the live database downgraded to main's revision (`9447097a46bc`, only the empty
  notification tables dropped; 4313 vacancies intact), worker and api started and given `unless-stopped`
  (also in compose, branch `fix-restart-policy`), `/health` 200, crons running.
- **Rule (CLAUDE.md):** the local `alembic upgrade head` step targets `job_radar_test` only; the live
  database is migrated, downgraded or written only with the owner's OK. The mistake: "run CI exactly as
  ci.yml does" was followed to the letter, and the letter did not say which database CI's step touches.

## 2026-12-07 — A commit went through over a failing personal-data gate

- **What happened:** commit `0d3bfce` was made and pushed although the personal-data scan of its staged diff
  reported a hit. The command was `gate; echo "pd rc=$?" && git commit`: `echo` always succeeds, so the
  `&&` ran the commit whatever the gate said. Every commit of the day had been chained that way; the gate had
  simply passed each time before.
- **Damage:** none. The hit was "Langfuse", the stack's own service, in the agent-log line about the Docker
  restart (already on 9b's reviewed list); checked in the pushed commit.
- **Same class as** the `| tail` entry (2026-12-06): an exit code that is printed instead of obeyed. The
  CLAUDE.md rule already covers it ("a check's exit code is the verdict"); the slip was not the rule but
  wrapping the gate in an `echo` for readability. Now: `gate [allowlist] && git commit`, with the exit code
  shown only after the chain, never inside it.

## 2026-12-07 — PR 10b review (Sonnet; scipy outside the repo for an independent check)

Verdict: the statistics are right (Garwood limits equal the chi-square relation to 4e-9 up to k = 5000; the
mapping, the k = 0 bound, the estimator, the window and DST all as specified). The tests were weaker than
they looked.

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | The coverage simulation (>= 93%) cannot fail on a too-narrow interval: real coverage is 98-100%, a nominal 85% interval passes | Test gap | Kept as the spec wrote it; limits pinned to chi-square values at k = 5, 30, 200, 1000 to 1e-6 |
| 2 | No answered sample + TP > 0 printed "recall >= 54%" from no evidence | **Real (wrong output)** | "No estimate" until a sampled notification is answered; tested |
| 3 | The summary filter untested (a summary's NULL rate would read as "p changed", exit 2) | Test gap | A summary in the test window |
| 4 | Bisection tolerance unpinned (1e-3 passed) | Test gap | The 1e-6 chi-square test |
| 5 | p = 0 or 1 crashes `estimate`; TP = 0 reads "0%-0%" as if certain | NIT | Rate checked; TP = 0 worded as what it is |

Lesson: a simulation threshold taken from a spec ("covers in >= 93%") checks that an interval is not absurd,
not that it is right; for a conservative interval the spec's number leaves room for a wrong one. The
numbers that pin an interval are exact reference values.

## 2026-12-14 — week-3 spec review, draft 1 (fit gate; reviewer: Claude Sonnet 5.5, pr-reviewer spec-review mode)

The draft was written by the implementing session in one pass, after the owner asked for the filter. The
reviewer read the spec with the code (enqueue, recall, hitl, render, chain, the fit report). The implementer
checked the load-bearing claims against the code before accepting them: recall builds counts for two kinds
only and takes `ps` over all rows; `read_profile` returns None for a missing or empty file; `UNDECIDED_CAUSES`
is a closed dict. All 14 findings are closed in draft 2:

| # | Finding | Verdict | Draft 2 |
|---|---|---|---|
| 1 | Every sampled eligibility `no` so far was fit `low`, so the gate would empty the eligibility sample and recall would stop | **Real** | Volume measured (~8 a week fit among `no`); window starts at `fit_gate_since`; SAMPLE_P left to the owner |
| 2 | `report recall` raises KeyError on a third kind; `ps` would mix NULL and 0.30 | **Real** | All rows keep `sample_*`; recall counts `fit_sample` apart |
| 3 | Fit causes would count unsampled `no` vacancies, which never need fit | **Real** | Fit consulted only for shown candidates; causes in Python |
| 4 | A missing profile silently turns the gate off and sends unfiltered | **Real** | `FIT_GATE` default on; no fit step holds with `no_fit_step` |
| 5 | Extract failures had no cause; the held clock was undefined; the summary would KeyError on new causes | **Real** | `extract_failed`; clock = eligibility `finished_at`; render keys and hints |
| 6 | A profile edit re-judges everything: quiet bot, then an unmarked backlog release | **Real** | Documented; released rows marked `backlog` |
| 7 | Constraints could not tie kind to fit label; NULL fit did not mean "before the gate" | Design | `fit_label` column, two constraints, `fit_gate_since` |
| 8 | Downgrade with `fit_sample` rows undefined | **Real** | Downgrade raises |
| 9 | Bare k/p estimate from ~30 samples; no decision rule; mixed profiles | Design | Garwood and k = 0 bound reused; refuse mixed p or profile; rule: any sampled-low apply is a profile miss |
| 10 | Why after a decision would mislabel `fit_sample` and show the latest fit, not the enqueued one | Design | Snapshot fit; per-kind mark; byte-identical blind text tested |
| 11 | Unsampled fit-low candidates would cost `desired_inputs` every pass, forever | **Real** | Settled by the latest row alone, as for `no`; call count tested |
| 12 | `kind` column width; `NOTIFICATION_KINDS` single source | NIT | Listed |
| 13 | One PR too big; no rollback without downgrade; the ~50-negatives override unrecorded | Design | Split into 18a (record) and 18b (gate, behind `FIT_GATE`); override goes to decisions.md |
| 14 | Verify list missed recall, Why, summary, profile change, downgrade, parity | Test gap | Added |

## 2026-12-14 — week-3 spec review, round 2 (draft 2; same reviewer setup)

Of draft 1's 14 findings, 8 were closed, 5 in part, and 1 wrongly (#7). Draft 2's own fixes added 3 blocking
problems. The lesson: a constraint keyed on "fit recorded" instead of "row gated" contradicted the PR split
that the same draft introduced. Draft 3:

| # | Finding | Verdict | Draft 3 |
|---|---|---|---|
| B1 | `gated_shown_is_not_low` and the `fit_sample_*` rule reject 18a rows and `FIT_GATE=false` rows, so the 18b migration fails on live data | **Real** | Stored `gated` column; constraints apply to gated rows only; migration test over populated 18a rows |
| B2 | The shortcut keyed on the latest *done* fit run hides a pending or failed re-run after a profile edit | **Real** | Latest non-skipped run, as `_UNDECIDED_SQL` does; stale-plus-pending and stale-plus-failed tests |
| B3 | The backlog rule for a profile-edit release cannot be computed from stored data; backlog is only an ordering | **Real** | Rule dropped; release unmarked; `backlog` keeps its meaning |
| B4 | `fit_gate_since` misclassifies rows when the gate is switched off and on | **Real** | `fit_gate_since` dropped; per-row `gated`; recall refuses mixed windows |
| B5 | Offering SAMPLE_P = 1.0 crashes `estimate` (p must be in (0, 1)) | Real | Options are now 0.30 and 0.50 |
| B6 | Refusing mixed `profile_sha` would make the gate report rarely usable | Design | Grouped by profile sha, pooled with a warning |
| B7 | recall's undecided line, its not-sent line, the `no_fit_step` hint, the Why query, the premature "recorded" wording, no CHECK on `fit_label` | Gaps | All six fixed in the text |

## 2026-12-14 — week-3 spec review, round 3 (draft 3; same reviewer setup)

Verdict: nothing blocking; B1–B7 confirmed closed. The reviewer walked all four writers of `notifications`
(18a pass, gated pass, `FIT_GATE=false` pass, pre-18a rows) against every constraint. Four text fixes in
draft 4:

| # | Finding | Verdict | Draft 4 |
|---|---|---|---|
| M1 | `report recall` takes a day, not a timestamp, so the hint "first gated row's enqueued_at" gives a refused window; the pre-gate window cannot be cut | Design | `--until`; the refusal names a day that works, and a test runs it |
| M2 | The spec said a profile-edit release queues behind fresh vacancies; the sender orders by `first_seen_at` ascending, so it goes first | **Real** (a false claim in the spec) | Text corrected; sender unchanged |
| M3 | A sampled `no` with fit `low` and draw < 0.10 would cost `desired_inputs` every pass forever | Design (cost) | Shortcut also skips eligibility `no` with fit `low`; tested |
| M4 | A stale `low` run before its re-run exists is skipped for one pass | NIT | Accepted in the text |

## 2026-12-14 — PR 18a review (record the fit at enqueue; reviewer: Claude Sonnet 5.5, pr-reviewer)

Verdict: nothing blocking. The reviewer ran the CI steps, migrated up/down/up on `job_radar_test` with a live row
in place, ran `alembic check`, and tried mutants in a temp copy. No behaviour change found; no path writes a fit
run without a valid label. The implementer's four mutants were confirmed caught.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| T1 | The label guard in `current_fit` (a malformed done run counts as no fit, so it cannot fail the whole pass on `fit_fields`) is untested: `return run` survives | Test gap | Test with a done fit run labelled `great`; the mutant now fails |
| T2 | The FK on `fit_run_id` is untested: dropping it from the migration survives | Test gap | The schema test also sets `fit_run_id = -1`; the mutant now fails |
| T3 | "Fit step in the chain but no fit input" (extract not done) is never exercised | Test gap | `FakeFitStep(no_input=...)`; covered in the same new test |
| N1 | The Why query still runs the latest-fit subquery for rows that use the recorded fit | NIT | Left: harmless, and 18b rewrites that query |

Mutation check after the fixes, temp copy, baseline first: six mutants (any fit run instead of the current
input's; no label guard; no FK; Why ignores the recorded fit; snapshot without fit; no `fit_fields`) all fail a
test. Full suite: 726 passed.

## 2026-12-15 — PR 18b review (the fit gate; reviewer: Claude Sonnet 5.5, pr-reviewer)

Verdict: no path sends an unfiltered vacancy; two real bugs, both outside what the implementer's tests drove.
The reviewer ran the CI steps, `alembic check` on the test DB, and ~25 mutants in a temp copy.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | The sender renders the summary from `count_undecided` (SQL causes only), so the gate's four causes never reach the Telegram summary: "0 vacancies are waiting", no "Mount PROFILE_FILE". The tests called `render_summary` directly | **Real** (blocking) | `summary_counts`: fresh SQL causes plus the gate's causes stored by the last pass; a test sends the summary through the sender |
| 2 | The shortcut takes the latest fit run by id: after a profile revert the older run is current again (the input hash is unique, no new run), but the newer `low` of the abandoned profile settles the vacancy for good | **Real** | Runs of the current profile sha come first; tested. The first fix read the step from `engine.by_name`, which holds indexes: the new test caught it |
| 3a | `is_no` with `any` instead of `all` survives (a stale sampled `no` beside a current `yes`) | Test gap | Test: such a vacancy gets its `fit_sample` |
| 3b | A done fit run with an invalid label counted as `fit_failed`: untested | Test gap | Test |
| 3c | No boundary test for the one-hour hold | Test gap | 59 / 61 minutes |
| 3d | Clock `created_at` instead of `finished_at` survives (fakes finish at once) | Test gap | The test moves `created_at` 3 h back |
| 3e | Dropping `status != 'skipped'` in the shortcut survives | Test gap | Test: a superseded re-run does not cost a `desired_inputs` call |
| 3f | `--until` inclusive survives | Test gap | A row exactly at `--until` |
| 3g | The suggested `--since` from the first ungated row survives | Test gap | Two ungated days; the suggestion is the day after the last |
| 3h | `report fit` counting unsent `fit_sample` rows survives | Test gap | A queued `fit_sample` in the gate test |
| 3i, 3j | Perf-only filters in the fit report and Why queries | NIT (test gap) | Left: behaviour is equal |
| 3k | Two equivalent or unreachable mutants | NIT | None |
| 4 | `no_fit_step` can double-count a vacancy whose latest eligibility run failed or is pending | NIT | Accepted (spec: "counts every shown candidate"); only the header total grows |
| 5 | Recall's "vacancies without a decision" is the stored global count, not windowed | NIT | The line says "now (not windowed)" |

Mutation check after the fixes, temp copy, baseline first: 25 mutants, 23 fail a test. Two survive, both
equivalent: the shortcut's status check (a non-done run has no label) and its `status != 'skipped'` filter (a
skipped run has no result, so it never outranks a done run of the current profile). Full suite: 769 passed.

Lesson: a value the sender renders at send time (the summary) must be tested through the sender, not by calling
the renderer with the enqueue's result — the two read different sources.

## 2026-12-17 — week-4 spec review, draft 1 (RAG and the letter agent; reviewer: Claude Sonnet 5.5, pr-reviewer spec-review mode)

The draft was written in one pass after the owner asked for the week's spec. The reviewer read the spec with
the LLM layer, compose and the plan, and did not read the private sources. The implementer checked the
load-bearing claims against the code before accepting them: `daily_cap_usd` is enforced only in the step
engine; `spent_today()` sums every purpose, `eval:*` included; `Message` is role plus content; `CallTags`
has no letter run. All 30 findings are closed in draft 2:

| # | Finding | Verdict | Draft 2 |
|---|---|---|---|
| 1 | `text == masked[start:end]` cannot hold for a row chunk with its header prepended; `content_sha` undefined, so identical rows under different headings would share an embedding | **Real** | `text` (source slice) apart from `embed_text`; `embed_sha` of the latter; row offsets cover the row only |
| 2 | A re-index removes the texts a letter cited, so the judge and the owner would read other evidence | **Real** | Runs store the returned chunk texts; chunk ids never reused |
| 3 | The metric scores a claim copied from a wrong CV as supported (the wrong-figure case it cites) | Design | Metric named "supported by the indexed text"; numbers hard check; repo docs recommended as sources |
| 4 | The daily cap does not gate on-demand calls; a letter eval could pass it and pause the pipeline | **Real** | A shared pre-call check; `--budget-usd` with a cost preview; behaviour at the cap stated |
| 5 | The real curl run in the PR description would publish CV text | Security | Event types, counts and cost only; loader errors and per-question output never quote private text |
| 6 | `delta` streams the draft before the hard checks | **Real** | Stated: deltas are a labelled draft to the owner; checks guard what is stored and the `letter` event |
| 7 | `websearch_to_tsquery` ANDs every word: natural questions match almost nothing | Design | OR of content words with a short stop list; tested on a natural question |
| 8 | The 0.02 tie rule is below one item's noise; "cheaper" undefined; no paired comparison | Design | Paired bootstrap per question; fixed simplicity order; only large differences claimed |
| 9 | Unbounded structure chunks win the hit rule; multi-row quotes penalise structure | Design | 1,200-character cap for both; chunk length and top-5 tokens reported; quote limits |
| 10 | The same fact in several files: one gold path makes the others misses; the set is circular | Design | 1–3 equivalent quotes per fact; the bias stated |
| 11 | The file hash alone misses chunker, masker and model changes | Design | `index_version`; missing embeddings filled for the current model |
| 12 | Two concurrent index runs and a half-finished run were unspecified | **Real** | Advisory lock; per-document transaction with the sha written last; resumable |
| 13 | A wrong root or empty glob would delete the whole index | Design | Deletion guard with `--force` |
| 14 | No embed method; mixed dimensions after a model switch | Gap | `Provider.embed`; queries filter by model first; tested with two dimensions |
| 15 | The LLM layer cannot carry tool calls (`Message`, reasoning items with `store=False`, per-run cost) | Gap | New item types, `agent_turn`, `letter_run_id` on `llm_calls` |
| 16 | No reaper for `running` rows; transitions incomplete | **Real** | Heartbeat, a sweep, and a transition table with a test per row |
| 17 | A cancelled run's cost was under-estimated; final writes could be cancelled | Design | The ledger's over-count kept; shielded final writes |
| 18 | An unauthenticated spending endpoint on localhost (CSRF, DNS rebinding) | Security | Bearer token and a Host allow-list; worker-via-Redis offered as owner's question 6 |
| 19 | The 20 vacancies were contaminated: ruled-out roles, and their own folders in the index | Design | 20 recent in-profile fit-`high` vacancies with no application folder |
| 20 | The denominator can be gamed by fewer or vaguer claims; the interval ignored clustering | Design | Claims per letter, thin letters and the `no_claim` share reported; cluster bootstrap |
| 21 | Sol would judge its own letters | Design | Another vendor's judge by default (owner's question 4), else a caveat |
| 22 | 5 labelled letters cannot validate the judge | Design | Blind, oversampled, per-class agreement; published as "judge not yet validated" |
| 23 | "Sentence" undefined against line-based output; markers in the owner's copy | Design | The unit is a line, one sentence per line checked; stripped copy stored |
| 24 | "7th call refused" contradicted "then a final turn without tools" | NIT | One rule: after 6 calls the next turn has no tools |
| 25 | The CI injection test cannot test the model; retrieved chunks are an injection channel | Design | Called a smoke result; chunks delimited as data; a fixture chunk with an instruction |
| 26 | The data enters Postgres and Langfuse; masking covered emails and phones only; no residual scan | Design | Stated for decisions.md; handles and profile URLs masked; residual scan in `--dry-run`; one normalization |
| 27 | Owner's questions missed provider retention and names | NIT | Questions 4–6 added |
| 28 | The plan says Inspect AI, not an own harness | Design | Recorded as an early harness, ported in week 5 |
| 29 | Generated prep questions contradict the plan; no prep metric | Design | Bank questions only; prep lines judged apart |
| 30 | Human gates inside the chain unstated | Test gap | Stated: they gate runs, not code |

The NITs (edge cases, file safety, env names, architecture table name) are folded into 19a and 19c.

## 2026-12-17 — week-4 spec review, round 2 (draft 2; same reviewer setup)

Of draft 1's 30 findings, 16 were closed, 13 in part, and 1 wrongly (#24: the tool-cap contradiction moved
into parallel calls). Draft 2's own fixes left 14 problems. Before accepting #11 the implementer counted the
vacancy pool on the live DB (counts only): 54 in-profile vacancies, 13 matching an application folder, the 20
most recent without one going back to 2026-12-01. Draft 3 splits the chain into five PRs (the judge and the
letter eval become 19d) and closes all 14:

| # | Finding | Verdict | Draft 3 |
|---|---|---|---|
| N1 | No check required a marker: a letter with no citations and an invented figure passed every code check; `invalid` runs' place in the rate undefined | **Real** | At least 2 cited lines; an uncited line with a number fails; first-pass rate next to the final one; `invalid` runs judged and kept |
| N2 | Parallel tool calls overshoot the 6-call cap | **Real** | `parallel_tool_calls=false`; one call per turn |
| N3 | The api lacks the cap, model and token settings; an existing `.env` never gets `API_TOKEN`; an empty token unspecified | **Real** | Compose list pinned by the test; 503 on an empty token; Host with port; `init_env.sh` appends idempotently; baseline change in decisions.md |
| N4 | The 19c status table used 19d's cancellation and api start; heartbeat and conditional terminal writes unspecified; Ctrl-C missing | Design | Table split by PR; heartbeat per turn and search; `WHERE status = 'running'`; Ctrl-C → `cancelled` |
| N5 | Query embeddings and reranks were left out of the run's cost; `letter` vs `eval:*` tags ambiguous | **Real** | Every call of a run carries `letter_run_id`; purposes listed for runs and evals |
| N6 | "Existing retry rules" do not exist outside the engine; truncation and empty text unspecified | Design | Retries in `agent_turn` (3 attempts, backoff); truncation retried once; empty text is a check failure |
| N7 | The cap check was not atomic and, inside `LLM.structured`, would gate claimed steps; estimates over reasoning blobs | Design | Opt-in check under the engine's advisory lock, counting started rows; estimate from the last reported input tokens |
| N8 | The other-vendor judge sat in no PR; Q4 and Q5 disagreed; the fallback caveat covered only sol's letters | Design | 19d adds the judge provider (host CLI key only); one merged question; the caveat covers the whole table |
| N9 | Prep had no verify items, no storage, a strategy dependency and no path filter | Gap | Code picks bank rows via `search(paths=)` over `structure` chunks; own turn, budget, columns and status; verify list |
| N10 | The numbers check was not implementable (unit, ranges, decimal comma, vacancy numbers) | Design | Token rule and normalizer defined; the vacancy text is an allowed source; number words out |
| N11 | The 20-vacancy selection method, pool size and freezing unspecified | Design | Pool counted; slug-prefix rule; the owner checks the list; frozen ids |
| N12 | The default rule compared only the top two rows; rerank runs in the bootstrap unspecified | Design | The simplest row not shown worse than the top; per-question mean of the rerank runs |
| N13 | A budget stop mid-eval leaves unbalanced model sets | Design | Interleaved by vacancy; partial tables marked; decisions on complete pairs |
| N14 | NITs: embedding `Price`, env names, the rules-file mount, owner handles, `@` noise, several roots, marker position, Cyrillic sentence split | NIT | All folded in |

## 2026-12-17 — week-4 spec review, round 3 (draft 3; same reviewer setup)

Verdict: nothing fatal. Round 2's N1–N14 are closed or reduced to text holes. Round 1's #4 (the cap) stayed
open through N7. The implementer re-read the engine's `_claim_within_budget` and the ledger before accepting
F1: the `started` row's estimate is already in `cost_usd`, and the advisory lock is transaction-scoped. Draft
4 closes the ten findings, except F9, which goes to the owner:

| # | Finding | Verdict | Draft 4 |
|---|---|---|---|
| F1 | The on-demand check double-counted `started` rows, could not insert inside the lock (the ledger commits its own transaction), and ignored the engine's reservations | **Real** | Ledger sum plus the estimate; `Ledger.start` takes an optional session; overshoot up to the pipeline's in-flight reservations accepted and recorded |
| F2 | 19d judged prep, which only 19e creates | **Real** | Prep judging and `eval:prep` move to 19e |
| F3 | Prep ran after `done`, so cancellation, the sweep and conditional writes missed it | **Real** | The run stays `running` through prep; the letter is stored when it passes; `prep_status` records prep |
| F4 | 19c needed a letter model and a retrieval default that 19b and 19d choose later | Design | Interim `structure` + `hybrid` and `gpt-6-luna`; the two letter models named |
| F5 | Marker digits would fail the numbers check; substring matching lets `10` match `2010` | Design | The check runs on stripped text; whole-token matching; tests for both |
| F6 | Retries meant several ledger rows per turn; the 60 s timeout is too short for a reasoning turn; the outcome constraint lacks `incomplete` and `cancelled` | Design | One row and one cap check per attempt; `LETTER_TIMEOUT_SECONDS`; outcomes added in 19c's migration |
| F7 | The eval retried cap and credit failures; judging had no budget rule; `first_text` may cite unretrieved chunks | Design | Transient failures retried once in their slot; judging in pair order; unretrieved citations labelled `unsupported` by code |
| F8 | The bank and prep searches were not in the run's evidence; scores not comparable | Design | Appended to `searches` with texts; rank only |
| F9 | Five PRs and a second vendor in one week; 19e is not needed for the exit criteria | Scope | Owner's question 6: recommended to move 19e to week 5 |
| F10 | YAML shallow merge, `init_env.sh` early exit, abbreviations, `[::1]`, a total simplicity order, searching a partial index, where mutation checks run | NIT | All folded in |

No round 4: the remaining edits are text, as in week 3, and the owner approves the spec next.

## 2026-12-17 — PR 19a review (the RAG index; reviewer: Claude Sonnet 5.5, pr-reviewer)

Verdict: no blocking defect in the index, the lock, the ledger or the migration. The reviewer ran the suite,
`alembic check`, hundreds of masking probes, a 4,000-document chunker fuzz, its own DB scenarios and 70
mutants in a temp copy. Before the review the implementer's dry run over the real corpus (counts only) had
already caught job ids, a VAT number and a month-year employment range masked as phones.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | `Vector.column_expression` cast to text, so reads returned a string, not floats; no test read a vector back | **Real** | `type_coerce` back to `Vector`; read-back test |
| 2 | Masking leaks: a handle after a stray fence; `tel:` / `Phone:+381` (the country code leaked); no-break, en-dash and slash separators; non-ASCII and punycode emails; `telegram.me` / `telegram.dog` / `tg://` | **Real** (security) | One CommonMark fence parser (`fence_spans`) for the masker and the chunker, an unclosed fence is prose; only decorator-shaped lines in closed fences keep `@`; Unicode emails; the separators; every Telegram form; a test each |
| 3 | False positives destroying evidence: "120 000 - 150 000 EUR", "recall 0.912 0.854 0.771", decimals, "1 234 567 890", an ISBN | **Real** | Decimal, thousands and ISBN rules in `_is_phone`; a case each in KEEP |
| 4 | An unclosed or nested fence swallowed the headings after it, so a structure chunk crossed a heading | **Real** | The chunker uses `fence_spans` |
| 5 | A file that becomes empty, too large or not UTF-8 was treated as gone and deleted; a NUL byte crashed the run after embedding | **Real** | Skipped files keep their documents (`kept_skipped`); NUL is a skip reason |
| 6 | The plan was read before the lock (a following run worked from a stale snapshot); a `LedgerError` escaped as a traceback | Design | Planning moved under the lock; `LedgerError` stops the run like a provider error |
| 7 | The phone property test was flaky ("+1 10.10.1900" is a date to the masker) and its saved example made the file fail every run | Test gap | Dotted groups left to a fixed case; the cache cleared |
| 8 | 14 surviving mutants: deletion after a stop, sha of raw vs masked text, the explicit unlock (NullPool hid it), uppercase emails, handle length, owner-handle case, URL case, the date check, the cap and group bounds, the unbroken-string fallback, timeout billing, overlapping globs, the dry-run count | Test gap | A test each; all in the implementer's rerun |

The fill pass stopping after a model switch leaves chunks without a current vector; the spec gives 19b the
refusal to search a partial index.

Mutation check after the fixes, temp copy, baseline first: 47 mutants (the implementer's 25 plus the
reviewer's 14 survivors and 8 more for the fixes). 45 failed a test at once; two survived through other guards:
"skipped files are gone" (the 30% deletion guard also kept the document, with only two documents) and "group
bound 5000" (the cap split hid the oversized group). Both tests were tightened (ten documents; two
500-character paragraphs) and both mutants now fail. 47 of 47. Full suite: 838 passed.

Lesson: a test of one safety rule must put the input outside every other rule's reach, or the other rule passes
it for the wrong reason.

## 2026-12-17 — A review item marked closed left a leak (19a, the implementer's miss)

The 19a review's finding 2 listed phones the masker missed, among them "a number wrapped across a newline".
The implementer fixed the other separators, logged finding 2 as resolved and left the wrapped number out. The
first live index then stored the owner's own phone, wrapped across a line in the CV, in two chunks, and sent
those chunks to the embedding API; that part cannot be undone. A direct query for phone-like text in the
stored chunks after the run found it.

Fix (masker version m2, so every document is redone; unchanged chunks keep their embeddings): one line break
is allowed inside a number that starts with `+`, and a candidate that runs on into the next number is cut to
its longest valid prefix (`_phone_end`), so "+381 ... 2026" no longer escapes by passing 15 digits. Three
mutants (no line break in the class, whole candidate only, any wrap allowed) each fail a test.

The PD gate then caught the owner's real number in two comments of the fix itself (an example copied from
the query result). Replaced with synthetic numbers before any commit; `git log --all -S` finds it nowhere.

Rules: when a finding lists several cases, the resolution names each case and its test, and a case left out is
written down as left out, with the reason. After any index run over private sources, query the stored chunks
for contact-like text before calling the run done. Examples in code and tests are synthetic, never copied
from a query over private data.

## 2026-12-17 — PR 19b review (retrieval and its eval; reviewer: Claude Sonnet 5.5, pr-reviewer)

Verdict: the metric functions, the default rule and the search SQL match the spec; no wrong metric value and
no crashing query (a fuzz of 2,704 questions through the OR tsquery gave 0 errors). The reviewer ran the suite,
the fuzz, scratch tests for each behaviour and about 70 mutants in a temp copy, with no OpenAI call and no live
database.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | A cap stop or any reranker error mid-eval threw the whole report away (no rows, no file, spend unreported); invalid outputs gave a traceback | **Real** | Stop errors end the eval with what it has; tested with a cap refusal, an invalid output and a transient error |
| 2 | A budget stop inside `fixed + hybrid+rerank` marked every later row "not run", free `structure` rows included, and a default was still printed from one strategy | **Real** | Free rows of both strategies run first, rerank rows last; no default unless every strategy has a complete row |
| 3 | The loader let a quote span a heading, run from a paragraph into a table row, or cross a whitespace-only line, all unfair to `structure`; `str.count` missed overlapping occurrences | **Real** | Every covered line is checked (blank, heading, fence, table row); occurrences counted with a lookahead |
| 4 | Non-UTF-8 file escaped as a traceback; repeated YAML keys were silently resolved; the question was not NFC | NIT | `EvalSetError`; repeated keys refused; question normalized |
| 5 | Passages could forge `</passage>` tags; the reranker lost the cost of a failed call | NIT | Angle brackets escaped; the exception's cost is kept |
| 6 | The budget check and the preview assumed one attempt per rerank call; `--k 0` / `--runs 0` accepted | NIT | Budgeted at `MAX_ATTEMPTS`; positive ints only |
| 7 | 20 surviving mutants: candidate order in `choose`, fts vs hybrid order, the 95% level, pair length, the model and strategy filters of the completeness check, fts ranking, the RRF and candidate constants, `index_version` in the stale check, the budget boundary, K, top-5 tokens, MRR averaging, chunk length on `text`, the completeness check of the second strategy, the 1-3 bounds, strip, NFC, duplicate scores, the reranker's cap | Test gap | A test each |

`fts` skipping the completeness check is kept: it needs no vectors (decisions.md, week 4).

Mutation check after the fixes, temp copy, baseline first: the first 29 plus the reviewer's 20 and 13 for the
fixes. Two survived at first: the up-front completeness check of the second strategy (search also refuses, so
only the spend before the refusal differed) and "choose from one strategy" (no test had one strategy complete
and the other not). Both tests tightened; 34 of 34 in the second round. Full suite: 907 passed.

The first live run of the eval (25 private questions, $0.05) showed that most misses were not misses: the
sources restate each fact in many folders, and a gold set of at most three quotes per fact counts a correct
chunk from another folder as a miss. Measured recall was 0.30-0.45 for every row. The metric needs a pooled,
judged gold before its numbers mean anything; that is the owner's decision (spec change), see the week-4 spec.
Card 0015 records the duplicate chunks filling the top k.


## 2026-12-17 — PR 19b rework review (the judge, the label file, the blind check, the cost rule; reviewer: Claude Sonnet 5.5, pr-reviewer)

The first live run showed the quote gold undercounting (entry above). The owner kept the $2 cap, so the rework
judges the pool with `gpt-6-luna`, keeps the labels, checks the judge against `gpt-6.1-sol` and the owner on a
blind sample, chooses by cost, and holds every eval to half the cap (spec, "amended 2026-12-17"). The reviewer
read the diff and the spec, ran the tests and 43 mutants in a temp copy; no OpenAI call, no live database.
Verdict: no bug in the label keys, the budget arithmetic or the direction of the comparison.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | The sheet split a passage on `\n` but the parser on every `str.splitlines` boundary (`\x0b`, `\x1c`, `\u2028`, ...): a passage could forge an answer or a section header and corrupt the owner's kappa | **Real** | The sheet splits the passage the way the parser does; a test for each of the nine boundaries |
| 2 | A default was chosen from a stopped or partial table: rows complete from cached labels next to unjudged ones, or free rows with rerank never measured | **Real** | A default only from a finished table: no stop, no partial row, both strategies present. Replaces the earlier "every strategy has a complete row" |
| 3 | A stop in the rerank stage loses the rerank calls already paid; a rerun pays them again | Design | Kept: rerank output is not cached; at most the rerank stage (~$0.05) is redone. Recorded in decisions.md |
| 4 | A batch the judge never answers validly stops every rerun at the same place | NIT | The stop names the question; a rerun asks again (answers vary). A batch is not skipped: its rows would stay partial anyway |
| 5 | Any malformed line in the label file, such as one cut by a crash mid-append, blocked the eval until hand-edited | NIT | The file is a cache: bad lines are skipped, counted and printed, their pairs judged again; an append after a cut line starts a new line |
| 6 | The judge's per-call bound and the preview were not strict upper bounds (overhead under the instructions' size, no retry growth, a ceiling over both stages together) | NIT | The bound covers the instructions, the tags and a retry carrying the rejected answer; the preview takes a ceiling per stage |
| 7 | `judge-check` did not check that the index is current, so stale offsets could misplace the gold-hit exclusion; one chunk id per label key | NIT | A stale index is refused. One chunk per key is kept: a label is about the passage text, which includes its path |
| 8 | Surviving mutants: precision@5 and recall@10 averaging over runs, the batch split, judging after a stop, the one-line question and facts on the sheet, a second answer line, the CLI's eval cap; no test for a resumed stop with cached rows | Test gap | A test each, including an end-to-end CLI test that runs the eval and the blind check and shows each eval call refused at half the cap |

Mutation check after the fixes, temp copy, baseline first: 35 mutants over the judge, the label file, the
sheet, the stages, the choice and the CLI cap. Three survived the first round: recall@10 averaged from run 1
only (the fixture's top 10 holds every chunk, so recall@10 never differed between runs), judging after a
rerank-stage stop (no finished rerank run had unjudged chunks), and a choice next to a partial row without a
stop (labels read with no judge). Tests now use a top 2 or 3 where the fixture is too small; 35 of 35 in the
second round. Full suite: 940 passed.

Live runs (private set, $0.097 and $0.035 with the label file): with judged relevance recall@5 is 0.74-0.84
for the free rows and 0.92-0.96 for rerank; the judge marked 51 of 52 gold-quote facts. Between the runs the
owner fixed q17, whose only fact was a duty line rather than the job itself; the choice then moved from
`fixed + vector` to `structure + hybrid+rerank` (interval [+0.02, +0.24]). Rerank and judge are the same
model, so the blind check decides whether that gain is real.

## 2026-12-17 — PR 19c review (the letter agent; reviewer: Claude Sonnet 5.5, pr-reviewer)

Nothing blocking: no false pass in the specified checks, the state machine's conditional writes held, every
call carried the run's id. The reviewer ran the tests and 38 mutants in its own copy with its own database,
with no OpenAI call and no live database.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | An unexpected error (a bug, a database error) left the run `running` until a later command swept it | **Real** | Marked `failed` with class `internal`, then raised; tested |
| 2 | The heartbeat was written only at a turn's start; a turn retrying for 12+ minutes could be swept while alive | **Real** | Written before every attempt (`agent_turn(before_attempt=...)`); tested that a retry refreshes it and that a swept run stops before the retry |
| 3 | Numbers ignored magnitudes and thousands groups: "2.5K" passed against "2.5M", "1000" failed against "1,000" | **Real** | K/M/B/тыс/млн/млрд are part of the token; `,ddd` groups are thousands; tested |
| 4 | A marker inside the line passed when another marker ended it | **Real** | Any marker outside the trailing group fails |
| 5 | Cancelling a query embedding or a rerank left its ledger row `started` | NIT | Marked `cancelled` with its estimate; a second Ctrl-C now stops the process |
| 6 | A number from the vacancy passes in any line, so an injected "10 years of Rust" echoing the vacancy passes the hard checks | Design | Kept: the check cannot tell the employer's number from a claim. Card 0017 for 19d's judge; pinned by a test named as a known limit |
| 7 | Numbers in the vacancy's title were not the vacancy's | NIT | Title and company join the vacancy text for the checks |
| 8 | Whether the API accepts id-less function calls after a reasoning item was unverified | False alarm | The live smoke run's turns did exactly that and were accepted |
| 9 | 11 surviving mutants: the 8 s wait, the per-turn input estimate, the sweep's 10 minutes, the turn heartbeat, out of credits in a search, the search record's lost-run stop, the shield on the cancelled write, a lookbehind, the provider's cut and failed turns | Test gap | A test each, except the shield (a second cancel during the write; NIT) |

**The implementer's mistake: two test runs on one database.** The first mutation check and the review ran
against `job_radar_test` together. Both saw failures that were contention: one test failed on the
implementer's side and passed alone; the reviewer saw an index lock and random failures. The first
mutation results were discarded and the check rerun alone. Rule added to CLAUDE.md: one test run per test
database at a time.

Mutation check after the fixes, alone on the test database, baseline first: 61 mutants over the hard checks,
the loop, the turn's retries, the provider and the CLI cap, 60 killed. The survivor is equivalent: dropping
the lost-run stop in the search record changes nothing observable, because the next heartbeat (before any
spend) stops the run anyway. Full suite: 1,021 passed, 1 skipped (the live smoke test). Injection smoke test against `gpt-6-luna`: 5 of 5
passed, $0.0028 (decisions.md).

## 2026-12-18 — PR 19d review (the judge and the letter eval; reviewer: Claude Sonnet 5.5, pr-reviewer)

Nothing blocking. The rate arithmetic, both bootstraps, the model rule, the pair-only table, the label keys,
the judge prompt's delimiting and the blind sheet held. The reviewer ran the letter tests and 49 mutants in its
own copy with its own database (`job_radar_rev19d_test`), with no LLM call, while the implementer's mutation
check had `job_radar_test`: the rule from 19c, applied.

| # | Finding | Verdict | Resolution |
|---|---|---|---|
| 1 | An exception from the writer (the agent re-raises after marking the run `internal`) ended the eval with a traceback, and the run never reached the slot file: every rerun would write and pay for it again | **Real** | The CLI's writer raises `WriteError` with the run id; the eval records the run in its slot and stops. `internal` joined the stop classes: after the fix, a rerun writes the slot again; tested |
| 2 | After one slot of a pair failed for good, the other letter was still written and judged, though the pair could never complete | **Real** | The pair is dropped: the other letter is not written, or not judged if it exists, and its slot is not counted as open; tested |
| 3 | `--budget-usd nan` disabled the budget stop (every comparison with nan is false) | NIT | Budgets must be positive and finite, for the RAG eval and its check too; tested |
| 4 | A model's cost summed only the winning run of each slot, so failed attempts were free and the cost tiebreak favoured the model that fails more | NIT | Cost counts every run of the slot; tested |
| 5 | The judge check ranked letters by bad lines including code-labelled ones, which the sheet does not show; a letter could even have no sheet line | NIT | Only the judge's lines count, and a letter without one is not picked; tested |
| 6 | The stop message can carry a provider error's text | Kept | It goes to the terminal and the private dir only, never to a tracked file |
| 7 | 8 surviving mutants: the upper percentile index, the `< 0` boundary of the model rule, the 1.5 margin, the A side of the judged-pair check, a ledger error while judging, the judge/labels guard, the estimate from earlier runs, the judge batch size (4 more were cosmetic or equivalent) | Test gap | A test each; the spent-before-the-run case is pinned too |

**Caught before the review, by the implementer:** the spec's folder rule ("the company's slug prefixes a folder
name") missed 7 vacancies of the live pool whose company has an application folder, among them the very job of
its folder. Seen while previewing the proposed list; the rule now compares first words (spec amendment).

Mutation check of the implementer, alone on the test database, baseline first: 34 mutants over the rate, the
bootstraps, the model rule, the run, the slot states, the judge and the sheet, 30 killed. The 4 survivors (both
percentile cuts, the 1.5 margin hidden by float rounding at the boundary, a letter with exactly one claim) got
tests, and the new folder rule got one more mutant. After the review fixes, 18 more mutants over the reviewer's
survivors and the new code: all killed, one after its test was rebuilt (a tie in the worst-letter ranking hid
the rule).

