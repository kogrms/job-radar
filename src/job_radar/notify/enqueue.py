"""Enqueue: decisions become outbox rows (docs/specs/week-2.md, PR 9, "Enqueue").

A state-based cron, not a pipeline step: a step re-runs, is skipped, revived or reclaimed, and a side effect
there is a duplicate or a lost message. Each pass looks only at candidates — open vacancies first seen at or
after NOTIFY_SINCE with no notification yet — and inserts one row for a vacancy whose CURRENT
`eligibility_llm` input (computed with the worker's own chain) has a `done` run that is shown: `yes`,
`unclear`, or `no` in the unfiltered sample. One row per vacancy, ever (a unique key); the decision
snapshot in it never changes.

Vacancies without a decision are not messaged one by one (an LLM outage would make every new vacancy one);
they are counted by cause, stored for `/status`, and announced by one `summary` row per Belgrade date.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.models import Vacancy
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


def sample_draw(vacancy_id: int) -> float:
    digest = hashlib.sha256(f"{SAMPLE_SALT}:{vacancy_id}".encode()).digest()
    return int.from_bytes(digest[:8]) / 2**64


def kind_for(decision: str, draw: float) -> str | None:
    """`filtered` for what the policy shows, `sample` for a sampled `no`, None for the rest."""
    if decision in SHOWN:
        return "filtered"
    if decision == "no" and draw < SAMPLE_P:
        return "sample"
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


async def enqueue_notifications(
    sessionmaker: async_sessionmaker[AsyncSession], engine: Engine, *, since: datetime, now: datetime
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
                    " sr.prompt_version FROM vacancies v JOIN step_runs sr ON sr.vacancy_id = v.id"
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
        for run in runs:
            if kind_for(run.result["decision"], sample_draw(run.vacancy_id)) is not None:
                shown.setdefault(run.vacancy_id, []).append(run)

        for vacancy_id, candidates in shown.items():
            vacancy = await session.get(Vacancy, vacancy_id)
            assert vacancy is not None
            current = (await engine.desired_inputs(session, vacancy)).get(DECISION_STEP)
            matching = [r for r in candidates if current is not None and r.input_hash == current.hash]
            if not matching:
                continue  # the shown decision is stale; the current one is not done or not shown
            run = matching[0]  # at most one: (vacancy, step, input_hash) is unique
            draw = sample_draw(vacancy_id)
            kind = kind_for(run.result["decision"], draw)
            inserted = _rowcount(
                await session.execute(
                    text(
                        "INSERT INTO notifications (kind, vacancy_id, backlog, decision, decision_run_id,"
                        " snapshot, sample_p, sample_salt, sample_draw, enqueued_at, status)"
                        " VALUES (:kind, :vid, :backlog, :decision, :run, CAST(:snapshot AS jsonb),"
                        " :p, :salt, :draw, :now, 'queued') ON CONFLICT (vacancy_id) DO NOTHING"
                    ),
                    {
                        "kind": kind,
                        "vid": vacancy_id,
                        "backlog": live_since is not None and run.first_seen_at < live_since,
                        "decision": run.result["decision"],
                        "run": run.id,
                        "snapshot": json.dumps(_snapshot(run.result, run), ensure_ascii=False),
                        "p": SAMPLE_P,
                        "salt": SAMPLE_SALT,
                        "draw": draw,
                        "now": now,
                    },
                )
            )
            if inserted and kind is not None:
                out.enqueued[kind] = out.enqueued.get(kind, 0) + 1

        out.undecided = await count_undecided(session, since=since, now=now)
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
