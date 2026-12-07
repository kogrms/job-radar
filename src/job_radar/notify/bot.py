"""The bot process (docs/specs/week-2.md, PR 9, "The bot process"): long polling, owner-only, `/status`.

It runs in its own container beside the worker; either can die without stopping the other. It reads the
outbox and the LLM ledger and writes nothing in PR 9 (taps and labels come in PR 10). It never touches the
sender's pause: a 429 on its own calls is waited out here, at most 60 s per attempt.

Updates are handled one at a time, in order. The offset lives in memory only: `getUpdates` confirms an update
only when called with a higher offset, so a crash before that re-delivers it, and handlers must be
idempotent (commands read; taps, in PR 10, are keyed by `update_id`). Failures:
- transient (network, Telegram 5xx / 429, the database unreachable): retried with backoff, offset kept, so an
  update is never dropped for a passing fault;
- deterministic (a malformed update, unknown callback data, any other error): 3 tries, then skipped with an
  error line;
- harmless 400s ("query is too old", "message is not modified"): handled;
- fatal (401 / 404: wrong token or API base; 409, another poller, once it has lasted 2 minutes): the process
  stops with a clear message. A 409 is waited out first: after a redeploy the replaced container's long poll
  can still be open for up to 50 s.
"""

import asyncio
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar

from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.llm.ledger import Ledger
from job_radar.notify.hitl import (
    NotOurMessage,
    SendInFlight,
    TapResult,
    parse_callback,
    record_edit,
    record_tap,
)
from job_radar.notify.ops import outbox_status, status_lines
from job_radar.notify.render import HIDDEN_CATEGORIES
from job_radar.notify.telegram import (
    TelegramAPIError,
    TelegramBadResponse,
    TelegramClient,
    TelegramNotSent,
    TelegramTransportError,
)

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 50
POLL_READ_TIMEOUT_S = 60
ALLOWED_UPDATES = ["message", "callback_query"]
# Telegram restarts update ids at random after a week without updates; an offset kept past that could be
# above the new ids and silently confirm them.
OFFSET_RESET_AFTER = timedelta(days=6)
DETERMINISTIC_TRIES = 3
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 60.0
RETRY_AFTER_MAX_S = 60
CONFLICT_GRACE = timedelta(minutes=2)  # > POLL_TIMEOUT_S: a replaced bot's last long poll
HARMLESS_400 = ("query is too old", "message is not modified")
NAME_CHARS = 64

START_TEXT = (
    "job-radar: vacancy notifications arrive here between 09:00 and 21:00 Belgrade time.\n"
    "/status shows the outbox, the pause and today's LLM spend."
)
HELP_TEXT = "Commands: /status, /start."

Kind = Literal["transient", "deterministic", "handled", "fatal"]
T = TypeVar("T")


class BotStopped(Exception):
    """A failure retrying cannot fix: another poller, a wrong token or API base."""


class MalformedUpdate(Exception):
    pass


class UnknownCallback(Exception):
    pass


def escape(value: object, limit: int = NAME_CHARS) -> str:
    """User-supplied text for a log line: control, format and line-separator characters as `\\uXXXX`."""
    text = "-" if value is None else str(value)
    return "".join(
        f"\\u{ord(ch):04x}" if unicodedata.category(ch) in HIDDEN_CATEGORIES else ch for ch in text[:limit]
    )


def classify(exc: BaseException) -> tuple[Kind, float | None]:
    """What a failure means for the update being handled, and how long Telegram asked us to wait."""
    if isinstance(exc, TelegramAPIError):
        if exc.status == 409:
            return "fatal", None
        if exc.status in (401, 404):
            return "fatal", None
        if exc.status == 429:
            return "transient", float(min(max(exc.retry_after or 1, 1), RETRY_AFTER_MAX_S))
        if exc.status >= 500:
            return "transient", None
        if exc.status == 400 and any(h in exc.description.lower() for h in HARMLESS_400):
            return "handled", None
        return "deterministic", None
    if isinstance(exc, TelegramNotSent | TelegramTransportError | TelegramBadResponse):
        return "transient", None
    if isinstance(exc, OperationalError | InterfaceError | DisconnectionError):
        return "transient", None
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return "transient", None
    if isinstance(exc, SendInFlight):  # the sender records the outcome within seconds
        return "transient", None
    if isinstance(exc, OSError):  # TimeoutError too; asyncpg raises ConnectionRefusedError unwrapped
        return "transient", None
    return "deterministic", None


def _is_conflict(exc: BaseException) -> bool:
    return isinstance(exc, TelegramAPIError) and exc.status == 409


def _fatal_message(exc: BaseException) -> str:
    if _is_conflict(exc):
        return (
            f"another process has been polling this bot for 2 minutes ({exc}): stop it, then start this one"
        )
    return f"Telegram rejected the bot ({exc}): check TELEGRAM_BOT_TOKEN and TELEGRAM_API_BASE"


def _describe(exc: BaseException) -> str:
    """For log lines. Telegram errors never carry the URL; database errors carry SQL, not secrets."""
    return f"{type(exc).__name__}: {str(exc)[:300]}"


def _command(text: str) -> str | None:
    """`/status@job_radar_bot extra` → `/status`; plain text → None."""
    head = text.strip().split(maxsplit=1)[0] if text.strip() else ""
    if not head.startswith("/"):
        return None
    return head.split("@", 1)[0].lower()


def _is_owner_chat(owner_id: int | None, user: object, chat: object) -> bool:
    return (
        owner_id is not None
        and isinstance(user, dict)
        and isinstance(chat, dict)
        and user.get("id") == owner_id
        and chat.get("type") == "private"
        and chat.get("id") == owner_id
    )


class Bot:
    def __init__(
        self,
        client: TelegramClient,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        owner_id: int | None,
        daily_cap_usd: float,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.client = client
        self.sessionmaker = sessionmaker
        self.owner_id = owner_id
        self.daily_cap_usd = daily_cap_usd
        self.clock = clock
        self.sleep = sleep
        self.offset: int | None = None  # unset at start: Telegram sends every unconfirmed update
        self.last_update_at: datetime | None = None
        self._conflict_since: datetime | None = None  # first 409 of the current run of them

    async def run(self) -> None:
        await self.start()
        while True:
            await self.poll_once()

    async def start(self) -> None:
        if self.owner_id is None:
            log.warning(
                "setup mode: TELEGRAM_OWNER_ID is unset, so the bot answers nobody; send it /start and copy"
                " your user id from the log line into .env"
            )
        await self._retrying("deleteWebhook", self.client.delete_webhook)

    async def poll_once(self) -> int:
        """One getUpdates call and every update it returned. Returns how many updates came."""
        now = self.clock()
        if self.offset is not None and self.last_update_at is not None:
            if now - self.last_update_at >= OFFSET_RESET_AFTER:
                log.info("no updates for 6 days: offset unset (Telegram may restart update ids lower)")
                self.offset = None
        offset = self.offset

        async def get() -> list[Any]:
            return await self.client.get_updates(
                offset,
                timeout_s=POLL_TIMEOUT_S,
                read_timeout_s=POLL_READ_TIMEOUT_S,
                allowed_updates=ALLOWED_UPDATES,
            )

        updates = await self._retrying("getUpdates", get)
        for update in updates:
            await self._process(update)
        return len(updates)

    async def _retrying(self, what: str, call: Callable[[], Awaitable[T]]) -> T:
        """A Telegram call outside an update: everything but a fatal answer is retried with backoff."""
        delay = BACKOFF_BASE_S
        while True:
            try:
                result = await call()
            except Exception as exc:
                kind, hint = classify(exc)
                if kind == "fatal" and _is_conflict(exc) and self._conflict_is_young():
                    kind = "transient"
                if kind == "fatal":
                    raise BotStopped(_fatal_message(exc)) from None
                wait = hint if hint is not None else delay
                log.warning("%s failed (%s); retrying in %.0f s", what, _describe(exc), wait)
                await self.sleep(wait)
                delay = min(delay * 2, BACKOFF_MAX_S)
            else:
                self._conflict_since = None
                return result

    def _conflict_is_young(self) -> bool:
        now = self.clock()
        if self._conflict_since is None:
            self._conflict_since = now
        return now - self._conflict_since < CONFLICT_GRACE

    async def _process(self, update: object) -> None:
        update_id = update.get("update_id") if isinstance(update, dict) else None
        if not isinstance(update, dict) or not isinstance(update_id, int):
            # Nothing to confirm it by; the next update's id moves the offset past it.
            log.error("an update without an update_id was skipped")
            return
        delay, failures = BACKOFF_BASE_S, 0
        while True:
            try:
                await self.handle(update)
            except Exception as exc:
                kind, hint = classify(exc)
                if kind == "fatal":
                    raise BotStopped(_fatal_message(exc)) from None
                if kind == "transient":
                    wait = hint if hint is not None else delay
                    log.warning("update %d: %s; retrying in %.0f s", update_id, _describe(exc), wait)
                    await self.sleep(wait)
                    delay = min(delay * 2, BACKOFF_MAX_S)
                    continue
                if kind == "deterministic":
                    failures += 1
                    if failures < DETERMINISTIC_TRIES:
                        log.warning("update %d failed (%s); try %d", update_id, _describe(exc), failures + 1)
                        continue
                    log.error("update %d skipped after %d failures: %s", update_id, failures, _describe(exc))
            break
        self.offset = update_id + 1
        self.last_update_at = self.clock()

    async def handle(self, update: dict[str, Any]) -> None:
        if "message" in update:
            await self._on_message(update["message"])
        elif "callback_query" in update:
            await self._on_callback(update["callback_query"], update["update_id"])
        else:
            log.info("update %s of another kind ignored", update.get("update_id"))

    async def _on_message(self, message: object) -> None:
        if not isinstance(message, dict):
            raise MalformedUpdate("message is not an object")
        chat, user = message.get("chat"), message.get("from")
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), int):
            raise MalformedUpdate("message without a chat")
        text = message.get("text")
        command = _command(text) if isinstance(text, str) else None
        user = user if isinstance(user, dict) else {}
        if self.owner_id is None:
            if command == "/start":
                log.warning(
                    "setup mode: /start from user id %s, username %s, first name %s, in a %s chat;"
                    " if this is you, set TELEGRAM_OWNER_ID=%s",
                    escape(user.get("id")),
                    escape(user.get("username")),
                    escape(user.get("first_name")),
                    escape(chat.get("type")),
                    escape(user.get("id")),
                )
            return
        forwarded = any(k in message for k in ("forward_origin", "forward_date", "forward_from"))
        if forwarded or not _is_owner_chat(self.owner_id, user, chat):
            log.info(
                "ignored a %smessage from user id %s (username %s, first name %s) in a %s chat",
                "forwarded " if forwarded else "",
                escape(user.get("id")),
                escape(user.get("username")),
                escape(user.get("first_name")),
                escape(chat.get("type")),
            )
            return
        if command == "/start":
            await self._reply(START_TEXT)
        elif command == "/status":
            await self._reply(await self.status_text())
        else:
            await self._reply(HELP_TEXT)

    async def _on_callback(self, callback: object, update_id: int) -> None:
        if not isinstance(callback, dict) or not isinstance(callback.get("from"), dict):
            raise MalformedUpdate("callback without a sender")
        user, message = callback["from"], callback.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if not _is_owner_chat(self.owner_id, user, chat):
            log.info(
                "ignored a callback from user id %s (username %s) in a %s chat",
                escape(user.get("id")),
                escape(user.get("username")),
                escape(chat.get("type") if isinstance(chat, dict) else None),
            )
            return
        tap = parse_callback(callback.get("data"))
        message_id = message.get("message_id") if isinstance(message, dict) else None
        query_id = callback.get("id")
        if tap is None:
            await self._answer_rejected(query_id)
            raise UnknownCallback(f"callback data {escape(callback.get('data'))}")
        if not isinstance(message_id, int) or not isinstance(query_id, str):
            raise MalformedUpdate("callback without a message id or a query id")
        assert self.owner_id is not None
        try:
            async with self.sessionmaker() as session, session.begin():
                result = await record_tap(
                    session,
                    tap=tap,
                    update_id=update_id,
                    chat_id=self.owner_id,
                    message_id=message_id,
                    now=self.clock(),
                )
        except NotOurMessage:
            await self._answer_rejected(query_id)
            raise
        if tap.action == "why":
            # Answered first, so the spinner stops at once; if the reply fails, the retried update answers
            # again (a harmless 400, ignored by _answer) and sends the reply.
            await self._answer(query_id, None)
            await self.client.send_message(self.owner_id, result.text, reply_to=message_id)
        else:
            await self._edit(result)
            # Last: a failure above retries the whole update, and every step is idempotent.
            await self._answer(query_id, "Saved; the vacancy is closed" if result.closed else "Saved")

    async def _answer(self, query_id: str, text: str | None) -> None:
        """A second answer to one query (a retried update) gets a harmless 400; it must not end the update
        as handled before the rest of it ran."""
        try:
            await self.client.answer_callback_query(query_id, text)
        except TelegramAPIError as exc:
            if classify(exc)[0] != "handled":
                raise

    async def _answer_rejected(self, query_id: object) -> None:
        """Stop the button's spinner for a tap the bot will not act on; best effort."""
        if not isinstance(query_id, str):
            return
        try:
            await self.client.answer_callback_query(query_id, None)
        except Exception as exc:
            log.info("answer to a rejected tap failed: %s", _describe(exc))

    async def _edit(self, result: TapResult) -> None:
        """Edit the tapped message at any hour. A failure is left to the sender's repair (it needs nothing
        from this update), so it never holds the bot."""
        error: BaseException | None = None
        try:
            await self.client.edit_message_text(
                result.chat_id, result.message_id, result.text, reply_markup=result.markup
            )
        except Exception as exc:
            error = exc
        async with self.sessionmaker() as session, session.begin():
            outcome = await record_edit(session, result.send_id, result.version, error)
        if error is not None:
            log.warning("edit of send %s: %s -> %s", result.send_id, _describe(error), outcome)

    async def status_text(self) -> str:
        async with self.sessionmaker() as session:
            outbox = await outbox_status(session)
        spent = await Ledger(self.sessionmaker).spent_today()
        lines = status_lines(outbox, spent_usd=spent, cap_usd=self.daily_cap_usd, now=self.clock())
        return "\n".join(lines)

    async def _reply(self, text: str) -> None:
        assert self.owner_id is not None
        await self.client.send_message(self.owner_id, text)
