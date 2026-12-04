---
status: done
found: 2026-12-04, PR 8 plan (owner + orchestrating session)
week: 2
closed_by: 1453b45
---

# Write the eligibility LLM prompt, firewalled from every held-out set

PR 8 adds an LLM eligibility classifier next to the frozen rules. Its honest number comes from label sets the
prompt author has never seen. The orchestrating session has seen all of them, so the prompt is written by a
separate session that gets **only the 191 set and the labeling rules below**. This card is that session's brief.

## The question

One location text in, one verdict out: "Can the owner take this job while living in Serbia with a Russian
passport, without moving?" — judged from the text only. Outcomes `yes` / `no` / `unclear`; `unclear` goes to
a human and is the safe answer when the text does not settle it. Costs: `yes` for a `no` wastes an application;
`no` for a `yes` silently drops a fitting job (the worst error, nobody ever sees it).

Input in production is the `location_raw` field each collector builds; read `src/job_radar/collectors/*.py`
(`join_locations`, Himalayas `_location`) for its shape. The 191 set holds a different style: location quotes
from posting texts. The prompt must handle both.

## Labeling rules (owner's, final)

- Serbia named (alone, in a country list, a Belgrade office) → `yes`. An office in Novi Sad or Kraljevo → `no`.
- Worldwide / anywhere / global → `yes`. Explicit "candidates from Russia considered" → `yes`.
- A time-zone band or list that covers Serbia (UTC+1 in winter, UTC+2 in summer) → `yes`.
- Region only (Europe, EMEA, "Europe or Ukraine") → `unclear`: for a Russian passport a region often hides an
  entity or citizenship restriction.
- Bare "Remote" with no geography → `unclear`.
- EU / a named country list without Serbia / US-only / an office elsewhere → `no`. A relocation offer → `no`.
- Russia excluded as a *place* ("worldwide except Russia") does not exclude the owner: judge the rest.
  Excluding *people from* Russia ("cannot hire from Russia") → `unclear` (may mean citizenship). Excluding
  Russian *nationals / citizens / passport holders* → `no`. A Belarus-only exclusion never applies.

## Allowed

- `/Users/k/job-search/_support/prompt-session/eligibility_191.csv`: columns `id, text, label, note`.
  Private: never copy rows into the repo, tests, commits or traces pushed anywhere.
- Repo code: `src/job_radar/llm/`, `src/job_radar/extract/` (the pattern to follow), collectors, `config.py`,
  `steps/`, `tests/llm_fakes.py`, `scripts/eval_extract.py`, `scripts/eval_eligibility.py` (report format).

## Forbidden — do not open, grep, list or query

- `/Users/k/job-search/_support/eligibility_heldout*`, `eligibility_labels.csv` (use the sanitized copy),
  `_support/evals/`, anything else under `/Users/k/job-search/`.
- `docs/decisions.md`, `agent-log.md`, `docs/tasks/0003`–`0005`, `evals/eligibility_challenge.csv`,
  `src/job_radar/eligibility/rules.py`, `tests/test_eligibility_rules.py`: they carry held-out error analysis
  or were written against it.
- The database beyond what the LLM ledger writes: no `psql`, no hand-written SQL, no `docker exec`, no
  `job-radar` CLI commands that read vacancies. Live `location_raw` values include the fresh held-out batch.
- Git history of the files above (`git log -p`, `git show`, `git diff` against other branches).

If a needed fact seems to live in a forbidden file, stop and ask the owner.

`docs/specs/week-2.md` (PR 8, step 2) still says the prompt is written on the 191, the 60 and the challenge set
by an author who has seen all three. That plan is superseded by this card (decided 2026-11-23): 191 only.

## Deliverables

1. `src/job_radar/eligibility/llm_prompt.py`: `EligibilityVerdict` (strict schema: `label`, a short `reason`,
   `evidence` — an exact span of the input or null), `INSTRUCTIONS`, `PROMPT_VERSION = "eligibility-v1"`,
   `PROMPT_SHA`, and `render_location(text)` with content-derived BEGIN/END markers as in `extract/prompt.py`
   (the text is untrusted data).
2. `scripts/eval_eligibility_llm.py` on the `LLM` client: `--file` (a path, required), `--model`,
   `--reasoning-effort`, `--max-cost` (default $0.10, refuses above it), `--dry-run` (cost preview, no calls),
   `--errors`, `--out` (per-row predictions to a private path). Same report as `eval_eligibility.py`: confusion
   matrix, the two costly error counts, the unclear rate, weighted by `n_postings` when present, plus cost.
   **Freeze gate:** a file whose name contains `heldout` is refused unless its sidecar `.meta` has a
   `prompt_sha=` equal to the current `PROMPT_SHA`. The orchestrating session writes that line at freeze time.
3. Tests with `FakeProvider` (no network): schema strictness, markers, evidence must be a span of the input,
   the freeze gate (refuses without / with a wrong sha, runs with the right one), the cost cap.
4. Iterate on a fixed split of the 191 set (seed 20261204: ~130 dev rows to look at, the rest validation, read
   only once at the end). Report dev and validation numbers for `gpt-6-luna` (effort low) and `gpt-6.1-sol`,
   cost per row, and a short log of prompt changes with the dev number after each. All of it is in-sample.

Spend cap for the whole task: $1 (the ledger counts it; `job-radar status` is not needed, the eval prints cost).

Out of scope: the pipeline step, the cascade and decision policy, chain wiring, any change to the rules.

## Hand-off

Leave work uncommitted or on branch `w2-eligibility-prompt`; commits only with the owner's OK and the
repo's agent trailer. The final report lists: the files opened outside the allowed list (expected: none),
`PROMPT_SHA`, model and params, total spend, the numbers above. After that the prompt is frozen: no edits
until the held-out sets are scored once.

## Resolution (2026-12-04)

Done by the separate session: prompt `eligibility-v1`, eval script with the freeze gate, 27 tests (9 mutants,
all killed). It reported no forbidden file opened; the full pytest run and its mutation copy touched the
forbidden tests and `rules.py` only through pytest's summary line. Held-out results: docs/decisions.md,
2026-12-04.
