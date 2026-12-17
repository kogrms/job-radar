"""The fit gate's migration (docs/specs/week-3.md, PR 18b) over rows PR 18a wrote: every kind and label
(a fit-low `filtered`, a fit-low `sample`, a row without a fit, a summary) passes the new constraints, and the
downgrade refuses while `fit_sample` rows exist. Runs on the test database and leaves it at head."""

import asyncio
import json
from collections.abc import Awaitable, Callable

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_notify_sender import reset_all
from tests.test_steps_engine import T0, engine_for, fetch, posting

BEFORE = "d381cf3814a9"  # PR 18a


def alembic_config(db_url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def on_db(db_url: str, work: Callable[[AsyncEngine], Awaitable[None]]) -> None:
    """Like `check`, without the reset: the rows must survive between migration steps."""

    async def run() -> None:
        db = engine_for(db_url)
        try:
            await work(db)
        finally:
            await db.dispose()

    asyncio.run(run())


async def seed_18a_rows(db: AsyncEngine) -> None:
    await reset_all(db)
    await fetch(db, T0, [posting(str(i), "Belgrade") for i in range(1, 4)])
    async with db.begin() as conn:
        for vid, kind, decision, label in (
            (1, "filtered", "yes", "low"),
            (2, "sample", "no", "low"),
            (3, "filtered", "yes", None),
        ):
            run = await conn.scalar(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'eligibility_llm', 'h', 'done', CAST(:r AS jsonb)) RETURNING id"
                ),
                {"v": vid, "r": json.dumps({"decision": decision})},
            )
            fit_run = None
            if label is not None:
                fit_run = await conn.scalar(
                    text(
                        "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                        " VALUES (:v, 'fit', 'f', 'done', CAST(:r AS jsonb)) RETURNING id"
                    ),
                    {"v": vid, "r": json.dumps({"fit": label})},
                )
            await conn.execute(
                text(
                    "INSERT INTO notifications (kind, vacancy_id, decision, decision_run_id, sample_p,"
                    " sample_draw, fit_run_id, fit_label, enqueued_at, status)"
                    " VALUES (:k, :v, :d, :r, 0.3, 0.1, :f, :l, :at, 'sent')"
                ),
                {"k": kind, "v": vid, "d": decision, "r": run, "f": fit_run, "l": label, "at": T0},
            )
        await conn.execute(
            text(
                "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                " VALUES ('summary', '2026-12-14', :at, 'sent')"
            ),
            {"at": T0},
        )


async def add_fit_sample(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE notifications SET kind = 'fit_sample', gated = true, fit_sample_p = 0.1,"
                " fit_sample_salt = 'fit-sample-v1', fit_sample_draw = 0.05 WHERE vacancy_id = 1"
            )
        )


def test_the_upgrade_runs_over_18a_rows_and_the_downgrade_refuses_fit_samples(db_url: str) -> None:
    cfg = alembic_config(db_url)
    on_db(db_url, reset_all)  # no fit_sample rows left by other tests: the downgrade below must pass
    command.downgrade(cfg, BEFORE)
    try:
        on_db(db_url, seed_18a_rows)
        command.upgrade(cfg, "head")

        async def upgraded(db: AsyncEngine) -> None:
            async with db.connect() as conn:
                got = (
                    await conn.execute(
                        text(
                            "SELECT kind, fit_label, gated, fit_sample_p, fit_sample_salt, fit_sample_draw"
                            " FROM notifications ORDER BY id"
                        )
                    )
                ).all()
            assert [tuple(r) for r in got] == [
                ("filtered", "low", False, None, None, None),
                ("sample", "low", False, None, None, None),
                ("filtered", None, False, None, None, None),
                ("summary", None, False, None, None, None),
            ]
            await add_fit_sample(db)

        on_db(db_url, upgraded)
        with pytest.raises(RuntimeError, match="fit_sample"):
            command.downgrade(cfg, BEFORE)
    finally:
        command.upgrade(cfg, "head")
        on_db(db_url, reset_all)
