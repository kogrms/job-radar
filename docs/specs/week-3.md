# Week 3 — fit gates the bot

Draft 4 (2026-12-14), after spec review rounds 1–3 (agent-log.md, "week-3 spec review").

## State at the start (2026-12-14)

- **The fit step.** `fit` (PR 16) judges every vacancy with a done `extract` against the owner's private
  profile: `high` / `low` / `unclear`, with a quote and the target role. It runs in shadow: it filters
  nothing, and Why shows it only after the owner has decided (decisions.md 2026-12-07).
- **What the bot got.** In the 8 days to 2026-12-14 the bot enqueued 126 vacancy messages:
  - 98 `filtered`: 9 fit `high`, 89 `low`;
  - 28 `sample`: all `low`.
  - The owner reports most of them as the wrong role or stack.
- **The fit report.** `job-radar report fit --since 2026-12-07` covers 53 decided messages:
  - skips: 41 of 42 are `low`;
  - applies: 4 `high`, 7 `low`. All 7 `low` applies are roles the owner later ruled out and wrote into the
    profile (Java/Go staff, data engineering, data annotation, an AI-transformation lead). They are not
    losses against the current profile;
  - the one `high` skip was an AI deployment role, skipped for stack.
- **Volumes, all time, by eligibility × fit (latest runs):**

  | eligibility \ fit | high | unclear | low |
  |---|---|---|---|
  | yes | 43 | 10 | 645 |
  | unclear | 3 | 0 | 27 |
  | no | 34 | 4 | 503 |

  In the last 14 days, eligibility `no` with fit high or unclear: 17.
- **Why now.** The 2026-12-07 decision allowed filtering once the table held ~50 negatives; it holds 42. The
  owner asked for the filter on 2026-12-14; PR 18b records that override in decisions.md.

## PR chain

Two PRs, so the gate can be switched off without a downgrade (migrating the live DB needs the owner's OK).
Both touch the notification policy and a migration, so both go to the independent reviewer.

### PR 18a — record the fit at enqueue (schema, no behaviour change) ⚠

**Goal.** Every vacancy notification records the fit it was enqueued with. Nothing changes in what is sent.

**Schema** (one migration). New columns on `notifications`:
- `fit_run_id`: FK to step_runs, nullable;
- `fit_label`: `high` / `low` / `unclear`, nullable;

Constraints in 18a:
- `fit_label IN ('high', 'low', 'unclear')`;
- `fit_label IS NULL` ⇔ `fit_run_id IS NULL`.

18a rows of every kind carry any fit label, including `low` on `filtered` and `sample`: the policy has not
changed yet. Nothing in 18b may reject them (see `gated`).

**Enqueue.** When the chain has `fit` and the current fit input has a `done` run, the row stores
`fit_run_id` and `fit_label`, and the snapshot stores a `fit` object: label, role, reason, evidence, prompt
version, profile sha, input hash. Otherwise these stay NULL, and the row is enqueued exactly as today.

**Why.** For rows with `fit_run_id`, `_fit_lines` shows the snapshot's fit, labelled "Fit at enqueue". Rows
without it fall back to the latest fit run, labelled as today ("shadow, does not filter").

**Downgrade.** Drops the columns. Nothing depends on them yet.

**Verify.**
- Migration up and down, on `job_radar_test` only.
- The fit is recorded only when the fit input is current: a stale fit run (old profile sha) leaves NULL.
- The snapshot fit equals the run's result.
- Why is pinned before and after a decision, with and without `fit_run_id`.

### PR 18b — the gate ⚠

**Goal.** A vacancy reaches the bot only if eligibility shows it AND its current fit is `high` or `unclear`.
A blind 10% sample of fit `low` still reaches it, to measure what the gate loses.

**Setting.** `FIT_GATE`, default on.
- Gate on and the chain has no `fit` step: the profile is missing, unmounted or empty. The enqueue then sends
  nothing new. It counts every shown candidate under a cause `no_fit_step`, and the summary tells the owner to
  mount `PROFILE_FILE`. It never falls back to sending unfiltered.
- `FIT_GATE=false` is the rollback. It restores today's policy. Those rows still record `fit_run_id` and
  `fit_label` (as in 18a) but are not gated. The downgrade is not the rollback.

**A row is gated or not, and that is stored.** New column `gated boolean NOT NULL DEFAULT false`, set by the
pass that wrote the row. Everything that differs between "before or without the gate" and "with the gate"
reads this column, never a timestamp. This covers rows from 18a, rows written with `FIT_GATE=false`, and the
gate being switched off and on again.

**Policy for gated rows.** The rows are eligibility; the columns are the current `fit` run, which must be
`done`:

| eligibility \ fit | high / unclear | low, fit draw < 0.10 | low, otherwise |
|---|---|---|---|
| yes / unclear | `filtered` | `fit_sample` | not sent |
| no, eligibility draw < SAMPLE_P | `sample` | not sent | not sent |
| no, otherwise | not sent | not sent | not sent |

- **Owner's choices (2026-12-14).** `FIT_SAMPLE_P` = 0.10, salt `fit-sample-v1`, independent of the
  eligibility salt and the shadow salts. About one low-fit message a day at the current volume.
- **The eligibility sample becomes "rejected among vacancies that fit".**
  - Before the gate it was ~28 messages a week, all fit `low`. After it, at SAMPLE_P = 0.30, it is about
    2–3 a week out of ~8. The owner kept SAMPLE_P at 0.30 (2026-12-14); p must stay inside (0, 1), because
    recall's `estimate` requires it.
  - Recorded in decisions.md as a change to the 2026-11-16 sample.
- **What each row stores.**
  - Every vacancy row keeps `sample_p` / `sample_salt` / `sample_draw` as today, so recall's `ps` stays one
    value.
  - Every gated row also stores `fit_sample_p` / `fit_sample_salt` / `fit_sample_draw`, and `fit_run_id`
    and `fit_label`.
- **`fit_sample` is blind.**
  - Before a decision, Why is the same for every kind. `render_vacancy` gets a `Card` without the kind, and
    this is unchanged.
  - After a decision Why names the kind:
    - `fit_sample`: "sample of fit-low vacancies (p = 0.10)";
    - gated `sample`: "sample of location-rejected vacancies that fit (p = …)".
  - The Why query in hitl.py selects `gated`, `fit_sample_p` and the snapshot fit.

**Constraints** (migration):
- `kind_known` (from `NOTIFICATION_KINDS`) gains `fit_sample`.
- `gated_fields`: `gated` ⇔ the three `fit_sample_*` are NOT NULL. A gated row also has `fit_run_id` set.
- `fit_sample_is_gated_low`: a `fit_sample` row is gated, has eligibility `yes` or `unclear`,
  `fit_label = 'low'`, and `fit_sample_draw < fit_sample_p`.
- `gated_shown_is_not_low`: a gated `filtered` or `sample` row has `fit_label` ≠ `low`.
- `kind_fields`, `filtered_is_shown` and `sample_is_drawn_no` are unchanged.
- Every existing row has `gated = false`, so each new constraint holds for it by construction. A migration
  test runs the upgrade over 18a rows of every kind and label (low `filtered`, low `sample`, no fit).

**When fit is consulted.** Only for a vacancy whose current eligibility decision is shown: `yes`/`unclear`,
or `no` with draw < SAMPLE_P.
- The current fit input comes from `engine.desired_inputs(...).get("fit")`.
- Absent means extract is not done yet, so fit has no input: the vacancy waits.
- An unsampled `no` never waits for fit and never gets a fit cause.

**Settled without recomputing.** This mirrors the existing shortcut for an unsampled `no`, including its use
of the latest non-skipped run (`_UNDECIDED_SQL`):
- A shown candidate is skipped without `desired_inputs` only if its latest non-skipped fit run is `done` and
  `low`, and either its eligibility decision is `no` (a sampled `no` with fit `low` is never sent, at any fit
  draw) or its fit draw is ≥ 0.10.
- If that run is pending, running or failed, the vacancy takes the cause path below. This is the case after
  a profile edit: the old `done` run is no longer the latest.
- A `done` `low` run with draw < 0.10 still calls `desired_inputs`, to confirm it is current before a
  `fit_sample` insert.
- A stale `low` run whose re-run has not been created yet (a profile edit before `reconcile_steps` runs) is
  skipped for that pass. This is accepted: the next pass sees the new run.
- **Review fix (2026-12-15).** Among those runs, a run judged against the current profile sha comes first,
  then the latest by id. A reverted profile makes an older run current again without creating a new one (the
  input hash is unique); by id alone the abandoned profile's newer `low` would settle the vacancy for good.
  Accepted gap: posting content that flaps back (A → B → A) with the same profile still picks B's run; such a
  vacancy stays unsent until its next input change.
- A test counts `desired_inputs` calls per pass, including a sampled `no` with fit `low` and draw < 0.10. Other tests cover a stale `low` run with a pending new run
  (counted `fit_held`) and with a failed one (counted `fit_failed`).

**Undecided causes.** Computed in Python in the same pass, for shown candidates only: SQL cannot see the
draw. The pass stores them in `sender_state.undecided` as today.
- `fit_failed`: the current fit run failed.
- `extract_failed`: extract failed for the current content, so fit has no input.
- `fit_held`: neither of the two, and the eligibility run finished over an hour ago without a done current
  fit.
  - The clock is the eligibility run's `finished_at`.
  - After a profile edit that run is days old, so every shown candidate whose re-run is pending counts as
    held at once.
- `no_fit_step`: see Setting.

`UNDECIDED_CAUSES` in render.py gains these four keys.
- The summary header becomes "vacancies are waiting for a decision".
- The retry hints name `--step extract` and `--step fit`; for `no_fit_step` the hint is "mount
  PROFILE_FILE".
- `/status` shows the same counts.
- `report recall`'s line "vacancies without a decision" reads the stored `sender_state.undecided`, so it
  includes the new causes.

**Profile edits.** Every edit changes `profile_sha`, so fit re-runs over all open vacancies (~1 000,
1.5–2 h).
- During the re-run, shown candidates count as `fit_held` and the daily summary may fire once. This is
  accepted.
- After it, a vacancy that was fit `low` and not sent can turn `high` and be sent. That one-off release is
  accepted and not marked. The sender orders unsent rows by `backlog`, then `first_seen_at` ascending, so
  such a release goes out ahead of fresh vacancies (within the existing spacing and daily cap). The sender
  is not changed. `backlog` keeps its meaning (first seen before `live_since`).

**Report** (`report fit`):
- **Gate section.** Gated `fit_sample` rows with status `sent`:
  - answered and applied counts, with unanswered shown as a worst case; `cancelled_closed` is excluded;
  - p is read from the rows, and windows with mixed `fit_sample_p` are refused (pick a later `--since`);
  - grouped by `snapshot->'fit'->>'profile_sha'`, one line per profile version, because profile edits are
    routine. A pooled line is printed under a warning that the profile changed inside the window;
  - the estimate of applies lost is `k / p` with a Garwood interval. At k = 0 it prints the upper bound
    (`fn_bound_k0`) and no point estimate. Both reuse recall.py's functions.
  - The report states what a month can tell: ~30 samples, so k = 0 still allows up to ~30 lost applies at 95%.
- **Decision rule, printed with it.** Any apply in `fit_sample` means a profile miss. File a task card with
  the posting's role (no company name), and fix the profile or raise p.
- **Shadow section.** Rows that are not gated, as today. For rows with `fit_run_id` it uses the fit at
  enqueue, not the latest fit.

**Recall** (`report recall`):
- `counts` gains `fit_sample`, printed as its own line and listed under "not in the estimate". It is excluded
  from TP, from k and from the answered and unanswered sums.
- A window that holds both gated and non-gated vacancy rows is refused: the populations differ.
- New `--until` (a date, exclusive, Belgrade midnight like `--since`), so the pre-gate window stays readable:
  `--since <old> --until <deploy day>`.
- The refusal message names a `--since` that works: the first Belgrade day after the last non-gated row. A
  test runs the suggested command and checks it is accepted.
- Expect "no estimate" for weeks after the gate: the gated eligibility sample is 2–4 messages a week.

**Other touched places.**
- The `kind` column width in ops.py and cli.py (`fit_sample` is 10 characters).
- The `backlog` column comment in models.py is checked; its meaning does not change.

**Downgrade.** It raises if `fit_sample` rows exist: the mark cannot be kept. Otherwise it drops `gated`,
the `fit_sample_*` columns and the new constraints, and restores `kind_known`.

**Out of scope.**
- Profile edits: the profile is private and edited by the owner.
- Fit prompt changes.
- A frozen fit eval set: week 4.
- Re-sending vacancies that were skipped or filtered before the gate.
- The one row that was queued when the gate started.

**Verify.**
- **Unit tests.**
  - The policy table, cell by cell, with both boundaries of each draw.
  - `FIT_GATE` off reproduces today's policy and writes non-gated rows.
- **Integration tests** (test DB):
  - the enqueue waits for fit, and a stale fit (old profile sha) does not count;
  - an unsampled eligibility `no` with no fit run has no cause;
  - `fit_failed`, `extract_failed` and `fit_held` are counted, with the clock at eligibility `finished_at`;
  - a stale `low` run plus a pending new run counts as `fit_held`; plus a failed new run, `fit_failed`;
  - `no_fit_step`: gate on, with the profile missing or empty, sends nothing and is counted;
  - a profile change turns a fit-low unsent vacancy `high`: it is sent;
  - `FIT_GATE` on, then off, then on: every row's `gated` matches the pass that wrote it;
  - two enqueue passes running at once insert one row;
  - the number of `desired_inputs` calls per pass is bounded by shown candidates;
  - the new constraints reject:
    - a `fit_sample` with fit `high`;
    - a gated `filtered` with fit `low`;
    - a gated row without `fit_sample_*`.
    They accept a non-gated `filtered` with fit `low`.
  - the 18b upgrade runs over populated 18a rows; the downgrade raises when `fit_sample` rows exist.
- **Reports and bot text.**
  - `report recall` and `report fit` on a window with all three kinds.
  - A window with mixed gated and non-gated rows is refused, as is a window with mixed `fit_sample_p`; the
    `--since` the refusal suggests is accepted; `--until` cuts the pre-gate window.
  - A window with two profile shas prints one line per sha.
  - The k = 0 output.
  - Why before a decision is byte-identical across the three kinds; after a decision each kind has its own
    mark.
  - The summary and `/status` text for each new cause.
- **Mutation check** on a temporary copy, with a baseline run first:
  - `kind_for`;
  - the fit-currency comparison;
  - the settled-without-recomputing shortcut;
  - the `fit_sample_is_gated_low` and `gated_shown_is_not_low` constraints.
- **Live, after the owner's OK to migrate the live DB.** One day of `enqueue_notifications` results by
  kind, plus the summary and `/status` counts.

## Owner's answers (2026-12-14)

1. `FIT_SAMPLE_P` = 0.10.
2. A pure back-end role stays "not a fit" even though a Backend CV exists. The profile is unchanged.
3. The eligibility sample after the gate keeps `SAMPLE_P` = 0.30.

Spec approved by the owner on 2026-12-14.
