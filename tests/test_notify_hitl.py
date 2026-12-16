"""Buttons, taps, labels and edits (spec PR 10, "Verify", all but the recall report).

Real Postgres; a fake Telegram that keeps what the chat shows and answers edits as Telegram does ("message is
not modified" for an identical edit, "message to edit not found" for a missing one); the real sender and bot.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.notify import hitl
from job_radar.notify.bot import Bot
from job_radar.notify.hitl import (
    CALLBACK_BYTES,
    CHOSEN,
    MESSAGE_CHARS,
    Label,
    Tap,
    callback_data,
    edit_text,
    keyboard,
    parse_callback,
    why_text,
)
from job_radar.notify.render import COMPANY_CHARS, LOCATION_CHARS, TEXT_CHARS, TITLE_CHARS
from job_radar.notify.sender import HOURLY_CAP, ClaimedEdit
from job_radar.notify.telegram import TelegramAPIError, TelegramNotSent
from tests.notify_fakes import FakeClock, FakeTelegram
from tests.test_notify_sender import CHAT, DAY, check, seed, seed_n, sender, sends, statuses
from tests.test_steps_engine import T0, posting

NIGHT = DAY.replace(hour=21)  # 22:00 in Belgrade


def press(update_id: int, data: str, message_id: int) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"q{update_id}",
            "from": {"id": CHAT, "is_bot": False, "first_name": "Owner"},
            "message": {"message_id": message_id, "chat": {"id": CHAT, "type": "private"}, "date": 0},
            "data": data,
        },
    }


def make_bot(tg: FakeTelegram, db: AsyncEngine, clock: FakeClock) -> Bot:
    return Bot(
        tg.client(), make_sessionmaker(db), owner_id=CHAT, daily_cap_usd=2.0, clock=clock, sleep=clock.sleep
    )


async def deliver(
    db: AsyncEngine, tg: FakeTelegram, clock: FakeClock, n: int = 1, **kwargs: Any
) -> list[Any]:
    """Queue n notifications and let the sender deliver them; returns the send rows."""
    await seed_n(db, n, **kwargs)
    await sender(db, tg, clock).run_pass()
    return await sends(db)


async def tap(bot: Bot, tg: FakeTelegram, *updates: dict[str, Any]) -> None:
    tg.updates.extend(updates)
    await bot.poll_once()


async def events(db: AsyncEngine) -> list[Any]:
    async with db.connect() as conn:
        return list((await conn.execute(text("SELECT * FROM decision_events ORDER BY id"))).all())


async def label_row(db: AsyncEngine, notification_id: int = 1) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(
                text("SELECT * FROM human_decisions WHERE notification_id = :n"), {"n": notification_id}
            )
        ).first()


async def send_row(db: AsyncEngine, send_id: int) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(text("SELECT * FROM notification_sends WHERE id = :s"), {"s": send_id})
        ).one()


def shown(tg: FakeTelegram, message_id: int) -> tuple[list[str], list[list[str]]]:
    """The message's text lines and its button labels, as the owner sees them."""
    message = tg.messages[message_id]
    rows = (message["reply_markup"] or {}).get("inline_keyboard", [])
    return message["text"].split("\n"), [[b["text"] for b in row] for row in rows]


def decision_lines(tg: FakeTelegram, message_id: int) -> list[str]:
    return [line for line in shown(tg, message_id)[0] if line.startswith("Decision:")]


# -- callback data and keyboard ------------------------------------------------------------------------------


def test_callback_data_round_trips_and_fits_telegrams_limit() -> None:
    biggest = 2**63 - 1
    for action in ("apply", "skip", "why"):
        data = callback_data(action, biggest)
        assert parse_callback(data) == Tap(action, biggest)
        assert len(data.encode()) <= CALLBACK_BYTES
    for reason in hitl.REASONS:
        data = callback_data("reason", biggest, reason)
        assert parse_callback(data) == Tap("reason", biggest, reason)
        assert len(data.encode()) <= CALLBACK_BYTES


@pytest.mark.parametrize(
    "data",
    [
        None,
        5,
        "",
        "apply",
        "apply:",
        "apply:Z1",
        "apply:1:2",
        "delete:1",
        "reason:salary:1",
        "reason:stack",
        "apply:-1",
        "apply:" + "1" * 14,
        "apply:1y2p0ij32e8e8",  # 2**63: beyond bigint
        "x" * 65,
    ],
)
def test_foreign_callback_data_is_refused(data: object) -> None:
    assert parse_callback(data) is None


def test_keyboard_marks_the_choice_and_shows_reasons_only_after_a_skip() -> None:
    def labels(markup: dict[str, Any]) -> list[list[str]]:
        return [[b["text"] for b in row] for row in markup["inline_keyboard"]]

    assert labels(keyboard(7, None)) == [["Apply", "Skip", "Why"]]
    assert labels(keyboard(7, Label("apply", None, "apply"))) == [[CHOSEN + "Apply", "Skip", "Why"]]
    skip = labels(keyboard(7, Label("skip", "stack", "apply")))
    assert skip[0] == ["Apply", CHOSEN + "Skip", "Why"]
    assert skip[1] == ["Location", CHOSEN + "Stack", "Seniority", "Company", "Other"]


def test_delivered_messages_carry_buttons_the_same_for_sample_and_filtered(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await seed(db, [posting("1", "Belgrade")], kind="filtered")
        await seed(db, [posting("2", "Belgrade")], kind="sample", at=T0 + timedelta(seconds=1))
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                    " VALUES ('summary', '2026-12-07', :at, 'queued')"
                ),
                {"at": DAY},
            )
            await conn.execute(text("UPDATE sender_state SET undecided = '{\"llm_failed\": 1}'"))
        await sender(db, tg, clock).run_pass()
        markups = {p["text"].split("\n")[0]: p.get("reply_markup") for p in tg.calls}
        summary = [m for t, m in markups.items() if t.startswith("Daily summary")]
        assert summary == [None]
        vacancy = [m for t, m in markups.items() if not t.startswith("Daily summary")]
        assert len(vacancy) == 2
        assert [[b["text"] for b in r] for r in vacancy[0]["inline_keyboard"]] == [["Apply", "Skip", "Why"]]
        # Identical but for the send id inside callback_data.
        refs = [m["inline_keyboard"][0][0]["callback_data"].split(":")[1] for m in vacancy]
        assert json.dumps(vacancy[0]).replace(refs[0], "ID") == json.dumps(vacancy[1]).replace(refs[1], "ID")

    check(db_url, scenario)


# -- taps and labels -----------------------------------------------------------------------------------------


def test_apply_records_an_event_edits_the_message_and_answers_saved(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("apply", s.id), s.message_id))
        [e] = await events(db)
        assert (e.action, e.send_id, e.update_id, e.ignored) == ("apply", s.id, 1, False)
        lines, buttons = shown(tg, s.message_id)
        assert lines[-1] == "Decision: apply" and lines[-2].startswith("ref ")
        assert buttons == [[CHOSEN + "Apply", "Skip", "Why"]]
        assert tg.answers == [{"callback_query_id": "q1", "text": "Saved"}]
        row = await send_row(db, s.id)
        assert row.edit_version == row.edited_version == 1

    check(db_url, scenario)


def test_skip_at_night_shows_the_reason_row_at_once_then_a_reason(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram()
        [s] = await deliver(db, tg, FakeClock(DAY))
        clock = FakeClock(NIGHT)  # the sender sends nothing now; the bot edits at any hour
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("skip", s.id), s.message_id))
        assert decision_lines(tg, s.message_id) == ["Decision: skip (pick a reason)"]
        assert shown(tg, s.message_id)[1][1] == ["Location", "Stack", "Seniority", "Company", "Other"]
        restarted = make_bot(tg, db, clock)  # a reason after a restart
        await tap(restarted, tg, press(2, callback_data("reason", s.id, "stack"), s.message_id))
        assert decision_lines(tg, s.message_id) == ["Decision: skip (stack)"]
        label = await label_row(db)
        assert (label.decision, label.reason, label.first_decision) == ("skip", "stack", "skip")

    check(db_url, scenario)


def test_a_reason_after_an_apply_or_without_a_skip_is_kept_but_ignored(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("reason", s.id, "company"), s.message_id))  # no skip yet
        await tap(bot, tg, press(2, callback_data("apply", s.id), s.message_id))
        await tap(bot, tg, press(3, callback_data("reason", s.id, "stack"), s.message_id))  # after apply
        assert [(e.action, e.ignored) for e in await events(db)] == [
            ("reason", True),
            ("apply", False),
            ("reason", True),
        ]
        label = await label_row(db)
        assert (label.decision, label.reason) == ("apply", None)
        assert decision_lines(tg, s.message_id) == ["Decision: apply"]

    check(db_url, scenario)


def test_double_taps_on_every_button_store_every_tap_and_change_nothing_else(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        datas = [
            callback_data("apply", s.id),
            callback_data("skip", s.id),
            callback_data("reason", s.id, "stack"),
        ]
        datas.append(callback_data("why", s.id))
        update_id = 0
        for data in datas:
            for _ in range(2):
                update_id += 1
                await tap(bot, tg, press(update_id, data, s.message_id))
        assert len(await events(db)) == 8
        label = await label_row(db)
        assert (label.decision, label.reason, label.first_decision) == ("skip", "stack", "apply")
        assert decision_lines(tg, s.message_id) == ["Decision: skip (stack)"]
        assert len(tg.answers) == 8

    check(db_url, scenario)


def test_a_redelivered_update_records_one_event_and_still_answers(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        update = press(7, callback_data("apply", s.id), s.message_id)
        await tap(make_bot(tg, db, clock), tg, update)  # handled; the process dies before confirming it
        await make_bot(tg, db, clock).poll_once()  # Telegram re-delivers it
        assert len(await events(db)) == 1
        assert [a["text"] for a in tg.answers] == ["Saved", "Saved"]
        row = await send_row(db, s.id)
        # The repeat's edit met "not modified": that counts as done, not as a refusal.
        assert (row.edit_version, row.edited_version, row.edit_errors) == (1, 1, 0)

    check(db_url, scenario)


def test_a_correction_keeps_both_events_replaces_the_line_and_keeps_the_first_decision(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("apply", s.id), s.message_id))
        await tap(bot, tg, press(2, callback_data("skip", s.id), s.message_id))
        await tap(bot, tg, press(3, callback_data("reason", s.id, "seniority"), s.message_id))
        assert [e.action for e in await events(db)] == ["apply", "skip", "reason"]
        assert decision_lines(tg, s.message_id) == ["Decision: skip (seniority)"]
        label = await label_row(db)
        assert (label.first_decision, label.decision, label.reason, label.decisions) == (
            "apply",
            "skip",
            "seniority",
            2,
        )
        # Back to apply: the reason no longer belongs to the current decision.
        await tap(bot, tg, press(4, callback_data("apply", s.id), s.message_id))
        label = await label_row(db)
        assert (label.decision, label.reason) == ("apply", None)
        assert decision_lines(tg, s.message_id) == ["Decision: apply"]

    check(db_url, scenario)


def test_a_reason_after_a_later_skip_only_counts_after_that_skip(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        for i, data in enumerate(
            [
                callback_data("skip", s.id),
                callback_data("reason", s.id, "stack"),
                callback_data("apply", s.id),
                callback_data("skip", s.id),
            ],
            1,
        ):
            await tap(bot, tg, press(i, data, s.message_id))
        label = await label_row(db)
        assert (label.decision, label.reason) == ("skip", None)  # the old reason was for the old skip
        assert decision_lines(tg, s.message_id) == ["Decision: skip (pick a reason)"]

    check(db_url, scenario)


def test_the_label_follows_event_order_not_update_ids(db_url: str) -> None:
    """Telegram restarts update ids at random after a quiet week: a later tap can carry a lower one."""

    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(900, callback_data("apply", s.id), s.message_id))
        bot.offset = None  # ids restarted lower
        await tap(bot, tg, press(5, callback_data("skip", s.id), s.message_id))
        label = await label_row(db)
        assert (label.first_decision, label.decision) == ("apply", "skip")

    check(db_url, scenario)


def test_the_latest_reason_counts_and_every_decision_is_counted(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        bot = make_bot(tg, db, clock)
        taps = [
            callback_data("apply", s.id),
            callback_data("skip", s.id),
            callback_data("reason", s.id, "stack"),
            callback_data("reason", s.id, "company"),
            callback_data("apply", s.id),
            callback_data("skip", s.id),
            callback_data("reason", s.id, "location"),
            callback_data("reason", s.id, "seniority"),
            callback_data("why", s.id),
        ]
        for i, data in enumerate(taps, 1):
            await tap(bot, tg, press(i, data, s.message_id))
        label = await label_row(db)
        assert (label.decision, label.reason, label.first_decision, label.decisions) == (
            "skip",
            "seniority",
            "apply",
            4,
        )
        assert decision_lines(tg, s.message_id) == ["Decision: skip (seniority)"]

    check(db_url, scenario)


# -- unknown sends, resends, closed vacancies ----------------------------------------------------------------


def test_a_tap_on_an_unknown_message_records_its_id_and_marks_it_sent(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(script=["read_timeout_after_delivery"]), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        assert (s.status, s.message_id) == ("unknown", None) and await statuses(db) == ["unknown"]
        [message_id] = tg.messages
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), message_id))
        row = await send_row(db, s.id)
        assert (row.status, row.message_id) == ("delivered", message_id)
        assert await statuses(db) == ["sent"]
        assert decision_lines(tg, message_id) == ["Decision: apply"]

    check(db_url, scenario)


def test_a_tap_never_overrides_a_resend_in_progress(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(script=["read_timeout_after_delivery"]), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        [message_id] = tg.messages
        async with db.begin() as conn:  # the owner resent it: queued again, nobody claimed it yet
            await conn.execute(text("UPDATE notifications SET status = 'queued'"))
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), message_id))
        assert (await send_row(db, s.id)).message_id == message_id
        assert await statuses(db) == ["queued"]

    check(db_url, scenario)


def test_a_tap_while_the_send_is_still_in_flight_waits_for_its_outcome(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        start = clock.now
        async with db.begin() as conn:  # as if the sender had not recorded the outcome yet
            await conn.execute(text("UPDATE notification_sends SET status = 'sending'"))

        async def record_meanwhile(seconds: float) -> None:
            clock.advance(seconds)
            async with db.begin() as conn:
                await conn.execute(text("UPDATE notification_sends SET status = 'delivered'"))

        bot = Bot(
            tg.client(),
            make_sessionmaker(db),
            owner_id=CHAT,
            daily_cap_usd=2,
            clock=clock,
            sleep=record_meanwhile,
        )
        await tap(bot, tg, press(1, callback_data("apply", s.id), s.message_id))
        assert [e.action for e in await events(db)] == ["apply"]
        assert clock.now - start == timedelta(seconds=1)  # one transient retry

    check(db_url, scenario)


def test_taps_on_a_closed_vacancy_are_recorded_and_say_closed(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE vacancies SET closed_at = :at"), {"at": DAY})
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("skip", s.id), s.message_id))
        assert len(await events(db)) == 1
        assert tg.answers[0]["text"] == "Saved; the vacancy is closed"
        assert decision_lines(tg, s.message_id) == ["Decision: skip (pick a reason); the vacancy is closed"]

    check(db_url, scenario)


def test_a_summary_has_no_buttons_and_a_forged_tap_on_it_stores_nothing(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                    " VALUES ('summary', '2026-12-07', :at, 'queued')"
                ),
                {"at": DAY},
            )
        await sender(db, tg, clock).run_pass()
        [s] = await sends(db)
        assert tg.messages[s.message_id]["reply_markup"] is None
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), s.message_id))
        assert await events(db) == []
        # Answered without text (the spinner stops), once per try, and nothing else was done.
        assert tg.answers and all("text" not in a for a in tg.answers)

    check(db_url, scenario)


def test_a_tap_with_foreign_data_is_answered_and_stores_nothing(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        await tap(make_bot(tg, db, clock), tg, press(1, "vote:yes", s.message_id))
        assert await events(db) == []
        assert tg.answers and all(a["callback_query_id"] == "q1" and "text" not in a for a in tg.answers)

    check(db_url, scenario)


def test_a_tap_naming_another_message_stores_nothing(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        a, b = await deliver(db, tg, clock, 2)
        # Send a's button data on message b, and a send id that does not exist.
        await tap(
            make_bot(tg, db, clock),
            tg,
            press(1, callback_data("apply", a.id), b.message_id),
            press(2, callback_data("apply", 999), b.message_id),
        )
        assert await events(db) == []

    check(db_url, scenario)


def test_a_resend_after_a_decision_shows_the_decision(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [first] = await deliver(db, tg, clock)
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", first.id), first.message_id))
        async with db.begin() as conn:
            await conn.execute(text("UPDATE notifications SET status = 'queued'"))  # resend --force
        clock.advance(2)
        await sender(db, tg, clock).run_pass()
        _, second = await sends(db)
        lines, buttons = shown(tg, second.message_id)
        assert lines[-1] == "Decision: apply" and buttons == [[CHOSEN + "Apply", "Skip", "Why"]]
        assert "Decision:" not in (await send_row(db, second.id)).text  # stored bare: edits rebuild from it

    check(db_url, scenario)


def test_a_decision_made_while_another_copy_is_in_flight_reaches_it(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [first] = await deliver(db, tg, clock)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE notifications SET status = 'queued'"))
        clock.advance(2)
        snd = sender(db, tg, clock)
        claimed, _ = await snd.claim()  # copy 2 rendered without a decision, not sent yet
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("skip", first.id), first.message_id))
        await snd.record(claimed, await snd.send(claimed))
        _, second = await sends(db)
        assert decision_lines(tg, second.message_id) == []
        assert (second.edit_version, second.edited_version) == (1, 0)
        clock.advance(2)
        await sender(db, tg, clock).run_pass()
        assert decision_lines(tg, second.message_id) == ["Decision: skip (pick a reason)"]

    check(db_url, scenario)


def test_a_tap_on_an_old_copy_never_marks_sent_while_the_resend_is_unknown(db_url: str) -> None:
    """Send 1 unknown, the owner resends, send 2 unknown too: a tap on message 1 proves send 1 arrived, not
    send 2, so the notification stays `unknown` (its current send is send 2)."""

    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(script=["read_timeout_after_delivery", "read_timeout_after_delivery"])
        clock = FakeClock(DAY)
        [first] = await deliver(db, tg, clock)
        [message_1] = tg.messages
        async with db.begin() as conn:
            await conn.execute(text("UPDATE notifications SET status = 'queued'"))
            await conn.execute(text("UPDATE sender_state SET paused_until = NULL"))
        clock.advance(2)
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["unknown"]
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", first.id), message_1))
        assert (await send_row(db, first.id)).status == "delivered"
        assert await statuses(db) == ["unknown"]

    check(db_url, scenario)


# -- edits: the bot, the sender's repair ---------------------------------------------------------------------


def test_an_edit_that_hits_429_is_redone_by_the_sender(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        tg.edit_script = [("status", 429, "Too Many Requests", 5)]
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), s.message_id))
        assert decision_lines(tg, s.message_id) == []  # the bot's edit failed; the tap is saved
        row = await send_row(db, s.id)
        assert (row.edit_version, row.edited_version, row.edit_errors) == (1, 0, 0)
        clock.advance(2)
        counts = await sender(db, tg, clock).run_pass()
        assert counts.get("edit_done") == 1
        assert decision_lines(tg, s.message_id) == ["Decision: apply"]
        assert (await send_row(db, s.id)).edited_version == 1

    check(db_url, scenario)


def test_a_stale_sender_edit_landing_after_a_newer_bot_edit_is_repaired(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        tg.edit_script = [("status", 502, "Bad Gateway", None)]
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("apply", s.id), s.message_id))  # v1, edit failed
        clock.advance(2)
        snd = sender(db, tg, clock)
        stale, _ = await snd.claim()  # the sender renders v1 ...
        assert isinstance(stale, ClaimedEdit) and stale.version == 1
        await tap(bot, tg, press(2, callback_data("skip", s.id), s.message_id))  # ... the owner corrects: v2
        assert decision_lines(tg, s.message_id) == ["Decision: skip (pick a reason)"]
        await snd.edit(stale)  # ... and the stale v1 lands last
        await snd.record_edit(stale, None)
        assert decision_lines(tg, s.message_id) == ["Decision: apply"]
        row = await send_row(db, s.id)
        assert (row.edit_version, row.edited_version) == (2, 1)
        clock.advance(2)
        await sender(db, tg, clock).run_pass()  # repaired
        assert decision_lines(tg, s.message_id) == ["Decision: skip (pick a reason)"]
        assert (await send_row(db, s.id)).edited_version == 2

    check(db_url, scenario)


REFUSED = ("status", 400, "Bad Request: MESSAGE_ID_INVALID", None)


@pytest.mark.parametrize(
    ("answers", "dead", "edits"),
    [
        # Gone: dead at the bot's first try, never edited again.
        ([("status", 400, "Bad Request: message to edit not found", None)], True, 1),
        # Three refusals (the bot's, then the sender's repairs): dead, never edited again.
        ([REFUSED] * 3, True, 3),
        # Two refusals, then the sender's third try lands.
        ([REFUSED] * 2, False, 3),
    ],
)
def test_a_missing_message_is_dead_at_once_other_refusals_after_three(
    db_url: str, answers: list[Any], dead: bool, edits: int
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        tg.edit_script = list(answers)
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), s.message_id))
        for _ in range(2):
            clock.advance(2)
            await sender(db, tg, clock).run_pass()
        row = await send_row(db, s.id)
        assert row.edit_dead is dead
        assert len([m for m, _, _ in tg.requests if m == "editMessageText"]) == edits
        assert decision_lines(tg, s.message_id) == ([] if dead else ["Decision: apply"])
        if not dead:
            assert (row.edit_errors, row.edited_version) == (0, 1)

    check(db_url, scenario)


def test_repairs_wait_for_the_window_share_the_spacing_and_skip_the_cap(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        delivered = await deliver(db, tg, clock, 3)
        tg.edit_script = [("status", 502, "Bad Gateway", None)] * 3
        bot = make_bot(tg, db, FakeClock(NIGHT))
        for i, s in enumerate(delivered, 1):
            await tap(bot, tg, press(i, callback_data("apply", s.id), s.message_id))
        assert await sender(db, tg, FakeClock(NIGHT + timedelta(minutes=1))).run_pass() == {"night": 1}
        # Next morning the hourly message cap is full: the repairs still go out, 1.1 s apart; a new message
        # waits.
        morning = DAY + timedelta(days=1)
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
                    " SELECT 1, 'delivered', :at, :chat FROM generate_series(1, :n)"
                ),
                {"at": morning - timedelta(minutes=10), "chat": CHAT, "n": HOURLY_CAP},
            )
        await seed(db, [posting("99", "Belgrade")], at=DAY)
        clock = FakeClock(morning)
        counts = await sender(db, tg, clock).run_pass()
        assert counts.get("edit_done") == 3 and counts.get("hourly_cap") == 1
        assert clock.now - morning >= timedelta(seconds=2.2)
        assert (await statuses(db))[-1] == "queued"
        for s in delivered:
            assert decision_lines(tg, s.message_id) == ["Decision: apply"]

    check(db_url, scenario)


def test_a_decision_on_one_copy_is_repaired_onto_the_other(db_url: str) -> None:
    """After a forced resend the owner has two messages for one notification: a tap on one bumps both, the bot
    edits the tapped one, the sender repairs the other."""

    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [first] = await deliver(db, tg, clock)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE notifications SET status = 'queued'"))  # resend --force
        clock.advance(2)
        await sender(db, tg, clock).run_pass()
        first, second = await sends(db)
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("skip", second.id), second.message_id))
        assert decision_lines(tg, second.message_id) == ["Decision: skip (pick a reason)"]
        assert decision_lines(tg, first.message_id) == []
        assert (await send_row(db, first.id)).edit_version == 1
        clock.advance(2)
        assert (await sender(db, tg, clock).run_pass()).get("edit_done") == 1
        assert decision_lines(tg, first.message_id) == ["Decision: skip (pick a reason)"]
        # Each copy keeps its own buttons (its own send id in the callback data).
        first_buttons = tg.messages[first.message_id]["reply_markup"]["inline_keyboard"][0]
        assert parse_callback(first_buttons[0]["callback_data"]) == Tap("apply", first.id)

    check(db_url, scenario)


@pytest.mark.parametrize(
    ("status", "description", "expected"),
    [
        (400, "Bad Request: message is not modified: specified new message content", "not_modified"),
        (400, "Bad Request: message to edit not found", "gone"),
        (400, "Bad Request: MESSAGE_ID_INVALID", "refused"),
        (400, "Bad Request: chat not found", "transient"),
        (403, "Forbidden: bot was blocked by the user", "transient"),
        (429, "Too Many Requests", "transient"),
        (502, "Bad Gateway", "transient"),
    ],
)
def test_edit_failure_classes(status: int, description: str, expected: str) -> None:
    assert hitl.edit_failure(TelegramAPIError("editMessageText", status, description)) == expected


def test_edit_failure_of_the_transport_is_transient() -> None:
    assert hitl.edit_failure(TelegramNotSent("editMessageText", "ConnectError")) == "transient"


@pytest.mark.parametrize(
    ("answer", "paused_s"),
    [(("status", 429, "Too Many Requests", 30), 30), (("status", 502, "Bad Gateway", None), 60)],
)
def test_a_repair_that_fails_transiently_pauses_the_sender(db_url: str, answer: Any, paused_s: int) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        tg.edit_script = [("status", 502, "Bad Gateway", None), answer]
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("apply", s.id), s.message_id))
        clock.advance(2)
        start = clock.now
        counts = await sender(db, tg, clock).run_pass()
        assert counts.get("edit_transient") == 1 and counts.get("paused") == 1
        async with db.connect() as conn:
            paused_until = await conn.scalar(text("SELECT paused_until FROM sender_state"))
        assert paused_until == start + timedelta(seconds=paused_s)
        assert (await send_row(db, s.id)).edit_errors == 0

    check(db_url, scenario)


def test_the_sender_repairs_oldest_first_and_says_closed(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        a, b = await deliver(db, tg, clock, 2)
        tg.edit_script = [("status", 502, "Bad Gateway", None)] * 2
        bot = make_bot(tg, db, clock)
        await tap(bot, tg, press(1, callback_data("apply", b.id), b.message_id))  # the newer one first
        await tap(bot, tg, press(2, callback_data("apply", a.id), a.message_id))
        async with db.begin() as conn:
            await conn.execute(text("UPDATE vacancies SET closed_at = :at"), {"at": DAY})
        clock.advance(2)
        await sender(db, tg, clock).run_pass()
        edited = [p["message_id"] for m, p, _ in tg.requests if m == "editMessageText"][2:]
        assert edited == [a.message_id, b.message_id]
        for s in (a, b):
            assert decision_lines(tg, s.message_id) == ["Decision: apply; the vacancy is closed"]

    check(db_url, scenario)


def test_every_edited_text_fits_telegrams_limit() -> None:
    longest_ref = "\nref " + "z" * 13
    stored = "x" * TEXT_CHARS + longest_ref
    assert TITLE_CHARS + COMPANY_CHARS + LOCATION_CHARS < TEXT_CHARS
    for decision in ("apply", "skip"):
        for reason in (None, *hitl.REASONS):
            label = Label(decision, reason if decision == "skip" else None, "apply")
            assert len(edit_text(stored, label, closed=True)) <= MESSAGE_CHARS


def test_why_is_answered_first_and_a_failed_reply_is_sent_on_the_retry(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [s] = await deliver(db, tg, clock)
        tg.script = [("status", 502, "Bad Gateway", None)]  # the why reply fails once
        await tap(make_bot(tg, db, clock), tg, press(1, callback_data("why", s.id), s.message_id))
        after = [m for m, _, _ in tg.requests if m in ("answerCallbackQuery", "sendMessage")][-4:]
        assert after == ["answerCallbackQuery", "sendMessage", "answerCallbackQuery", "sendMessage"]
        assert len(tg.arrived) == 2  # the vacancy and one why reply
        assert [e.action for e in await events(db)] == ["why"]

    check(db_url, scenario)


# -- why -----------------------------------------------------------------------------------------------------


SNAPSHOT = {
    "llm": {
        "model": "gpt-6-luna",
        "label": "no",
        "reason": "Office in Berlin only",
        "evidence": "Berlin office",
    },
    "rules": {"version": "rules-v2", "label": "unclear", "rule": "no-country", "evidence": None},
    "vetoed_by_rules": False,
}


async def why_answer(db: AsyncEngine, tg: FakeTelegram, bot: Bot, s: Any, update_id: int) -> str:
    await tap(bot, tg, press(update_id, callback_data("why", s.id), s.message_id))
    reply = [p for m, p, _ in tg.requests if m == "sendMessage"][-1]
    assert reply["reply_parameters"]["message_id"] == s.message_id and "reply_markup" not in reply
    return str(reply["text"])


def test_why_before_a_decision_is_identical_for_a_sampled_no_and_a_yes(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await seed(db, [posting("1", "Belgrade")], kind="filtered")
        await seed(db, [posting("2", "Belgrade")], kind="sample", at=T0 + timedelta(seconds=1))
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE notifications SET snapshot = CAST(:s AS jsonb)"), {"s": json.dumps(SNAPSHOT)}
            )
        await sender(db, tg, clock).run_pass()
        a, b = await sends(db)
        bot = make_bot(tg, db, clock)
        assert await why_answer(db, tg, bot, a, 1) == await why_answer(db, tg, bot, b, 2)
        text_ = await why_answer(db, tg, bot, a, 3)
        assert "Decide first" in text_ and "Berlin" not in text_ and "sample" not in text_
        row = await send_row(db, a.id)
        assert row.edit_version == 0  # why is an event, not a decision
        assert [e.action for e in await events(db)] == ["why"] * 3

    check(db_url, scenario)


HOSTILE = "see https://evil.example/x @admin /start" + chr(0x202E)


def test_why_after_a_decision_shows_verdicts_quotes_and_the_sample_mark_defanged(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await seed(db, [posting("1", "Belgrade")], kind="sample")
        hostile = {
            "llm": {
                "model": HOSTILE,
                "label": "no",
                "reason": HOSTILE,
                "evidence": "Berlin office " + HOSTILE,
            },
            "rules": {"version": HOSTILE, "label": "unclear", "rule": HOSTILE, "evidence": HOSTILE},
            "vetoed_by_rules": False,
        }
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE notifications SET snapshot = CAST(:s AS jsonb)"), {"s": json.dumps(hostile)}
            )
            await conn.execute(text("UPDATE vacancies SET location_raw = :h"), {"h": "Belgrade " + HOSTILE})
        await sender(db, tg, clock).run_pass()
        [s] = await sends(db)
        bot = make_bot(tg, db, clock)
        before = await why_answer(db, tg, bot, s, 1)  # the location field is shown before a decision too
        await tap(bot, tg, press(2, callback_data("skip", s.id), s.message_id))
        answer = await why_answer(db, tg, bot, s, 3)
        assert "Your decision: skip" in answer
        assert (
            "Policy decision when sent: no; shown by: unfiltered sample of rejected vacancies (p = 0.30)"
            in answer
        )
        assert "Berlin office" in answer and "Rules veto: no" in answer
        for shown_text in (before, answer):
            for raw in ("https://evil", "@admin", "/start", "evil.example", chr(0x202E)):
                assert raw not in shown_text

    check(db_url, scenario)


def test_why_shows_the_shadow_fit_only_after_a_decision(db_url: str) -> None:
    """The fit verdict is measured against the owner's taps: shown before them it would steer them."""

    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [vid] = await seed(db, [posting("1", "Belgrade")])
        fit = {
            "fit": "low",
            "role": "other",
            "reason": "data engineering at evil.com",
            "evidence": "ETL " + HOSTILE,
        }
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'fit', 'h', 'done', CAST(:r AS jsonb))"
                ),
                {"v": vid, "r": json.dumps(fit)},
            )
        await sender(db, tg, clock).run_pass()
        [s] = await sends(db)
        bot = make_bot(tg, db, clock)
        before = await why_answer(db, tg, bot, s, 1)
        assert "Fit" not in before and "data engineering" not in before
        await tap(bot, tg, press(2, callback_data("skip", s.id), s.message_id))
        after = await why_answer(db, tg, bot, s, 3)
        assert "Fit (shadow, does not filter): low as other: data engineering at evil" in after
        assert "evil.com" not in after and chr(0x202E) not in after  # defanged like every shown field

    check(db_url, scenario)


def test_why_shows_the_fit_recorded_at_enqueue_not_a_later_one(db_url: str) -> None:
    """A row that recorded its fit (spec PR 18a) shows that verdict after a decision, even when a newer fit
    run (an edited profile) says otherwise; before a decision it shows no fit at all."""

    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(), FakeClock(DAY)
        [vid] = await seed(db, [posting("1", "Belgrade")])
        recorded = {"label": "high", "role": "frontend", "reason": "react role"}
        recorded["evidence"] = "React " + HOSTILE
        async with db.begin() as conn:
            run = await conn.scalar(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'fit', 'h1', 'done', CAST(:r AS jsonb)) RETURNING id"
                ),
                {"v": vid, "r": json.dumps({"fit": "high", "role": "frontend"})},
            )
            await conn.execute(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'fit', 'h2', 'done', CAST(:r AS jsonb))"
                ),
                {"v": vid, "r": json.dumps({"fit": "low", "role": "other", "reason": "later verdict"})},
            )
            await conn.execute(
                text(
                    "UPDATE notifications SET fit_run_id = :r, fit_label = 'high',"
                    " snapshot = CAST(:s AS jsonb)"
                ),
                {"r": run, "s": json.dumps({"fit": recorded})},
            )
        await sender(db, tg, clock).run_pass()
        [s] = await sends(db)
        bot = make_bot(tg, db, clock)
        before = await why_answer(db, tg, bot, s, 1)
        assert "Fit" not in before and "react role" not in before
        await tap(bot, tg, press(2, callback_data("apply", s.id), s.message_id))
        after = await why_answer(db, tg, bot, s, 3)
        assert "Fit at enqueue: high as frontend: react role" in after
        assert "later verdict" not in after and "shadow" not in after
        assert chr(0x202E) not in after  # defanged like every shown field

    check(db_url, scenario)


def gated_row(kind: str, decision: str, fit: str, **extra: Any) -> SimpleNamespace:
    """A notification as the Why query returns it, written by the fit gate (spec PR 18b)."""
    fields: dict[str, Any] = {
        "kind": kind,
        "decision": decision,
        "snapshot": {"llm": {"label": decision}, "rules": {}, "fit": {"label": fit, "role": "frontend"}},
        "sample_p": 0.3,
        "fit_run_id": 7,
        "gated": True,
        "fit_sample_p": 0.1,
        "fit": None,
        "source": "greenhouse",
        "first_seen_at": DAY,
        "location_raw": "Remote",
    }
    return SimpleNamespace(**{**fields, **extra})


def test_why_is_byte_identical_before_a_decision_and_names_each_kind_after() -> None:
    """The fit sample is blind: before the owner's first decision nothing tells it from a filtered row."""
    rows = {
        "filtered": gated_row("filtered", "yes", "high"),
        "sample": gated_row("sample", "no", "high"),
        "fit_sample": gated_row("fit_sample", "yes", "low"),
    }
    before = {kind: why_text(row, None) for kind, row in rows.items()}
    assert len(set(before.values())) == 1
    after = {kind: why_text(row, Label("skip", None, "skip")) for kind, row in rows.items()}
    assert "shown by: filter\n" in after["filtered"]
    assert "shown by: sample of location-rejected vacancies that fit (p = 0.30)" in after["sample"]
    assert "shown by: sample of fit-low vacancies (p = 0.10)" in after["fit_sample"]
    assert "Fit at enqueue: low as frontend" in after["fit_sample"]
    not_gated = gated_row("sample", "no", "low", gated=False, fit_sample_p=None)
    assert "shown by: unfiltered sample of rejected vacancies (p = 0.30)" in why_text(
        not_gated, Label("skip", None, "skip")
    )
