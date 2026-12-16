"""Enqueue: decisions become outbox rows (docs/specs/week-2.md, PR 9, "Enqueue").

A state-based cron, not a pipeline step: a step re-runs, is skipped, revived or reclaimed, and a side effect
there is a duplicate or a lost message. Each pass looks only at candidates — open vacancies first seen at or
after NOTIFY_SINCE with no notification yet — and inserts one row for a vacancy whose CURRENT
`eligibility_llm` input (computed with the worker's own chain) has a `done` run that is shown: `yes`,
`unclear`, or `no` in the unfiltered sample. One row per vacancy, ever (a unique key); the decision
snapshot in it never changes.

The row also records the vacancy's fit at enqueue (docs/specs/week-3.md, PR 18a): the done `fit` run of its
current fit input, when there is one. With the fit gate on (PR 18b, `FIT_GATE`, the default) that fit decides
too: a shown vacancy is sent only when its current fit is `high` or `unclear`, plus a blind sample of fit-low
ones (`fit_sample`), and it waits until its fit is done. Such rows are `gated`; rows written with the gate off
follow the policy before it.

Vacancies without a decision are not messaged one by one (an LLM outage would make every new vacancy one);
they are counted by cause, stored for `/status`, and announced by one `summary` row per Belgrade date.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.models import FIT_LABELS, StepRun, Vacancy
from job_radar.steps.base import StepInput
from job_radar.steps.engine import Engine, _rowcount

BELGRADE = ZoneInfo("Europe/Belgrade")
# The unfiltered sample of `no` decisions (owner, 2026-11-16). The salt differs from both shadow salts, so
# the sample is independent of which vacancies the shadow models saw.
SAMPLE_P = 0.30
SAMPLE_SALT = "notify-sample-v1"
SHOWN = ("yes", "unclear")
# A vacancy counts as "without a decision" once its work has been stuck this long (failures count at once).
HELD_AFTER = timedelta(hours=1)
DECISION_STEP = "eligibility_llm"
EXTRACT_STEP = "extract"
FIT_STEP = "fit"
# The blind sample of fit-low vacancies under the gate (owner, 2026-12-14): it measures what the gate loses.
# Its salt differs from the eligibility sample's and the shadow salts, so the two samples are independent.
FIT_SAMPLE_P = 0.10
FIT_SAMPLE_SALT = "fit-sample-v1"
FIT_SHOWN = ("high", "unclear")
# Why a shown vacancy waits under the gate; counted beside the causes of `_UNDECIDED_SQL`.
FIT_CAUSES = ("fit_failed", "extract_failed", "fit_held", "no_fit_step")


def _draw(salt: str, vacancy_id: int) -> float:
    digest = hashlib.sha256(f"{salt}:{vacancy_id}".encode()).digest()
    return int.from_bytes(digest[:8]) / 2**64


def sample_draw(vacancy_id: int) -> float:
    return _draw(SAMPLE_SALT, vacancy_id)


def fit_sample_draw(vacancy_id: int) -> float:
    return _draw(FIT_SAMPLE_SALT, vacancy_id)


def kind_for(decision: str, draw: float) -> str | None:
    """`filtered` for what the policy shows, `sample` for a sampled `no`, None for the rest."""
    if decision in SHOWN:
        return "filtered"
    if decision == "no" and draw < SAMPLE_P:
        return "sample"
    return None


def gated_kind(decision: str, draw: float, fit: str, fit_draw: float) -> str | None:
    """The policy under the gate (spec PR 18b): what eligibility shows goes out if it fits; a fit-low `yes` or
    `unclear` goes out only in the fit sample; a sampled `no` goes out only if it fits."""
    if fit in FIT_SHOWN:
        return kind_for(decision, draw)
    if fit == "low" and decision in SHOWN and fit_draw < FIT_SAMPLE_P:
        return "fit_sample"
    return None


def belgrade_date(now: datetime) -> date:
    return now.astimezone(BELGRADE).date()


@dataclass
class EnqueueResult:
    enqueued: dict[str, int] = field(default_factory=dict)  # by kind
    requeued_reopened: int = 0
    undecided: dict[str, int] = field(default_factory=dict)
    summary_enqueued: bool = False


# The latest non-skipped run per step stands for the current one: a content change creates newer rows and
# supersedes the old pending ones. Good enough for counts; the enqueue itself checks the exact input hash.
_UNDECIDED_SQL = """
WITH cand AS (
    SELECT v.id, v.first_seen_at FROM vacancies v
    WHERE v.closed_at IS NULL AND v.first_seen_at >= :since
      AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.vacancy_id = v.id)
),
latest AS (
    SELECT DISTINCT ON (sr.vacancy_id, sr.step) sr.vacancy_id, sr.step, sr.status, sr.created_at
    FROM step_runs sr JOIN cand ON cand.id = sr.vacancy_id
    WHERE sr.step IN ('eligibility_rules', 'eligibility_llm') AND sr.status != 'skipped'
    ORDER BY sr.vacancy_id, sr.step, sr.id DESC
),
causes AS (
    SELECT CASE
        WHEN r.status = 'failed' THEN 'rules_failed'
        WHEN l.status = 'failed' THEN 'llm_failed'
        WHEN l.status = 'done' THEN NULL
        WHEN l.status IS NOT NULL THEN CASE WHEN l.created_at < :held THEN 'held_pending' END
        WHEN r.status IS NOT NULL AND r.status != 'done'
            THEN CASE WHEN r.created_at < :held THEN 'held_pending' END
        WHEN c.first_seen_at < :held THEN 'absent'
    END AS cause
    FROM cand c
    LEFT JOIN latest r ON r.vacancy_id = c.id AND r.step = 'eligibility_rules'
    LEFT JOIN latest l ON l.vacancy_id = c.id AND l.step = 'eligibility_llm'
)
SELECT cause, count(*) FROM causes WHERE cause IS NOT NULL GROUP BY cause
"""


async def count_undecided(session: AsyncSession, *, since: datetime, now: datetime) -> dict[str, int]:
    """Open vacancies since `since`, not notified, with no decision, by cause (all four keys present)."""
    rows = await session.execute(text(_UNDECIDED_SQL), {"since": since, "held": now - HELD_AFTER})
    counts = dict.fromkeys(("llm_failed", "held_pending", "absent", "rules_failed"), 0)
    counts.update({cause: n for cause, n in rows.all()})
    return counts


async def summary_counts(session: AsyncSession, *, since: datetime, now: datetime) -> dict[str, int]:
    """The summary's counts at send time: the causes SQL can see, fresh, plus the fit gate's causes as the
    last enqueue pass stored them (they need the draws and the current inputs, so only a pass computes
    them; it runs every minute)."""
    stored = await session.scalar(text("SELECT undecided FROM sender_state WHERE id = 1")) or {}
    fresh = await count_undecided(session, since=since, now=now)
    return {**fresh, **{k: stored.get(k, 0) for k in FIT_CAUSES}}


def _snapshot(result: dict[str, Any], run: Any) -> dict[str, Any]:
    llm = result.get("llm") or {}
    rules = result.get("rules") or {}
    return {
        "llm": {k: llm.get(k) for k in ("model", "label", "reason", "evidence")},
        "rules": {k: rules.get(k) for k in ("version", "label", "rule", "evidence")},
        "vetoed_by_rules": result.get("vetoed_by_rules"),
        "prompt_version": run.prompt_version,
        "input_hash": run.input_hash,
    }


def _fit_snapshot(run: StepRun) -> dict[str, Any]:
    result = run.result or {}
    return {
        "label": result.get("fit"),
        **{k: result.get(k) for k in ("role", "reason", "evidence", "profile_sha")},
        "prompt_version": run.prompt_version,
        "input_hash": run.input_hash,
    }


async def current_fit(
    session: AsyncSession, desired: dict[str, StepInput], vacancy_id: int
) -> StepRun | None:
    """The done `fit` run of the vacancy's current fit input, if any. A run of an older input (an edited
    profile, a re-extracted posting) does not count: it judged something else."""
    inp = desired.get(FIT_STEP)
    if inp is None:
        return None  # the chain has no fit step, or extract is not done for the current input
    run = (
        await session.execute(
            select(StepRun).where(
                StepRun.vacancy_id == vacancy_id,
                StepRun.step == FIT_STEP,
                StepRun.input_hash == inp.hash,
                StepRun.status == "done",
            )
        )
    ).scalar_one_or_none()
    # A done run always carries a validated label; a row without one would fail the whole pass on the
    # `fit_fields` constraint, so it counts as "no fit" instead.
    return run if run is not None and (run.result or {}).get("fit") in FIT_LABELS else None


async def _latest_fit_runs(
    session: AsyncSession, vacancy_ids: list[int], profile_sha: str | None
) -> dict[int, Any]:
    """The latest non-skipped fit run per vacancy (status, label), read as `_UNDECIDED_SQL` reads runs, but
    a done run judged against the current profile comes first. A reverted profile makes an older run current
    again without creating a new one (the input hash is unique); the run of the abandoned profile is newer,
    and by id alone it would settle the vacancy at a verdict that no longer holds."""
    rows = await session.execute(
        text(
            "SELECT DISTINCT ON (vacancy_id) vacancy_id, status, result->>'fit' AS label FROM step_runs"
            " WHERE step = :step AND status != 'skipped' AND vacancy_id = ANY(:ids)"
            " ORDER BY vacancy_id, (result->>'profile_sha' = :sha) IS TRUE DESC, id DESC"
        ),
        {"step": FIT_STEP, "ids": vacancy_ids, "sha": profile_sha},
    )
    return {r.vacancy_id: r for r in rows}


def _settled_low(latest_fit: Any, candidates: list[Any], vacancy_id: int) -> bool:
    """Never sent under the gate, known without computing the current inputs: the latest fit run is a done
    `low`, and the vacancy is a sampled `no` (fit-low `no` is never sent) or outside the fit sample. A stale
    `low` whose re-run is not created yet is skipped for one pass; the next pass sees the new run."""
    if latest_fit is None or latest_fit.status != "done" or latest_fit.label != "low":
        return False
    is_no = all(c.result["decision"] == "no" for c in candidates)
    return is_no or fit_sample_draw(vacancy_id) >= FIT_SAMPLE_P


async def _run_status(session: AsyncSession, vacancy_id: int, step: str, inp: StepInput) -> str | None:
    status: str | None = await session.scalar(
        text("SELECT status FROM step_runs WHERE vacancy_id = :v AND step = :s AND input_hash = :h"),
        {"v": vacancy_id, "s": step, "h": inp.hash},
    )
    return status


async def _fit_cause(
    session: AsyncSession, desired: dict[str, StepInput], vacancy_id: int, decided_at: datetime, now: datetime
) -> str | None:
    """Why a shown vacancy has no usable current fit: failed fit, failed extract (fit has no input), or held
    for over an hour since its eligibility decision. None while it is young: it just waits."""
    fit_inp = desired.get(FIT_STEP)
    if fit_inp is None:
        extract_inp = desired.get(EXTRACT_STEP)
        if extract_inp is not None:
            if await _run_status(session, vacancy_id, EXTRACT_STEP, extract_inp) == "failed":
                return "extract_failed"
    elif await _run_status(session, vacancy_id, FIT_STEP, fit_inp) in ("failed", "done"):
        return "fit_failed"  # `done` here: a run without a valid label, which `current_fit` refused
    return "fit_held" if decided_at < now - HELD_AFTER else None


async def enqueue_notifications(
    sessionmaker: async_sessionmaker[AsyncSession],
    engine: Engine,
    *,
    since: datetime,
    now: datetime,
    fit_gate: bool,
) -> EnqueueResult:
    """One pass. Idempotent: overlapping passes insert each row once (unique keys, ON CONFLICT DO NOTHING)."""
    if DECISION_STEP not in engine.by_name:
        raise ValueError(f"the chain has no {DECISION_STEP}: nothing to enqueue from")
    out = EnqueueResult()
    async with sessionmaker() as session, session.begin():
        live_since = await session.scalar(
            text(
                "UPDATE sender_state SET live_since = COALESCE(live_since, :since) WHERE id = 1"
                " RETURNING live_since"
            ),
            {"since": since},
        )

        # Boards flap: a row cancelled because its vacancy closed goes back to the queue when it reopens,
        # unless a message may already have reached the owner.
        out.requeued_reopened = _rowcount(
            await session.execute(
                text(
                    "UPDATE notifications n SET status = 'queued' FROM vacancies v"
                    " WHERE v.id = n.vacancy_id AND n.status = 'cancelled_closed' AND v.closed_at IS NULL"
                    " AND NOT EXISTS (SELECT 1 FROM notification_sends s WHERE s.notification_id = n.id"
                    " AND s.status IN ('delivered', 'unknown'))"
                )
            )
        )

        runs = (
            await session.execute(
                text(
                    "SELECT v.id AS vacancy_id, v.first_seen_at, sr.id, sr.input_hash, sr.result,"
                    " sr.prompt_version, COALESCE(sr.finished_at, sr.created_at) AS decided_at"
                    " FROM vacancies v JOIN step_runs sr ON sr.vacancy_id = v.id"
                    " WHERE v.closed_at IS NULL AND v.first_seen_at >= :since"
                    " AND sr.step = :step AND sr.status = 'done'"
                    " AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.vacancy_id = v.id)"
                    " ORDER BY v.id, sr.id"
                ),
                {"since": since, "step": DECISION_STEP},
            )
        ).all()
        # Only vacancies with a shown done run need their current input computed: an unsampled `no` is
        # settled by its row alone, and it stays a candidate (a later `yes` run enqueues it then).
        shown: dict[int, list[Any]] = {}
        latest_run: dict[int, Any] = {}
        for run in runs:
            latest_run[run.vacancy_id] = run  # ordered by run id
            if kind_for(run.result["decision"], sample_draw(run.vacancy_id)) is not None:
                shown.setdefault(run.vacancy_id, []).append(run)

        fit_causes = dict.fromkeys(FIT_CAUSES, 0)
        if fit_gate and FIT_STEP not in engine.by_name:
            # The profile is missing, unmounted or empty: send nothing new rather than unfiltered. Counted by
            # the latest decision, without computing current inputs: this state may last for days.
            fit_causes["no_fit_step"] = sum(
                kind_for(r.result["decision"], sample_draw(vid)) is not None for vid, r in latest_run.items()
            )
            shown = {}
        latest_fit = {}
        if fit_gate and shown:
            sha = getattr(engine.chain[engine.by_name[FIT_STEP]], "profile_sha", None)
            latest_fit = await _latest_fit_runs(session, list(shown), sha)

        for vacancy_id, candidates in shown.items():
            if fit_gate and _settled_low(latest_fit.get(vacancy_id), candidates, vacancy_id):
                continue
            vacancy = await session.get(Vacancy, vacancy_id)
            assert vacancy is not None
            desired = await engine.desired_inputs(session, vacancy)
            current = desired.get(DECISION_STEP)
            matching = [r for r in candidates if current is not None and r.input_hash == current.hash]
            if not matching:
                continue  # the shown decision is stale; the current one is not done or not shown
            run = matching[0]  # at most one: (vacancy, step, input_hash) is unique
            decision = run.result["decision"]
            draw = sample_draw(vacancy_id)
            fit = await current_fit(session, desired, vacancy_id)
            fit_label = fit.result["fit"] if fit is not None and fit.result else None
            fit_draw: float | None = None
            if not fit_gate:
                kind = kind_for(decision, draw)  # the fit is recorded, not used (spec PR 18a)
            elif fit is None or fit_label is None:
                cause = await _fit_cause(session, desired, vacancy_id, run.decided_at, now)
                if cause is not None:
                    fit_causes[cause] += 1
                continue  # it waits for its current fit
            else:
                fit_draw = fit_sample_draw(vacancy_id)
                kind = gated_kind(decision, draw, fit_label, fit_draw)
                if kind is None:
                    continue
            snapshot = _snapshot(run.result, run)
            if fit is not None:
                snapshot["fit"] = _fit_snapshot(fit)
            inserted = _rowcount(
                await session.execute(
                    text(
                        "INSERT INTO notifications (kind, vacancy_id, backlog, decision, decision_run_id,"
                        " snapshot, sample_p, sample_salt, sample_draw, fit_run_id, fit_label, gated,"
                        " fit_sample_p, fit_sample_salt, fit_sample_draw, enqueued_at, status)"
                        " VALUES (:kind, :vid, :backlog, :decision, :run, CAST(:snapshot AS jsonb),"
                        " :p, :salt, :draw, :fit_run, :fit_label, :gated, :fit_p, :fit_salt, :fit_draw,"
                        " :now, 'queued') ON CONFLICT (vacancy_id) DO NOTHING"
                    ),
                    {
                        "kind": kind,
                        "vid": vacancy_id,
                        "backlog": live_since is not None and run.first_seen_at < live_since,
                        "decision": decision,
                        "run": run.id,
                        "snapshot": json.dumps(snapshot, ensure_ascii=False),
                        "p": SAMPLE_P,
                        "salt": SAMPLE_SALT,
                        "draw": draw,
                        "fit_run": fit.id if fit is not None else None,
                        "fit_label": fit_label,
                        "gated": fit_gate,
                        "fit_p": FIT_SAMPLE_P if fit_gate else None,
                        "fit_salt": FIT_SAMPLE_SALT if fit_gate else None,
                        "fit_draw": fit_draw,
                        "now": now,
                    },
                )
            )
            if inserted and kind is not None:
                out.enqueued[kind] = out.enqueued.get(kind, 0) + 1

        out.undecided = {**await count_undecided(session, since=since, now=now), **fit_causes}
        await session.execute(
            text("UPDATE sender_state SET undecided = CAST(:u AS jsonb), undecided_at = :now WHERE id = 1"),
            {"u": json.dumps(out.undecided), "now": now},
        )
        if sum(out.undecided.values()):
            out.summary_enqueued = bool(
                _rowcount(
                    await session.execute(
                        text(
                            "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                            " VALUES ('summary', :d, :now, 'queued')"
                            " ON CONFLICT (summary_date) WHERE kind = 'summary' DO NOTHING"
                        ),
                        {"d": belgrade_date(now), "now": now},
                    )
                )
            )
    return out
