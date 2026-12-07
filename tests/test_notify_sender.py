"""The sender against real Postgres with a fake Telegram and a fake clock (spec PR 9, "Verify: Sender").

What the owner would see is `FakeTelegram.arrived`: every message Telegram accepted, including ones it
accepted before failing the response. At-most-once: no notification arrives twice unless the owner
resends it.
"""

import asyncio
import itertools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.notify import ops
from job_radar.notify import sender as sender_module
from job_radar.notify.sender import Blocked, Claimed, Outcome, Sender, Wait
from job_radar.postings import Posting
from tests.notify_fakes import TOKEN, FakeClock, FakeTelegram
from tests.test_steps_engine import T0, engine_for, fetch, posting, reset

CHAT = 42
SINCE = T0 - timedelta(days=1)
DAY = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # 11:00 in Belgrade


class SimulatedCrash(BaseException):
    """The worker dying between the claim and the request (kill -9)."""


async def reset_all(db: AsyncEngine) -> None:
    await reset(db)
    async with db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE sender_state SET paused_until = NULL, pause_reason = NULL, pause_step = 0,"
                " live_since = NULL, undecided = NULL, undecided_at = NULL, last_edit_at = NULL"
            )
        )


def check(url: str, scenario: Callable[[AsyncEngine], Awaitable[None]]) -> None:
    async def run() -> None:
        db = engine_for(url)
        try:
            await reset_all(db)
            await scenario(db)
        finally:
            await db.dispose()

    asyncio.run(run())


async def seed(
    db: AsyncEngine,
    postings: list[Posting],
    *,
    at: datetime = T0,
    kind: str = "filtered",
    backlog: bool = False,
) -> list[int]:
    """Vacancies with a queued notification each (as the enqueue cron would leave them). Returns their ids."""
    await fetch(db, at, postings, complete=False)
    ids = []
    async with db.begin() as conn:
        for p in postings:
            vid = await conn.scalar(
                text("SELECT id FROM vacancies WHERE source_job_id = :j"), {"j": p.source_job_id}
            )
            decision = "no" if kind == "sample" else "yes"
            run = await conn.scalar(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'eligibility_llm', 'h', 'done', CAST(:r AS jsonb)) RETURNING id"
                ),
                {"v": vid, "r": f'{{"decision": "{decision}"}}'},
            )
            await conn.execute(
                text(
                    "INSERT INTO notifications (kind, vacancy_id, backlog, decision, decision_run_id,"
                    " sample_p, sample_draw, enqueued_at, status)"
                    " VALUES (:k, :v, :b, :d, :r, 0.3, 0.1, :at, 'queued')"
                ),
                {"k": kind, "v": vid, "b": backlog, "d": decision, "r": run, "at": at},
            )
            ids.append(vid)
    return ids


async def seed_n(db: AsyncEngine, n: int, **kwargs: Any) -> list[int]:
    return await seed(db, [posting(str(i), "Belgrade") for i in range(1, n + 1)], **kwargs)


def sender(db: AsyncEngine, tg: FakeTelegram, clock: FakeClock, **kwargs: Any) -> Sender:
    tg.clock = clock
    return Sender(
        make_sessionmaker(db),
        tg.client(),
        chat_id=CHAT,
        since=SINCE,
        clock=clock,
        sleep=clock.sleep,
        **kwargs,
    )


async def statuses(db: AsyncEngine) -> list[str]:
    async with db.connect() as conn:
        return list((await conn.execute(text("SELECT status FROM notifications ORDER BY id"))).scalars())


async def sends(db: AsyncEngine) -> list[Any]:
    async with db.connect() as conn:
        return list((await conn.execute(text("SELECT * FROM notification_sends ORDER BY id"))).all())


async def pause(db: AsyncEngine) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(text("SELECT paused_until, pause_reason, pause_step FROM sender_state"))
        ).one()


# -- the basic path ------------------------------------------------------------------------------------------


def test_one_message_per_notification(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 3)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        counts = await sender(db, tg, clock).run_pass()
        assert counts["delivered"] == 3
        assert len(tg.arrived) == 3
        assert await statuses(db) == ["sent"] * 3
        rows = await sends(db)
        assert [r.status for r in rows] == ["delivered"] * 3
        assert all(r.message_id and r.chat_id == CHAT and r.text for r in rows)
        clock.advance(60)
        assert (await sender(db, tg, clock).run_pass()).get("delivered") is None
        assert len(tg.arrived) == 3

    check(db_url, scenario)


def test_closed_vacancies_are_cancelled_without_a_send_row_and_do_not_touch_the_cap(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 101)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE vacancies SET closed_at = :t WHERE id <= 100"), {"t": T0})
        tg, clock = FakeTelegram(), FakeClock(DAY)
        counts = await sender(db, tg, clock).run_pass()
        assert counts["cancelled_closed"] == 100
        assert counts["delivered"] == 1
        assert len(await sends(db)) == 1
        assert (await statuses(db)).count("cancelled_closed") == 100

    check(db_url, scenario)


def test_two_racing_passes_send_one_message(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        other = engine_for(str(db.url.render_as_string(hide_password=False)))
        try:
            await asyncio.gather(sender(db, tg, clock).run_pass(), sender(other, tg, clock).run_pass())
        finally:
            await other.dispose()
        assert len(tg.arrived) == 1
        assert len(await sends(db)) == 1

    check(db_url, scenario)


# -- a pass dying after the claim ----------------------------------------------------------------------------


@pytest.mark.parametrize("sweep_when", ["day", "night", "paused"])
def test_crash_after_claim_is_swept_to_unknown_and_never_resent_by_the_sender(
    db_url: str, sweep_when: str
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)

        def crash(point: str) -> None:
            raise SimulatedCrash(point)

        with pytest.raises(SimulatedCrash):
            await sender(db, tg, clock, failpoint=crash).run_pass()
        assert await statuses(db) == ["sending"]

        clock.advance(30)  # a younger `sending` row is not swept
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["sending"]

        clock.advance(31)
        if sweep_when == "night":
            clock.now = datetime(2026, 12, 7, 22, 0, tzinfo=UTC)  # 23:00 in Belgrade
            async with db.begin() as conn:  # the crashed send is older than a minute at that time too
                await conn.execute(text("UPDATE notification_sends SET started_at = :t"), {"t": clock.now})
            clock.advance(61)
        if sweep_when == "paused":
            async with db.begin() as conn:
                await conn.execute(
                    text("UPDATE sender_state SET paused_until = :t"), {"t": clock.now + timedelta(hours=1)}
                )
        counts = await sender(db, tg, clock).run_pass()
        assert counts["swept"] == 1
        assert await statuses(db) == ["unknown"]
        assert [r.status for r in await sends(db)] == ["unknown"]
        assert tg.arrived == []  # the sender sent nothing

        clock.now = DAY + timedelta(days=1)  # the next morning, for every branch
        async with db.begin() as conn:
            await conn.execute(text("UPDATE sender_state SET paused_until = NULL"))
        await sender(db, tg, clock).run_pass()
        assert tg.arrived == [], "an unknown notification is never resent automatically"
        async with make_sessionmaker(db)() as session:
            assert (await ops.outbox_status(session)).counts["unknown"] == 1

        async with make_sessionmaker(db)() as session, session.begin():
            assert await ops.resend(session, status="unknown") == [1]
        clock.advance(60)
        await sender(db, tg, clock).run_pass()
        assert len(tg.arrived) == 1
        assert await statuses(db) == ["sent"]

    check(db_url, scenario)


def test_a_stale_pass_writing_after_the_sweep_and_a_resend_changes_nothing(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        stale = sender(db, tg, clock)
        a, _ = await stale.claim()
        assert isinstance(a, Claimed)

        clock.advance(61)
        assert await stale.sweep() == 1
        async with make_sessionmaker(db)() as session, session.begin():
            await ops.resend(session, ids=[a.notification_id])
        clock.advance(120)  # past the sweep's pause
        fresh = sender(db, tg, clock)
        b, _ = await fresh.claim()
        assert isinstance(b, Claimed) and b.send_id != a.send_id

        before = (await sends(db))[0], await pause(db)
        await stale.record(a, Outcome("requeue", "late 429", pause_s=5000))
        await stale.record(a, Outcome("unknown", "late timeout", doubling=True))
        assert await statuses(db) == ["sending"]
        assert ((await sends(db))[0], await pause(db)) == before, (
            "late failures change neither the send nor the pause"
        )
        await stale.record(a, Outcome("delivered", message_id=7))
        rows = await sends(db)
        assert [(r.id, r.status, r.message_id) for r in rows] == [
            (a.send_id, "delivered", 7),
            (b.send_id, "sending", None),
        ]
        assert await statuses(db) == ["sending"], "the late delivery does not touch the new claim"

        await fresh.record(b, await fresh.send(b))
        assert await statuses(db) == ["sent"]

    check(db_url, scenario)


def test_a_late_delivery_upgrades_an_unknown_notification_on_the_same_send(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        s = sender(db, tg, clock)
        a, _ = await s.claim()
        assert isinstance(a, Claimed)
        clock.advance(61)
        await s.sweep()
        await s.record(a, Outcome("delivered", message_id=9))
        assert await statuses(db) == ["sent"]

    check(db_url, scenario)


# -- outcomes ------------------------------------------------------------------------------------------------

UNKNOWN = ("unknown", "unknown")
REQUEUED = ("queued", "rejected")


@pytest.mark.parametrize(
    ("action", "expected", "pause_s"),
    [
        ("read_timeout_after_delivery", UNKNOWN, 60),
        (("deliver_then_status", 500), UNKNOWN, 60),
        (("deliver_then_status", 502), UNKNOWN, 60),
        ("broken_body", UNKNOWN, 60),
        ("raise", UNKNOWN, 60),
        (("hang", 5), UNKNOWN, 60),
        ("connect_error", REQUEUED, 60),
        ("pool_timeout", REQUEUED, 60),
        (("status", 429, "Too Many Requests: retry after 7", 7), REQUEUED, 7),
        (("status", 403, "Forbidden: bot was blocked by the user", None), REQUEUED, 3600),
        (("status", 401, "Unauthorized", None), REQUEUED, 3600),
        (("status", 400, "Bad Request: chat not found", None), REQUEUED, 3600),
        (("status", 400, "Bad Request: message is too long", None), ("failed", "rejected"), None),
    ],
)
def test_outcomes(db_url: str, action: Any, expected: tuple[str, str], pause_s: int | None) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(script=[action]), FakeClock(DAY)
        await sender(db, tg, clock, deadline_s=0.3).run_pass()
        assert (await statuses(db), [r.status for r in await sends(db)]) == ([expected[0]], [expected[1]])
        state = await pause(db)
        if pause_s is None:
            assert state.paused_until is None
        else:
            assert state.paused_until == DAY + timedelta(seconds=pause_s)
        assert (await sends(db))[0].error

    check(db_url, scenario)


def test_403_for_three_hours_fails_nothing(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 2)
        tg = FakeTelegram(default=("status", 403, "Forbidden: bot was blocked by the user", None))
        clock = FakeClock(DAY)
        for _ in range(4):
            await sender(db, tg, clock).run_pass()  # a new Sender each time: the pause lives in the DB
            clock.advance(30 * 60)
            assert (await sender(db, tg, clock).run_pass()).get("paused") == 1
            clock.advance(30 * 60)
        assert await statuses(db) == ["queued", "queued"]
        assert [r.status for r in await sends(db)] == ["rejected"] * 4
        tg.default = "ok"
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["sent", "sent"]

    check(db_url, scenario)


def test_an_outage_makes_at_most_one_unknown_per_pause_step(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 10)
        tg, clock = FakeTelegram(default=("deliver_then_status", 500)), FakeClock(DAY)
        pauses = []
        for _ in range(10):  # a 10-minute outage, one pass a minute
            await sender(db, tg, clock).run_pass()
            pauses.append((await pause(db)).paused_until)
            clock.advance(60)
        assert (await statuses(db)).count("unknown") == 4
        assert "failed" not in await statuses(db)
        steps = sorted({p - DAY for p in pauses})
        assert steps == [timedelta(seconds=s) for s in (60, 180, 420, 900)]  # 60, 120, 240, 480 s pauses

        tg.default = "ok"
        clock.now = DAY + timedelta(seconds=900)
        await sender(db, tg, clock).run_pass()
        assert (await statuses(db)).count("sent") == 6
        assert (await pause(db)).pause_step == 0

    check(db_url, scenario)


# -- the gate ------------------------------------------------------------------------------------------------


def test_the_hourly_cap(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ids = await seed_n(db, 22)
        async with db.begin() as conn:  # rejected attempts in the last hour sent nothing: not counted
            for _ in range(5):
                await conn.execute(
                    text(
                        "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
                        " VALUES (:n, 'rejected', :t, 1)"
                    ),
                    {"n": ids[-1], "t": DAY - timedelta(minutes=10)},
                )
        tg, clock = FakeTelegram(), FakeClock(DAY)
        counts = await sender(db, tg, clock).run_pass()
        assert counts["delivered"] == 15 and counts["hourly_cap"] == 1
        started = [r.started_at for r in await sends(db) if r.status == "delivered"]
        assert all(b - a >= timedelta(seconds=1.1) for a, b in itertools.pairwise(started))

        clock.advance(30 * 60)
        assert (await sender(db, tg, clock).run_pass()).get("hourly_cap") == 1
        clock.now = DAY + timedelta(hours=1, seconds=20)  # the rolling hour has passed for the first ones
        await sender(db, tg, clock).run_pass()
        assert len(tg.arrived) == 22

    check(db_url, scenario)


@pytest.mark.parametrize("fifteenth", ["sending", "unknown", "delivered"])
def test_a_send_in_flight_or_unknown_counts_against_the_cap(db_url: str, fifteenth: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ids = await seed_n(db, 2)
        async with db.begin() as conn:
            for i, status in enumerate(
                ["delivered"] * 14 + [fifteenth]
            ):  # "sending": another pass, right now
                await conn.execute(
                    text(
                        "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
                        " VALUES (:n, :s, :t, 1)"
                    ),
                    {"n": ids[i % 2], "s": status, "t": DAY - timedelta(seconds=30)},
                )
        got, _ = await sender(db, FakeTelegram(), FakeClock(DAY)).claim()
        assert got == Blocked("hourly_cap")

    check(db_url, scenario)


def test_the_hourly_cap_holds_with_two_racing_passes(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 20)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        other = engine_for(str(db.url.render_as_string(hide_password=False)))
        try:
            await asyncio.gather(sender(db, tg, clock).run_pass(), sender(other, tg, clock).run_pass())
        finally:
            await other.dispose()
        assert len(tg.arrived) == 15

    check(db_url, scenario)


@pytest.mark.parametrize(
    ("now", "sends_now"),
    [
        (datetime(2026, 12, 7, 7, 0, tzinfo=UTC), False),  # 08:00 Belgrade (CET) whatever the real time
        (datetime(2026, 12, 7, 7, 59, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 7, 8, 0, 0, tzinfo=UTC), True),
        (datetime(2026, 12, 7, 19, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 7, 20, 0, 0, tzinfo=UTC), False),  # 21:00
        (datetime(2026, 3, 28, 7, 59, 59, tzinfo=UTC), False),  # the day before DST: still CET
        (datetime(2026, 3, 28, 8, 0, tzinfo=UTC), True),
        (datetime(2026, 3, 29, 6, 59, 59, tzinfo=UTC), False),  # DST day: CEST, 09:00 is 07:00 UTC
        (datetime(2026, 3, 29, 7, 0, tzinfo=UTC), True),
    ],
)
def test_the_daytime_gate_uses_the_injected_clock(db_url: str, now: datetime, sends_now: bool) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1, at=now - timedelta(days=1))
        tg = FakeTelegram()
        counts = await sender(db, tg, FakeClock(now)).run_pass()
        assert (len(tg.arrived) == 1) is sends_now
        if not sends_now:
            assert counts == {"night": 1}

    check(db_url, scenario)


def test_order_summary_then_fresh_by_first_seen_then_backlog(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed(db, [posting("old-backlog", "x")], at=T0, backlog=True)
        await seed(db, [posting("newer", "x")], at=T0 + timedelta(hours=1))
        await seed(db, [posting("older", "x")], at=T0 + timedelta(hours=2))
        async with db.begin() as conn:  # first seen earlier than "newer", but inserted after it
            await conn.execute(
                text("UPDATE vacancies SET first_seen_at = :t WHERE source_job_id = 'older'"),
                {"t": T0 + timedelta(minutes=30)},
            )
            await conn.execute(
                text(
                    "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                    " VALUES ('summary', '2026-12-07', :t, 'queued')"
                ),
                {"t": DAY},
            )
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()
        firsts = [m.splitlines()[0] for m in tg.arrived]
        assert firsts[0].startswith("Daily summary")
        assert firsts[1:] == ["Engineer older", "Engineer newer", "Engineer old-backlog"]

    check(db_url, scenario)


def test_no_claim_after_30_seconds_into_a_pass(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 10)
        tg, clock = FakeTelegram(default=("slow", 10)), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()
        assert len(tg.arrived) == 3  # claims at 0, 10 and 20 s

    check(db_url, scenario)


def test_resend_moves_only_unknown_and_failed_unless_forced(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 5)
        async with db.begin() as conn:
            for vid, status in [(1, "unknown"), (2, "failed"), (3, "sent"), (4, "sending")]:
                await conn.execute(
                    text("UPDATE notifications SET status = :s WHERE id = :i"), {"s": status, "i": vid}
                )
            await conn.execute(text("UPDATE notifications SET status = 'cancelled_closed' WHERE id = 5"))
        async with make_sessionmaker(db)() as session, session.begin():
            assert await ops.resend(session, ids=[1, 2, 3, 4, 5]) == [1, 2]
            assert await ops.resend(session, ids=[3, 4, 5], force=True) == [3]
        assert await statuses(db) == ["queued", "queued", "queued", "sending", "cancelled_closed"]
        async with make_sessionmaker(db)() as session:
            with pytest.raises(ValueError):
                await ops.resend(session, status="sent")

    check(db_url, scenario)


# -- what is stored and logged -------------------------------------------------------------------------------


def test_sample_and_filtered_messages_are_shaped_the_same(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        same = {"url": "https://jobs.example/1", "title": "Engineer", "company": "Acme", "raw_payload": {}}
        await seed(db, [Posting(source_job_id="a", location_raw="Belgrade", raw_text="x", **same)])
        await seed(
            db,
            [Posting(source_job_id="b", location_raw="Belgrade", raw_text="y", **same)],
            kind="sample",
            at=T0 + timedelta(minutes=1),
        )
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()
        a, b = (m.rsplit("\nref ", 1)[0] for m in tg.arrived)
        assert a == b

    check(db_url, scenario)


def test_no_token_in_any_stored_string_or_log_line(
    db_url: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Alembic's fileConfig (the db_url fixture) disables loggers that existed before it, httpx's among them;
    # without this the test could not see the request lines it guards against (review, 2026-12-07).
    for name in ("httpx", "httpcore"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)

    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 6)
        tg = FakeTelegram(
            script=[
                "raise",
                "connect_error",
                "broken_body",
                ("deliver_then_status", 500),
                "read_timeout_after_delivery",
            ]
        )
        clock = FakeClock(DAY)
        with caplog.at_level(logging.DEBUG):
            for _ in range(8):
                async with db.begin() as conn:
                    await conn.execute(text("UPDATE sender_state SET paused_until = NULL"))
                await sender(db, tg, clock).run_pass()
                clock.advance(2)
        assert TOKEN in tg.urls[0]  # the token does travel in the URL...
        assert TOKEN not in caplog.text  # ...and nowhere else
        async with db.connect() as conn:
            dump = await conn.scalar(
                text("SELECT string_agg(row_to_json(s)::text, ' ') FROM notification_sends s")
            ) + await conn.scalar(text("SELECT row_to_json(st)::text FROM sender_state st"))
        assert "Error" in dump and TOKEN not in dump and "telegram.test" not in dump

    check(db_url, scenario)


# -- review fixes (2026-12-07) -------------------------------------------------------------------------------


def test_a_late_delivery_after_the_owners_resend_is_not_sent_again(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        s = sender(db, tg, clock)
        a, _ = await s.claim()
        assert isinstance(a, Claimed)
        clock.advance(61)
        await s.sweep()
        async with make_sessionmaker(db)() as session, session.begin():
            await ops.resend(session, ids=[a.notification_id])
        await s.record(a, Outcome("delivered", message_id=5))  # the slow request did get through
        assert await statuses(db) == ["sent"]
        clock.advance(600)
        await sender(db, tg, clock).run_pass()
        assert tg.arrived == []

    check(db_url, scenario)


def test_thousands_of_closed_notifications_are_cancelled_in_one_claim(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ids = await seed_n(db, 2001)
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE vacancies SET closed_at = :t WHERE id < :last"), {"t": T0, "last": ids[-1]}
            )
        night = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)
        got, cancelled = await sender(db, FakeTelegram(), FakeClock(night)).claim()
        assert (got, cancelled) == (Blocked("night"), 2000)  # cancelled even before the gate
        got, cancelled = await sender(db, FakeTelegram(), FakeClock(DAY)).claim()
        assert isinstance(got, Claimed) and cancelled == 0

    check(db_url, scenario)


def test_a_pass_cancelled_while_recording_still_records(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(), FakeClock(DAY)
        s = sender(db, tg, clock)
        real_record, gate = s.record, asyncio.Event()

        async def slow_record(claimed: Claimed, outcome: Outcome) -> None:
            await gate.wait()
            await real_record(claimed, outcome)

        s.record = slow_record  # type: ignore[method-assign]
        task = asyncio.create_task(s.run_pass())
        for _ in range(500):  # bounded wait for the request to reach the fake
            if tg.arrived:
                break
            await asyncio.sleep(0.01)
        task.cancel()  # arq's timeout, after Telegram answered
        with pytest.raises(asyncio.CancelledError):
            await task
        gate.set()
        for _ in range(200):
            if await statuses(db) == ["sent"]:
                break
            await asyncio.sleep(0.01)
        assert await statuses(db) == ["sent"]

    check(db_url, scenario)


def test_cancellation_during_the_request_is_not_swallowed(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        tg, clock = FakeTelegram(script=[("hang", 5)]), FakeClock(DAY)
        task = asyncio.create_task(sender(db, tg, clock).run_pass())
        for _ in range(500):  # bounded wait for the request to reach the fake
            if tg.calls:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await statuses(db) == ["sending"]  # left for the sweep: unknown, never resent

    check(db_url, scenario)


def test_a_shorter_pause_never_cuts_a_longer_one(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        long_pause = DAY + timedelta(hours=2)
        clock = FakeClock(DAY)
        s = sender(db, FakeTelegram(), clock)
        a, _ = await s.claim()
        assert isinstance(a, Claimed)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE sender_state SET paused_until = :t"), {"t": long_pause})
        await s.record(a, Outcome("requeue", "429", pause_s=7))
        assert (await pause(db)).paused_until == long_pause

    check(db_url, scenario)


def test_the_doubling_pause_stops_at_30_minutes(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE sender_state SET pause_step = 40"))
        tg, clock = FakeTelegram(script=[("deliver_then_status", 500)]), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()
        assert (await pause(db)).paused_until == DAY + timedelta(minutes=30)

    check(db_url, scenario)


def test_a_send_younger_than_a_minute_is_not_swept(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        clock = FakeClock(DAY)
        s = sender(db, FakeTelegram(), clock)
        await s.claim()
        clock.advance(59)  # a live pass may hold a send this long (30 s + 20 s deadline + record)
        assert await s.sweep() == 0
        clock.advance(2)
        assert await s.sweep() == 1
        assert (await pause(db)).paused_until == clock.now + timedelta(seconds=60)  # a swept send pauses too

    check(db_url, scenario)


def test_spacing_counts_rejected_attempts_too(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ids = await seed_n(db, 1)
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
                    " VALUES (:n, 'rejected', :t, 1)"
                ),
                {"n": ids[0], "t": DAY - timedelta(seconds=0.5)},
            )
        got, _ = await sender(db, FakeTelegram(), FakeClock(DAY)).claim()
        assert isinstance(got, Wait) and abs(got.seconds - 0.6) < 1e-6

    check(db_url, scenario)


def test_the_schema_allows_one_send_in_flight_per_notification(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ids = await seed_n(db, 1)
        insert = text(
            "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
            " VALUES (:n, 'sending', :t, 1)"
        )
        async with db.begin() as conn:
            await conn.execute(insert, {"n": ids[0], "t": DAY})
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await conn.execute(insert, {"n": ids[0], "t": DAY})

    check(db_url, scenario)


def test_claims_are_serialized_by_the_advisory_lock(db_url: str) -> None:
    """The gate (cap, spacing) is read and acted on under one lock; a second claimer must wait for it."""

    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 2)
        async with db.connect() as holder:
            await holder.begin()
            await holder.execute(
                text("SELECT pg_advisory_xact_lock(:k)"), {"k": sender_module._SENDER_LOCK_KEY}
            )
            task = asyncio.create_task(sender(db, FakeTelegram(), FakeClock(DAY)).claim())
            await asyncio.sleep(0.5)
            assert not task.done(), "claim ran without the lock"
            await holder.rollback()
        got, _ = await task
        assert isinstance(got, Claimed)

    check(db_url, scenario)


def test_a_claim_gives_up_instead_of_outliving_the_pass(db_url: str) -> None:
    """Every sender transaction runs under transaction_timeout, lock waits included: a claim stuck behind a
    held lock fails within seconds rather than past arq's 60 s timeout."""

    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 1)
        async with db.connect() as holder:
            await holder.begin()
            await holder.execute(
                text("SELECT pg_advisory_xact_lock(:k)"), {"k": sender_module._SENDER_LOCK_KEY}
            )
            started = asyncio.get_running_loop().time()
            # The outer bound turns a missing server timeout into a failure instead of a hung CI job.
            with pytest.raises(DBAPIError, match="transaction timeout"):
                async with asyncio.timeout(sender_module.TXN_TIMEOUT_S + 3):
                    await sender(db, FakeTelegram(), FakeClock(DAY)).claim()
            assert asyncio.get_running_loop().time() - started < sender_module.TXN_TIMEOUT_S + 2
            await holder.rollback()

    check(db_url, scenario)


def test_a_clock_that_went_back_does_not_stall_sending(db_url: str) -> None:
    """Spacing applies only to a last claim or edit up to 1.1 s in the past; one in the future (the clock went
    back) would otherwise make every claim wait until real time caught up, and nothing would be sent."""

    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 3)
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE sender_state SET last_edit_at = :future"), {"future": DAY + timedelta(hours=2)}
            )
        tg, clock = FakeTelegram(), FakeClock(DAY)
        counts = await sender(db, tg, clock).run_pass()
        assert counts["delivered"] == 3
        assert clock.now - DAY < timedelta(seconds=5)  # spaced among themselves, not stalled

    check(db_url, scenario)
