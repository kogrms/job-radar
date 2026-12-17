"""The bot process against a fake Telegram (spec PR 9, "Verify: Bot") and, for `/status`, real Postgres.

The fake keeps Telegram's offset rule, so what a test sees as "handled again" or "never seen" is what a real
restart or a lost offset would do.
"""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from job_radar.config import Settings
from job_radar.db import make_sessionmaker
from job_radar.notify import bot as bot_module
from job_radar.notify.bot import Bot, BotStopped, classify, escape
from job_radar.notify.ops import OutboxStatus, status_lines
from job_radar.notify.telegram import (
    TelegramAPIError,
    TelegramBadResponse,
    TelegramNotSent,
    TelegramTransportError,
)
from tests.notify_fakes import TOKEN, FakeClock, FakeTelegram
from tests.test_notify_sender import check, seed_n

OWNER = 4242
STRANGER = 777
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
# A name built to forge a log line and reverse the rest of it; built with chr() so the source stays plain.
EVIL = "Eve" + chr(10) + "INFO forged" + chr(0x202E)
EVIL_LOGGED = "Eve\\u000aINFO forged\\u202e"


def message(
    update_id: int,
    text: str = "/status",
    *,
    user: int = OWNER,
    chat_id: int | None = None,
    chat_type: str = "private",
    first_name: str = "Owner",
    username: str = "someone",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user, "is_bot": False, "first_name": first_name, "username": username},
            "chat": {"id": user if chat_id is None else chat_id, "type": chat_type},
            "date": 0,
            "text": text,
            **extra,
        },
    }


def tap(
    update_id: int, *, user: int = OWNER, chat_type: str = "private", data: str = "x", username: str = "u"
) -> dict[str, Any]:
    chat_id = user if chat_type == "private" else -100
    return {
        "update_id": update_id,
        "callback_query": {
            "id": str(update_id),
            "from": {"id": user, "is_bot": False, "first_name": "U", "username": username},
            "message": {"message_id": 1, "chat": {"id": chat_id, "type": chat_type}, "date": 0},
            "data": data,
        },
    }


MAX_HANDLE_CALLS = 50


class RunawayRetries(BaseException):
    """Not an Exception, so the bot's handlers cannot swallow it."""


def make_bot(
    tg: FakeTelegram,
    sessionmaker: Any,
    clock: FakeClock,
    *,
    owner_id: int | None = OWNER,
) -> Bot:
    bot = Bot(
        tg.client(),
        sessionmaker,
        owner_id=owner_id,
        daily_cap_usd=2.0,
        clock=clock,
        sleep=clock.sleep,
    )
    handle, calls = bot.handle, [0]

    async def bounded(update: dict[str, Any]) -> None:
        # Retries without a pause never yield to the event loop, so no timeout could end them: a regression to
        # endless retries must fail the test, not hang CI.
        calls[0] += 1
        if calls[0] > MAX_HANDLE_CALLS:
            raise RunawayRetries(f"handle called {calls[0]} times")
        await handle(update)

    bot.handle = bounded  # type: ignore[method-assign]
    return bot


def run_bot(db_url: str, scenario: Callable[[AsyncEngine], Awaitable[None]]) -> None:
    check(db_url, scenario)


def replies(tg: FakeTelegram) -> list[str]:
    return [p["text"] for m, p, _ in tg.requests if m == "sendMessage"]


def offsets(tg: FakeTelegram) -> list[int | None]:
    return [p.get("offset") for m, p, _ in tg.requests if m == "getUpdates"]


# -- commands ------------------------------------------------------------------------------------------------


def test_status_answers_the_owner_with_the_outbox(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await seed_n(db, 5)
        async with db.begin() as conn:
            ids = list((await conn.execute(text("SELECT id FROM notifications ORDER BY id"))).scalars())
            await conn.execute(
                text("UPDATE notifications SET status = 'unknown' WHERE id IN (:a, :b)"),
                {"a": ids[0], "b": ids[1]},
            )
            await conn.execute(
                text("UPDATE notifications SET status = 'failed' WHERE id = :c"), {"c": ids[-1]}
            )
            await conn.execute(
                text("UPDATE sender_state SET paused_until = :u, pause_reason = 'HTTP 403: bot was blocked'"),
                {"u": NOW + timedelta(minutes=30)},
            )
        tg, clock = FakeTelegram(updates=[message(1, "/status")]), FakeClock(NOW)
        await make_bot(tg, make_sessionmaker(db), clock).poll_once()
        [reply] = replies(tg)
        assert "queued 2" in reply and "unknown 2" in reply and "failed 1" in reply
        assert f"Unknown: {ids[1]} {ids[0]}\n" in reply and f"Failed: {ids[-1]}\n" in reply  # newest first
        assert "Paused for 0.5 h" in reply and "bot was blocked" in reply
        assert "Resend: job-radar notifications resend" in reply
        assert "LLM spend today (UTC): $0.0000 of $2.00" in reply
        assert tg.calls[0]["chat_id"] == OWNER

    run_bot(db_url, scenario)


def test_start_and_other_text_get_short_answers(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        updates = [
            message(1, "/start"),
            message(2, "/start@job_radar_bot payload"),
            message(3, "hello"),
            message(4, "/START"),
        ]
        tg = FakeTelegram(updates=updates)
        await make_bot(tg, make_sessionmaker(db), FakeClock(NOW)).poll_once()
        start, help_ = bot_module.START_TEXT, bot_module.HELP_TEXT
        assert replies(tg) == [start, start, help_, start]

    run_bot(db_url, scenario)


# -- who may talk to it --------------------------------------------------------------------------------------


def test_strangers_groups_forwards_and_the_owner_in_a_group_change_nothing(
    db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        updates = [
            message(1, "/status", user=STRANGER, first_name=EVIL),
            message(2, "/status", chat_id=-100, chat_type="group"),
            message(3, "/status", chat_id=-200, chat_type="supergroup"),
            message(4, "/status", forward_origin={"type": "user", "date": 0}),
            message(5, "/status", forward_date=0),
            tap(6, chat_type="group"),
            tap(7, user=STRANGER, username=EVIL),
            {"update_id": 8, "channel_post": {"chat": {"id": -300, "type": "channel"}, "text": "/status"}},
            # Each part of the owner check on its own (impossible combinations on real Telegram, kept as a
            # second line of defence): another private chat, the owner's id as a non-private chat, a stranger
            # in the owner's chat.
            message(9, "/status", chat_id=STRANGER),
            message(10, "/status", chat_id=OWNER, chat_type="group"),
            message(11, "/status", user=STRANGER, chat_id=OWNER),
            message(12, "/status", forward_from={"id": STRANGER}),
        ]
        tg = FakeTelegram(updates=updates)
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        with caplog.at_level(logging.INFO, logger=bot_module.__name__):
            assert await bot.poll_once() == 12
        assert replies(tg) == []
        assert tg.methods() == ["getUpdates"]
        assert bot.offset == 13
        lines = [r.getMessage() for r in caplog.records]
        assert sum("ignored" in line for line in lines) == 12
        assert str(STRANGER) in caplog.text
        assert sum(EVIL_LOGGED in line for line in lines) == 2  # the message and the callback line
        assert not any(chr(10) in line or chr(0x202E) in line for line in lines)

    run_bot(db_url, scenario)


def test_setup_mode_answers_nobody_and_logs_who_sent_start(
    db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        updates = [message(1, "/start", user=STRANGER, first_name=EVIL), message(2, "/status", user=STRANGER)]
        tg = FakeTelegram(updates=updates)
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW), owner_id=None)
        with caplog.at_level(logging.INFO, logger=bot_module.__name__):
            await bot.start()
            await bot.poll_once()
        assert replies(tg) == []
        [line] = [r.getMessage() for r in caplog.records if "/start from" in r.getMessage()]
        assert f"user id {STRANGER}" in line and "username someone" in line
        assert EVIL_LOGGED in line
        assert chr(10) not in line and chr(0x202E) not in line
        assert any("setup mode: TELEGRAM_OWNER_ID is unset" in r.getMessage() for r in caplog.records)
        assert not any("ignored" in r.getMessage() for r in caplog.records)  # quiet but for /start
        assert bot.offset == 3

    run_bot(db_url, scenario)


def test_names_in_log_lines_are_escaped_and_cut() -> None:
    assert escape("a\u200bb\u2028c\x1b[31m") == "a\\u200bb\\u2028c\\u001b[31m"
    assert escape(None) == "-"
    assert escape("x" * 500) == "x" * bot_module.NAME_CHARS


# -- failures while handling an update ----------------------------------------------------------------------


class FlakySessions:
    """A sessionmaker whose first `fail` sessions die as an unreachable database would."""

    def __init__(self, real: async_sessionmaker[AsyncSession], fail: int) -> None:
        self.real, self.fail, self.opened = real, fail, 0

    def __call__(self) -> AsyncSession:
        self.opened += 1
        if self.opened <= self.fail:
            raise OperationalError("SELECT ...", {}, ConnectionRefusedError("database down"))
        return self.real()


def test_a_database_error_is_retried_with_backoff_and_the_offset_kept(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(updates=[message(1, "/status"), message(2, "/start")]), FakeClock(NOW)
        sessions = FlakySessions(make_sessionmaker(db), fail=3)
        bot = make_bot(tg, sessions, clock)
        await bot.poll_once()
        # Retried in place: no other getUpdates call (which would confirm it) before it was answered.
        assert tg.methods() == ["getUpdates", "sendMessage", "sendMessage"]
        assert clock.now - NOW == timedelta(seconds=1 + 2 + 4)
        assert replies(tg)[0].startswith("Notifications:")
        await bot.poll_once()
        assert offsets(tg) == [None, 3]

    run_bot(db_url, scenario)


def test_a_real_unreachable_database_counts_as_transient() -> None:
    async def run() -> BaseException:
        engine = create_async_engine("postgresql+asyncpg://x:y@127.0.0.1:1/none")
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:
            return exc
        finally:
            await engine.dispose()
        raise AssertionError("connected to port 1")

    assert classify(asyncio.run(run()))[0] == "transient"


def test_telegram_failures_on_a_reply_are_retried_and_429_waits_at_most_a_minute(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        script = [
            ("status", 502, "Bad Gateway", None),
            "connect_error",
            ("status", 429, "Too Many", 500),
            "ok",
        ]
        tg, clock = FakeTelegram(updates=[message(1, "/start")], script=script), FakeClock(NOW)
        await make_bot(tg, make_sessionmaker(db), clock).poll_once()
        assert tg.arrived == [bot_module.START_TEXT]
        assert clock.now - NOW == timedelta(seconds=1 + 2 + 60)

    run_bot(db_url, scenario)


def test_the_bot_never_touches_the_senders_pause(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(updates=[message(1, "/start")], script=[("status", 429, "Too Many", 30), "ok"])
        await make_bot(tg, make_sessionmaker(db), FakeClock(NOW)).poll_once()
        async with db.connect() as conn:
            state = (await conn.execute(text("SELECT paused_until, pause_step FROM sender_state"))).one()
        assert state.paused_until is None and state.pause_step == 0

    run_bot(db_url, scenario)


def test_a_malformed_update_is_skipped_after_three_tries(
    db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        updates = [
            {"update_id": 1, "message": {"message_id": 1, "text": "/status"}},  # no chat
            {"update_id": 2, "message": "not an object"},
            {"update_id": 3, "callback_query": {"id": "q", "data": "x"}},  # no sender
            tap(4, data="vote:yes" + EVIL),  # the owner's tap: no buttons exist before PR 10
            message(5, "/start"),
        ]
        tg = FakeTelegram(updates=updates)
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        with caplog.at_level(logging.WARNING, logger=bot_module.__name__):
            await bot.poll_once()
        skipped = [r.getMessage() for r in caplog.records if "skipped after 3 failures" in r.getMessage()]
        assert [s.split()[1] for s in skipped] == ["1", "2", "3", "4"]
        assert "UnknownCallback" in skipped[3] and "vote:yes" + EVIL_LOGGED in skipped[3]
        assert not any(chr(10) in line or chr(0x202E) in line for line in skipped)
        assert replies(tg) == [bot_module.START_TEXT]
        assert bot.offset == 6

    run_bot(db_url, scenario)


def test_an_update_without_an_id_is_passed_over(db_url: str, caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram()
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        with caplog.at_level(logging.ERROR, logger=bot_module.__name__):
            await bot._process({"message": {"text": "/start"}})
            await bot._process("garbage")
        assert caplog.text.count("without an update_id") == 2
        assert bot.offset is None and tg.requests == []

    run_bot(db_url, scenario)


@pytest.mark.parametrize(
    ("answer", "calls"),
    [
        (("status", 400, "Bad Request: message is not modified", None), 1),
        (("status", 400, "Bad Request: query is too old and response timeout expired", None), 1),
        (("status", 400, "Bad Request: chat not found", None), 3),
        (("status", 403, "Forbidden: bot was blocked by the user", None), 3),
    ],
)
def test_harmless_400s_count_as_handled_other_refusals_as_deterministic(
    db_url: str, answer: Any, calls: int
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(updates=[message(1, "/start")], default=answer)
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        await bot.poll_once()
        assert len(replies(tg)) == calls
        assert bot.offset == 2

    run_bot(db_url, scenario)


# -- the offset ----------------------------------------------------------------------------------------------


def test_an_unconfirmed_update_comes_back_after_a_restart_and_a_confirmed_one_does_not(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        sm = make_sessionmaker(db)
        tg = FakeTelegram(updates=[message(10, "/start")])
        await make_bot(tg, sm, FakeClock(NOW)).poll_once()  # answered; the process dies before the next poll
        restarted = make_bot(tg, sm, FakeClock(NOW))
        assert restarted.offset is None
        await restarted.poll_once()
        assert len(replies(tg)) == 2  # commands are read-only, so the repeat is harmless (taps: PR 10)
        await restarted.poll_once()  # offset 11 confirms it
        await make_bot(tg, sm, FakeClock(NOW)).poll_once()
        assert len(replies(tg)) == 2
        assert offsets(tg) == [None, None, 11, None]

    run_bot(db_url, scenario)


@pytest.mark.parametrize(
    ("idle", "handled"), [(timedelta(days=5, hours=23), False), (timedelta(days=6), True)]
)
def test_after_six_idle_days_a_lower_update_id_is_handled(
    db_url: str, idle: timedelta, handled: bool
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(updates=[message(1000, "/start")]), FakeClock(NOW)
        bot = make_bot(tg, make_sessionmaker(db), clock)
        await bot.poll_once()
        await bot.poll_once()  # confirms 1000
        clock.advance(idle.total_seconds())
        tg.updates.append(message(5, "/status"))  # Telegram restarted ids at random, lower
        await bot.poll_once()
        assert (len(replies(tg)) == 2) is handled
        assert offsets(tg)[-1] == (None if handled else 1001)

    run_bot(db_url, scenario)


# -- polling -------------------------------------------------------------------------------------------------


def test_long_polling_parameters_and_webhook_removal(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(updates=[message(1, "/start")])
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        await bot.start()
        await bot.poll_once()
        (m0, p0, _), (m1, p1, t1), (m2, _, t2) = tg.requests
        assert (m0, p0) == ("deleteWebhook", {"drop_pending_updates": False})
        assert m1 == "getUpdates" and p1 == {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
        assert t1["read"] == 60 and t1["connect"] == 5
        assert m2 == "sendMessage" and t2["read"] == 15

    run_bot(db_url, scenario)


@pytest.mark.parametrize("where", ["getUpdates", "deleteWebhook"])
@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (("status", 401, "Unauthorized", None), "TELEGRAM_BOT_TOKEN"),
        (("status", 404, "Not Found", None), "TELEGRAM_API_BASE"),
    ],
)
def test_a_wrong_token_or_api_base_stops_the_bot(db_url: str, where: str, answer: Any, says: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram()
        (tg.poll_script if where == "getUpdates" else tg.webhook_script).append(answer)
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        with pytest.raises(BotStopped, match=says):
            await bot.start()
            await bot.poll_once()

    run_bot(db_url, scenario)


def test_a_rejected_token_while_replying_stops_the_bot_without_confirming(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(updates=[message(1, "/start")], script=[("status", 401, "Unauthorized", None)])
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        with pytest.raises(BotStopped) as stopped:
            await bot.poll_once()
        assert bot.offset is None and stopped.value.__cause__ is None

    run_bot(db_url, scenario)


def test_polling_failures_are_retried_with_backoff(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(updates=[message(1, "/start")]), FakeClock(NOW)
        tg.poll_script += [
            ("status", 500, "Internal", None),
            "connect_error",
            "raise",
            ("status", 429, "x", 7),
        ]
        tg.poll_script += [("status", 502, "Bad Gateway", None)] * 6
        await make_bot(tg, make_sessionmaker(db), clock).poll_once()
        assert len(replies(tg)) == 1
        # 1, 2, 4, then Telegram's 7, then doubling from 16 up to the 60 s cap.
        assert clock.now - NOW == timedelta(seconds=1 + 2 + 4 + 7 + 16 + 32 + 60 * 4)

    run_bot(db_url, scenario)


def test_no_token_in_any_log_line_or_error(db_url: str, caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg = FakeTelegram(updates=[message(1, "/status"), message(2, "/start", user=STRANGER)])
        tg.webhook_script = ["raise"]
        tg.poll_script = ["connect_error", "raise", ("status", 502, "Bad Gateway", None)]
        tg.script = ["raise", "connect_error", ("status", 500, "x", None)]
        bot = make_bot(tg, make_sessionmaker(db), FakeClock(NOW))
        await bot.start()
        await bot.poll_once()
        tg.poll_script = [("status", 409, "Conflict", None)] * 20
        with pytest.raises(BotStopped) as stopped:
            await bot.poll_once()
        assert TOKEN not in str(stopped.value) and stopped.value.__cause__ is None

    with caplog.at_level(logging.DEBUG):
        run_bot(db_url, scenario)
    assert caplog.records
    assert TOKEN not in caplog.text and TOKEN.split(":")[1] not in caplog.text


def test_a_conflict_is_waited_out_for_two_minutes_then_stops_the_bot(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        conflict = ("status", 409, "Conflict: terminated by other getUpdates request", None)
        tg, clock = FakeTelegram(updates=[message(1, "/start")]), FakeClock(NOW)
        tg.poll_script = [conflict] * 3  # the replaced bot's last long poll ends; this one takes over
        bot = make_bot(tg, make_sessionmaker(db), clock)
        await bot.poll_once()
        assert len(replies(tg)) == 1 and clock.now - NOW == timedelta(seconds=1 + 2 + 4)
        clock.advance(100)  # quiet polling in between
        # A later run of conflicts gets its own 2 minutes; one that outlasts them stops the bot.
        tg.poll_script = [conflict] * 50
        started = clock.now
        with pytest.raises(BotStopped, match="another process"):
            await bot.poll_once()
        assert clock.now - started == timedelta(seconds=1 + 2 + 4 + 8 + 16 + 32 + 60)

    run_bot(db_url, scenario)


def test_a_get_updates_answer_that_is_not_a_list_is_retried(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        tg, clock = FakeTelegram(updates=[message(1, "/start")], poll_script=["not_a_list"]), FakeClock(NOW)
        await make_bot(tg, make_sessionmaker(db), clock).poll_once()
        assert len(replies(tg)) == 1 and clock.now - NOW == timedelta(seconds=1)

    run_bot(db_url, scenario)


def _db_error(cls: type[DBAPIError], **kwargs: Any) -> DBAPIError:
    return cls("SELECT 1", {}, Exception("x"), **kwargs)


def _api(status: int, description: str = "x", retry_after: int | None = None) -> TelegramAPIError:
    return TelegramAPIError("sendMessage", status, description, retry_after=retry_after)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_api(409), ("fatal", None)),
        (_api(401), ("fatal", None)),
        (_api(404), ("fatal", None)),
        (_api(429), ("transient", 1.0)),
        (_api(429, retry_after=0), ("transient", 1.0)),
        (_api(429, retry_after=30), ("transient", 30.0)),
        (_api(429, retry_after=5000), ("transient", 60.0)),
        (_api(500), ("transient", None)),
        (_api(502), ("transient", None)),
        (_api(503), ("transient", None)),
        (_api(504), ("transient", None)),
        (_api(400, "Bad Request: message is not modified"), ("handled", None)),
        (_api(400, "Bad Request: query is too old and response timeout expired"), ("handled", None)),
        (_api(400, "Bad Request: chat not found"), ("deterministic", None)),
        (_api(403, "Forbidden: bot was blocked by the user"), ("deterministic", None)),
        (TelegramNotSent("sendMessage", "ConnectError"), ("transient", None)),
        (TelegramTransportError("sendMessage", "ReadTimeout"), ("transient", None)),
        (TelegramBadResponse("sendMessage", "HTTP 200 without a result"), ("transient", None)),
        (_db_error(OperationalError), ("transient", None)),
        (_db_error(InterfaceError), ("transient", None)),
        (DisconnectionError("gone"), ("transient", None)),
        (_db_error(DBAPIError, connection_invalidated=True), ("transient", None)),
        (_db_error(ProgrammingError), ("deterministic", None)),
        (_db_error(DBAPIError), ("deterministic", None)),
        (ConnectionRefusedError(), ("transient", None)),
        (OSError("network unreachable"), ("transient", None)),
        (TimeoutError(), ("transient", None)),
        (bot_module.MalformedUpdate("no chat"), ("deterministic", None)),
        (bot_module.UnknownCallback("x"), ("deterministic", None)),
        (KeyError("bug"), ("deterministic", None)),
        (ValueError("bug"), ("deterministic", None)),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else None,
)
def test_failure_classes(exc: BaseException, expected: tuple[str, float | None]) -> None:
    assert classify(exc) == expected


# -- the process ---------------------------------------------------------------------------------------------

PROCESS_TOKEN = "0:dummy-process-token-must-not-be-logged"


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_bot(db_url: str, api_base: str, workdir: Path) -> tuple[subprocess.Popen[bytes], Path]:
    """`job-radar bot run` as its own process, from a directory with no .env, with a minimal environment."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(workdir),
        "DATABASE_URL": db_url,
        "TELEGRAM_BOT_TOKEN": PROCESS_TOKEN,
        "TELEGRAM_API_BASE": api_base,
    }
    log_path = workdir / "bot.log"
    with log_path.open("wb") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "job_radar.cli", "bot", "run"],
            cwd=workdir,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    return proc, log_path


def _wait_for(path: Path, marker: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if marker in path.read_text(errors="replace"):
            return
        time.sleep(0.1)
    raise AssertionError(f"{marker!r} not logged within {seconds} s:\n{path.read_text(errors='replace')}")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_bot_run_stops_cleanly_on_a_signal(db_url: str, tmp_path: Path, sig: signal.Signals) -> None:
    proc, log_path = _start_bot(db_url, f"http://127.0.0.1:{_closed_port()}", tmp_path)
    try:
        _wait_for(log_path, "deleteWebhook failed", 60)  # alive and retrying
        proc.send_signal(sig)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    output = log_path.read_text()
    assert "bot stopped by a signal" in output
    assert PROCESS_TOKEN not in output and PROCESS_TOKEN.split(":")[1] not in output


class _Refuses(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.dumps({"ok": False, "error_code": 401, "description": "Unauthorized"}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # the request line holds the token
        pass


def test_bot_run_exits_3_when_telegram_rejects_the_token(db_url: str, tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Refuses)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        proc, log_path = _start_bot(db_url, f"http://127.0.0.1:{server.server_address[1]}", tmp_path)
        try:
            assert proc.wait(timeout=60) == 3
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    finally:
        server.shutdown()
    output = log_path.read_text()
    assert "bot stopped" in output and "TELEGRAM_BOT_TOKEN" in output
    assert PROCESS_TOKEN.split(":")[1] not in output


def test_the_client_itself_holds_httpx_logging_at_warning(tmp_path: Path) -> None:
    """Not langfuse's import, which happens to do the same: without the client's own setting, httpx would log
    every request URL, token included, at INFO."""
    code = (
        "import logging, sys; import job_radar.notify.telegram; "
        "assert 'langfuse' not in sys.modules; "
        "print(logging.getLogger('httpx').level, logging.getLogger('httpcore').level)"
    )
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == [str(logging.WARNING)] * 2


# -- the status text -----------------------------------------------------------------------------------------


def test_status_lines_show_only_a_live_pause_and_mark_truncated_lists() -> None:
    counts = {"queued": 0, "sending": 0, "sent": 9, "unknown": 25, "failed": 0, "cancelled_closed": 0}
    st = OutboxStatus(
        counts=counts,
        paused_until=NOW - timedelta(seconds=1),
        pause_reason="old",
        undecided={"llm_failed": 2, "held_pending": 0},
        undecided_at=NOW - timedelta(minutes=6),
        attention={"unknown": list(range(25, 5, -1)), "failed": []},
    )
    lines = status_lines(st, spent_usd=0.12346, cap_usd=2, now=NOW)
    assert not any(line.startswith("Paused") for line in lines)
    assert "Without a decision (0.1 h ago): eligibility_llm failed: 2" in lines
    assert lines[-3].startswith("Unknown: 25 24") and lines[-3].endswith(" 6 …")
    assert lines[-1] == "LLM spend today (UTC): $0.1235 of $2.00"
    live = OutboxStatus(counts=counts, paused_until=NOW + timedelta(days=3), pause_reason="x\u202e@evil.com")
    [paused] = [
        line for line in status_lines(live, spent_usd=0, cap_usd=2, now=NOW) if line.startswith("Paused")
    ]
    assert "3.0 days" in paused and "\u202e" not in paused and "@\u2060evil" in paused


def test_status_lines_show_the_fit_gate_causes() -> None:
    st = OutboxStatus(
        counts={"queued": 0},
        undecided={"llm_failed": 0, "fit_failed": 1, "extract_failed": 2, "fit_held": 3, "no_fit_step": 4},
        undecided_at=NOW,
    )
    [line] = [x for x in status_lines(st, spent_usd=0, cap_usd=2, now=NOW) if x.startswith("Without")]
    assert line == (
        "Without a decision (0.0 h ago): fit failed: 1; extract failed (fit has no input): 2;"
        " no fit an hour after the eligibility decision (budget cap, profile re-run?): 3;"
        " no fit step: the profile is missing or empty, nothing is sent: 4"
    )


# -- deployment ----------------------------------------------------------------------------------------------


def test_compose_bot_service_gets_only_what_it_needs() -> None:
    services = yaml.safe_load(Path("compose.yml").read_text())["services"]
    bot = services["bot"]
    assert bot["command"] == "job-radar bot run"
    assert "ports" not in bot
    assert set(bot["environment"]) == {
        "DATABASE_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_OWNER_ID",
        "TELEGRAM_API_BASE",
        "NOTIFY_SINCE",
        "LLM_DAILY_CAP_USD",
    }
    assert set(bot["depends_on"]) == {"db"}
    # A Docker restart (the Mac sleeping, a Docker Desktop update) must bring back every app service.
    assert {name: services[name].get("restart") for name in ("api", "worker", "bot")} == dict.fromkeys(
        ("api", "worker", "bot"), "unless-stopped"
    )
    with_openai = [name for name, s in services.items() if "OPENAI_API_KEY" in (s.get("environment") or {})]
    with_token = [
        name for name, s in services.items() if "TELEGRAM_BOT_TOKEN" in (s.get("environment") or {})
    ]
    assert with_openai == ["worker"] and sorted(with_token) == ["bot", "worker"]
    assert "USER app" in Path("Dockerfile").read_text()  # the shared image runs as non-root


def test_bot_run_passes_on_a_cancellation_from_outside(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only its own signal handlers end `bot run` quietly; a caller's cancellation must reach the caller."""
    from job_radar import cli

    settings = Settings(
        _env_file=None,
        telegram_bot_token=PROCESS_TOKEN,
        telegram_api_base=f"http://127.0.0.1:{_closed_port()}",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def run() -> None:
        task = asyncio.create_task(cli._run_bot())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_bot_run_without_a_token_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    from job_radar import cli

    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None, telegram_bot_token=None))
    assert asyncio.run(cli._run_bot()) == 2
