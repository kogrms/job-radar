# Architecture — what job-radar is at the end of week 7

A personal pipeline that finds vacancies, decides which ones are worth the owner's time, and prepares the
application. The owner makes every decision and submits every application by hand: there is no auto-apply and
no browser automation.

Source plan: `/Users/k/job-search/ai-engineer-plan.md`. Week numbers below (W1–W7) refer to it.

## Big picture

```
 SOURCES                      PIPELINE (arq workers on Redis, state in Postgres)                    HUMAN
 ───────                      ─────────────────────────────────────────────────                     ─────
 Ashby  ─┐                  ┌──────────┐   ┌────────────┐   ┌─────────────┐   ┌──────────┐
 Greenh. ─┤  collectors     │ 1 extract│──▶│2 eligibility│──▶│ 3 score vs  │──▶│ 4 digest │──▶ Telegram bot
 Lever  ─┼─▶ (W1) ──upsert─▶│  fields  │   │ yes/no/     │   │   CV        │   │  + HITL  │    Next.js UI (W6)
 Workable┤   canonical id   │  (W1)    │   │ unknown(W2) │   │ cascade:    │   │  (W2)    │      │
 hh.ru  ─┤   open/close     └──────────┘   └─────┬───────┘   │ local→strong│   └────┬─────┘      │ "apply"
 TG chan.┘   events                              │unknown    │ (W2, W4)    │        │            ▼
                                                 └──────────▶└─────────────┘        │   ┌────────────────────┐
                                                   to human                         └──▶│ 5 letter agent     │
                                                                                        │ RAG over cv.md,    │
                                                                                        │ log.md, past apps  │
                                                                                        │ claims → citations │
                                                                                        │ SSE streaming (W3) │
                                                                                        └─────────┬──────────┘
                                                                                                  ▼
                                                                                   owner edits, submits by hand

 CROSS-CUTTING
 Langfuse (W1)   every LLM call: prompt version, tokens, cost, latency; eval datasets
 Evals (W1, W4)  extraction, eligibility benchmark, scoring set, letter judge; Inspect AI; CI regression gate
 Safety (W4)     vacancy text is untrusted: no tools in extraction, prompt-injection set in CI, PII masking
 MCP server (W5) Claude Code talks to the vacancy DB: search, get, explain score, propose decision (write via HITL)
```

## Components

| Component | What it does | Tech | Week |
|---|---|---|---|
| Collectors | Poll public ATS board APIs (later hh.ru, Telegram channels). Store raw text at first sight. Emit opened / changed / closed events | httpx, arq cron | W1 (ATS), later others |
| Vacancy store | One row per canonical id (`source`, `org`, `job_id`), idempotent upsert, event log, `dedup_key` across sources | Postgres, SQLAlchemy 2 async, Alembic | W1 |
| Extraction | Text → typed fields (location quote, workplace type, countries, salary, stack). Validated, one retry, invalid rate tracked | Pydantic, LLM structured output | W1 |
| Eligibility classifier | "Can the owner take this from Serbia with a Russian passport?" → yes / no / unknown. Unknown goes to the human | LLM + rules; benchmark of 191 hand-labeled wordings | W2 |
| Scoring | Fit against the owner's profile (target roles, core stack, not-a-fit list): `fit` step after extract, high / low / unclear with a quote. Shadow first: shown in Why after a decision, compared with the owner's taps (`report fit`), filters nothing until measured | API model (luna); local model cascade W4 | W3 (shadow since 2026-12-07) |
| Workflow state | Each step's status, result and error stored separately; steps idempotent; resumes after `kill -9` | Postgres (`step_runs`, state-based reconcile, leases with fenced commits) + arq cron | W2 |
| Telegram notifications | One message per shown vacancy, buttons apply / skip / why; every decision becomes a label; 30% of `no` decisions shown unfiltered | Outbox table + sender cron (at-most-once), own httpx client, bot process in its own container | W2 |
| RAG | Chunks of `cv.md`, past application folders and repo docs (`log.md` left out, week-4 spec), two chunking strategies; hybrid search + reranking (default `structure + hybrid+rerank`, chosen by `rag eval`); recall@k and precision@5 on judged relevance, the judge checked blind by the owner (`rag judge-check`) | pgvector + Postgres FTS, `text-embedding-3-small`, `gpt-6-luna` rerank and judge | W4 (plan W3) |
| Letter agent | Writes a cover letter draft (`job-radar letter write ID`, week 4) and later screening prep; every fact line cites a chunk the run retrieved, checked in code (markers, numbers, contacts, shape) with one repair turn; runs stored with their evidence. `letter eval` measures the unsupported-claim rate of two models on 20 frozen vacancies: a `gpt-6.1-sol` judge labels every line against its cited chunks, cluster bootstrap by letter, first pass vs final, owner's blind check on 5 letters (`letter judge-check`) | Responses API tool loop (`gpt-6-luna`, encrypted reasoning passed back), SSE in week 5 | W4 (plan W3) |
| Evals | Frozen scoring set, eligibility benchmark, model table (accuracy × p50/p95 × cost × invalid rate), LLM judge, CI gate | Inspect AI, Langfuse datasets, GitHub Actions | W1 baseline, W4 |
| MCP server | Tools: `search_vacancies`, `get_vacancy`, `explain_score`, `propose_decision` | MCP Python SDK | W5 |
| LangGraph variant | The letter step re-implemented on LangGraph to compare with our own orchestrator | LangGraph, PostgresSaver, `interrupt()` | W5 |
| Web UI | Inbox with score explanations, same HITL buttons as the bot, streaming letter with abort that reaches the LLM call | Next.js App Router, TypeScript | W6 |
| Operations | Provider rate limits with backoff, fallback model, timeouts; `docker compose up` in 10 minutes | — | W6 |

## Notifications (W2, PR 9)

```
 eligibility_llm done ──▶ enqueue cron ──▶ notifications (outbox) ──▶ sender cron ──▶ Telegram ──▶ owner
   (step_runs)            every minute     one row per vacancy,       sweep, claim,        plain text,
                          yes / unclear /  ever; decision snapshot    send once, record    no decision shown
                          30% sample of no
```

- **An outbox beside the engine, not a pipeline step.** A step is re-run, skipped, revived and reclaimed; a
  message sent from one would be duplicated or lost. A cron turns `done` decisions into rows of
  `notifications` (unique per vacancy); a second cron sends them.
- **At-most-once.** Each send is claimed in the database (advisory lock + `SKIP LOCKED`), sent with no
  transaction open, and recorded fenced on its send id. Only a closed list of answers means "certainly not
  delivered" and goes back to the queue; any other outcome is `unknown`: never resent by the sender, listed by
  `job-radar notifications status`, resent only by `job-radar notifications resend`.
- **Gate:** 09:00–21:00 Europe/Belgrade, 15 messages per rolling hour, ≥ 1.1 s apart, a pause that doubles
  on outages and survives restarts. All times from an injected clock (tested at the DST change).
- **Unfiltered sample:** p = 0.30 of `no` decisions, seeded by vacancy id with its own salt, shaped exactly
  like a shown message (the renderer never sees the decision), so the owner's labels measure recall.
- **No bot framework:** five Bot API calls on httpx; the token never reaches an error, a log line or the DB.
- Vacancies left without a decision are counted by cause and announced once a day, not messaged one by one.
- **The bot process** (compose service `bot`, PR 9b): long polling, no published port, no OpenAI key. It
  answers only the owner in a private chat (`/start`, `/status`); everyone else is ignored with a log line.
  Without an owner id it runs in setup mode and logs who sent `/start`. Updates are handled one at a time;
  the offset lives in memory, so a crash re-delivers the update in hand, and transient faults are retried
  without moving it. It shares the database with the worker but never writes the sender's state.
- **Labels (PR 10a).** A delivered vacancy message has apply / skip / why (and a reason row after a skip).
  Every tap is an append-only row of `decision_events`, unique by Telegram's `update_id`; the label is the
  `human_decisions` view (current decision, its reason, the first decision for recall). Messages are edited by
  rebuilding them from state, so edits are idempotent; the bot edits right after a tap, and the sender repairs
  any message whose edit did not land, inside the sending window, one edit per claim slot.
- **Recall (PR 10b).** `job-radar report recall --since DATE`: TP from the filtered part, missed positives
  estimated from the unfiltered sample (k / p), an exact Poisson interval; everything not answered is shown
  beside the estimate, never in it.

## Data

- **Public repo:** code, synthetic fixtures, docs. **Private dir** (`/Users/k/job-search/`): past decisions,
  vacancy texts, labels, CV. The repo reads it by path from env; CI never sees it.
- **Postgres tables (grow by week):** `vacancies`, `vacancy_events` (W1) → `step_runs` (every step's result,
  extraction included), `human_decisions` (W2) → `rag_documents`, `rag_chunks`, `rag_embeddings` (W4) → `eval_runs` (W4).

## What the finished repo shows

1. `docker compose up` brings up everything, Langfuse included.
2. README with this diagram, the eval table, "what broke and how it was fixed", own orchestrator vs. LangGraph.
3. Published eligibility benchmark.
4. 2–3 minute demo video including `kill -9` mid-workflow.
