"""The sender: sweep, claim, send once, record (docs/specs/week-2.md, PR 9; decisions.md 2026-12-07).

At-most-once. The sender never repeats a send: only a closed list of outcomes means "certainly not
delivered" and puts the notification back in the queue; everything else leaves it `unknown`, listed in
`/status`, and only the owner's `resend` queues it again. A rare visible gap is cheaper than duplicates and
the machinery that bounds them.

arq does not stop two passes from overlapping (cron job ids are per scheduled slot), so every send is claimed
in the database: one short transaction under an advisory lock checks the gate and binds a `sending` send row
to the notification, then the request goes out with no transaction open, then the outcome is written fenced
on the send id. All times come from the injected clock, never the database's `now()`.

Repair edits (PR 10) share the claim: a delivered send whose message shows an older decision than its
`edit_version` is edited inside the window, one edit per claim slot, under the same lock and spacing, not
counted in the hourly message cap.

A pass must end inside arq's 60 s timeout: no claim starts after 30 s, a send has a 20 s deadline, and every
transaction here runs under `transaction_timeout` (4 s; Postgres 17), so 30 + 4 + 20 + 4 < 60. Recording the
outcome is shielded from cancellation, so a pass killed by that timeout still writes what it learned.

`failpoint` is a test hook between the claim and the request; crash tests raise a BaseException from it.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.notify.enqueue import BELGRADE, count_undecided
from job_radar.notify.hitl import current_label, edit_text, keyboard, record_edit
from job_radar.notify.render import Card, render_summary, render_vacancy
from job_radar.notify.telegram import TelegramAPIError, TelegramClient, TelegramNotSent
from job_radar.steps.engine import _rowcount

log = logging.getLogger(__name__)

Clock = Callable[[], datetime]
Sleeper = Callable[[float], Awaitable[None]]

DAY_START, DAY_END = time(9), time(21)  # Europe/Belgrade
HOURLY_CAP = 15  # messages in any rolling 60 minutes
SPACING = timedelta(seconds=1.1)  # Telegram's per-chat limit is about one message a second
SWEEP_AFTER = timedelta(seconds=60)  # arq kills a pass at 60 s: no live pass holds a send this old
SEND_DEADLINE_S = 20.0
LAST_CLAIM_AFTER = timedelta(seconds=30)  # 30 s + one 20 s send < arq's 60 s timeout
PAUSE_BASE_S, PAUSE_MAX_S = 60, 1800  # doubling pause for outages and unknown outcomes
GLOBAL_PAUSE_S = 3600  # the bot cannot reach the chat (blocked, wrong token or owner id)
RATE_LIMIT_PAUSE_S = 60  # a 429 without retry_after
RETRY_AFTER_MAX_S = 3600  # retry_after is clamped to [1 s, 1 h]
TXN_TIMEOUT_S = 4  # every sender transaction, lock waits included
# pg_advisory_xact_lock key of the claim; never taken together with the engine's budget lock.
_SENDER_LOCK_KEY = 0x6A72_6E73


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Claimed:
    notification_id: int
    send_id: int
    text: str
    markup: dict[str, Any] | None = None  # the buttons; none on a summary


@dataclass(frozen=True)
class ClaimedEdit:
    """A repair: rebuild the delivered message from current state and edit it."""

    send_id: int
    chat_id: int
    message_id: int
    version: int
    text: str
    markup: dict[str, Any]


@dataclass(frozen=True)
class Blocked:
    reason: str  # night | paused | hourly_cap | empty


@dataclass(frozen=True)
class Wait:
    seconds: float


@dataclass(frozen=True)
class Outcome:
    """What a send attempt means for the notification.

    kind: `delivered`; `requeue` (certainly not delivered, a global condition: pause, retry later);
    `failed` (Telegram refused this message); `unknown` (may have been delivered: never resent automatically).
    """

    kind: str
    error: str | None = None
    message_id: int | None = None
    pause_s: float | None = None  # fixed pause; None with `doubling` False means no pause
    doubling: bool = False


def classify(exc: BaseException) -> Outcome:
    """The closed whitelist of "certainly not delivered"; everything else is `unknown`."""
    error = f"{type(exc).__name__}: {exc}"[:500]
    if isinstance(exc, TelegramAPIError):
        if exc.status == 429:
            retry_after = exc.retry_after or RATE_LIMIT_PAUSE_S
            return Outcome("requeue", error, pause_s=min(max(retry_after, 1), RETRY_AFTER_MAX_S))
        chat_gone = exc.status == 400 and "chat not found" in exc.description.lower()
        # 404: wrong token or API base; Telegram processed nothing.
        if exc.status in (401, 403, 404) or chat_gone:
            return Outcome("requeue", error, pause_s=GLOBAL_PAUSE_S)
        if exc.status == 400:
            return Outcome("failed", error)
        return Outcome("unknown", error, doubling=True)  # every 5xx: Telegram has answered 500 and sent
    if isinstance(exc, TelegramNotSent):
        return Outcome("requeue", error, doubling=True)
    return Outcome("unknown", error, doubling=True)


class Sender:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        telegram: TelegramClient,
        *,
        chat_id: int,
        since: datetime,
        clock: Clock = utcnow,
        sleep: Sleeper = asyncio.sleep,
        failpoint: Callable[[str], None] | None = None,
        deadline_s: float = SEND_DEADLINE_S,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.telegram = telegram
        self.chat_id = chat_id
        self.since = since
        self.clock = clock
        self.sleep = sleep
        self._failpoint = failpoint
        self.deadline_s = deadline_s

    def _fp(self, name: str) -> None:
        if self._failpoint is not None:
            self._failpoint(name)

    async def run_pass(self) -> dict[str, int]:
        """Sweep, then claim-send-record until the gate closes, the queue is empty or 30 s have passed."""
        counts: Counter[str] = Counter()
        start = self.clock()
        counts["swept"] = await self.sweep()
        while self.clock() - start < LAST_CLAIM_AFTER:
            got, cancelled = await self.claim()
            counts["cancelled_closed"] += cancelled
            if isinstance(got, Wait):
                await self.sleep(got.seconds)
                continue
            if isinstance(got, Blocked):
                counts[got.reason] += 1
                break
            if isinstance(got, ClaimedEdit):
                error = await self.edit(got)
                counts["edit_" + await asyncio.shield(self.record_edit(got, error))] += 1
                continue
            self._fp("after_claim")
            outcome = await self.send(got)
            # Shielded: if arq cancels the pass now, the outcome is still written (a delivered message must
            # not end `unknown` because the pass was killed after Telegram answered).
            await asyncio.shield(self.record(got, outcome))
            counts[outcome.kind] += 1
        return {k: v for k, v in counts.items() if v}

    async def sweep(self) -> int:
        """Sends `sending` for over a minute belong to a dead pass: their outcome is unknown. Runs every
        pass, before the gate (so also at night and while paused). A stall makes a false `unknown`, never a
        resend."""
        now = self.clock()
        async with self.sessionmaker() as session, session.begin():
            await _bounded(session)
            swept = (
                await session.execute(
                    text(
                        "UPDATE notification_sends SET status = 'unknown', finished_at = :now,"
                        " error = 'no outcome recorded within 60 s (the pass died)'"
                        " WHERE status = 'sending' AND started_at < :cutoff RETURNING id, notification_id"
                    ),
                    {"now": now, "cutoff": now - SWEEP_AFTER},
                )
            ).all()
            for send_id, notification_id in swept:
                await session.execute(
                    text(
                        "UPDATE notifications SET status = 'unknown'"
                        " WHERE id = :n AND current_send_id = :s AND status = 'sending'"
                    ),
                    {"n": notification_id, "s": send_id},
                )
            if swept:
                await self._pause_doubling(session, now, "a pass died mid-send")
        return len(swept)

    async def claim(self) -> tuple[Claimed | ClaimedEdit | Blocked | Wait, int]:
        """Check the gate and bind the next queued notification to a new `sending` send row. Returns the claim
        (or why not) and how many notifications of closed vacancies were cancelled first."""
        now = self.clock()
        async with self.sessionmaker() as session, session.begin():
            await _bounded(session)
            await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SENDER_LOCK_KEY})
            # Notifications of vacancies that closed are cancelled in one statement, before the gate: a long
            # backlog of closed ones must not be walked row by row inside one claim (review, 2026-12-07).
            cancelled = _rowcount(
                await session.execute(
                    text(
                        "UPDATE notifications n SET status = 'cancelled_closed' FROM vacancies v"
                        " WHERE v.id = n.vacancy_id AND n.status = 'queued' AND v.closed_at IS NOT NULL"
                    )
                )
            )
            local = now.astimezone(BELGRADE).time()
            if not DAY_START <= local < DAY_END:
                return Blocked("night"), cancelled
            paused_until = await session.scalar(text("SELECT paused_until FROM sender_state WHERE id = 1"))
            if paused_until is not None and paused_until > now:
                return Blocked("paused"), cancelled
            # Claims and edits share the spacing.
            last = await session.scalar(
                text(
                    "SELECT GREATEST((SELECT max(started_at) FROM notification_sends),"
                    " (SELECT last_edit_at FROM sender_state WHERE id = 1))"
                )
            )
            # A `last` in the future means the clock went back: spacing it would stall every claim until real
            # time caught up, so it is ignored.
            if last is not None and timedelta(0) <= now - last < SPACING:
                return Wait((SPACING - (now - last)).total_seconds()), cancelled
            repair = await self._claim_edit(session, now)
            if repair is not None:
                return repair, cancelled
            in_hour = await session.scalar(
                text(
                    "SELECT count(*) FROM notification_sends"
                    " WHERE status IN ('delivered', 'unknown', 'sending') AND started_at > :since"
                ),
                {"since": now - timedelta(hours=1)},
            )
            if in_hour >= HOURLY_CAP:
                return Blocked("hourly_cap"), cancelled

            # A vacancy that closed after the bulk cancel above (milliseconds ago) is still sent: harmless.
            row = (
                await session.execute(
                    text(
                        "SELECT n.id, n.kind, v.title, v.company, v.location_raw, v.url,"
                        " v.first_seen_at, v.closed_at, b.source FROM notifications n"
                        " LEFT JOIN vacancies v ON v.id = n.vacancy_id"
                        " LEFT JOIN boards b ON b.id = v.board_id"
                        " WHERE n.status = 'queued'"
                        " ORDER BY n.kind != 'summary', n.backlog, v.first_seen_at, n.id"
                        " LIMIT 1 FOR UPDATE OF n SKIP LOCKED"
                    )
                )
            ).first()
            if row is None:
                return Blocked("empty"), cancelled
            send_id = await session.scalar(
                text(
                    "INSERT INTO notification_sends (notification_id, status, started_at, chat_id)"
                    " VALUES (:n, 'sending', :now, :chat) RETURNING id"
                ),
                {"n": row.id, "now": now, "chat": self.chat_id},
            )
            assert send_id is not None
            body = await self._render(session, row, send_id, now)
            await session.execute(
                text("UPDATE notification_sends SET text = :t WHERE id = :s"), {"t": body, "s": send_id}
            )
            await session.execute(
                text("UPDATE notifications SET status = 'sending', current_send_id = :s WHERE id = :n"),
                {"s": send_id, "n": row.id},
            )
            if row.kind == "summary":
                return Claimed(row.id, send_id, body, None), cancelled
            # A resend of a notification the owner already decided shows that decision (review, PR 10a): the
            # stored text stays the bare one, so later edits rebuild from it.
            label = await current_label(session, row.id)
            shown = edit_text(body, label, row.closed_at is not None)
            return Claimed(row.id, send_id, shown, keyboard(send_id, label)), cancelled

    async def _claim_edit(self, session: AsyncSession, now: datetime) -> ClaimedEdit | None:
        row = (
            await session.execute(
                text(
                    "SELECT s.id, s.chat_id, s.message_id, s.text, s.edit_version, s.notification_id,"
                    " v.closed_at"
                    " FROM notification_sends s JOIN notifications n ON n.id = s.notification_id"
                    " LEFT JOIN vacancies v ON v.id = n.vacancy_id"
                    " WHERE s.status = 'delivered' AND s.edited_version < s.edit_version AND NOT s.edit_dead"
                    " AND s.message_id IS NOT NULL AND s.text IS NOT NULL"
                    " ORDER BY s.id LIMIT 1 FOR UPDATE OF s SKIP LOCKED"
                )
            )
        ).first()
        if row is None:
            return None
        await session.execute(text("UPDATE sender_state SET last_edit_at = :now WHERE id = 1"), {"now": now})
        label = await current_label(session, row.notification_id)
        return ClaimedEdit(
            send_id=row.id,
            chat_id=row.chat_id,
            message_id=row.message_id,
            version=row.edit_version,
            text=edit_text(row.text, label, row.closed_at is not None),
            markup=keyboard(row.id, label),
        )

    async def _render(self, session: AsyncSession, row: Any, send_id: int, now: datetime) -> str:
        if row.kind == "summary":
            return render_summary(await count_undecided(session, since=self.since, now=now), send_id)
        card = Card(row.title, row.company, row.location_raw, row.source, row.first_seen_at, row.url)
        return render_vacancy(card, send_id)

    async def send(self, claimed: Claimed) -> Outcome:
        """The one request, outside any transaction, under a hard total deadline."""
        try:
            async with asyncio.timeout(self.deadline_s):
                message = await self.telegram.send_message(
                    self.chat_id, claimed.text, reply_markup=claimed.markup
                )
        except Exception as exc:  # every failure is classified; unmapped ones are `unknown`
            outcome = classify(exc)
            log.warning("send %s: %s -> %s", claimed.send_id, outcome.error, outcome.kind)
            return outcome
        return Outcome("delivered", message_id=message["message_id"])

    async def edit(self, claimed: ClaimedEdit) -> BaseException | None:
        """The repair edit, outside any transaction, under the send deadline. Returns the failure, if any."""
        try:
            async with asyncio.timeout(self.deadline_s):
                await self.telegram.edit_message_text(
                    claimed.chat_id, claimed.message_id, claimed.text, reply_markup=claimed.markup
                )
        except Exception as exc:
            log.warning("edit of send %s: %s: %s", claimed.send_id, type(exc).__name__, exc)
            return exc
        return None

    async def record_edit(self, claimed: ClaimedEdit, error: BaseException | None) -> str:
        """What the edit achieved. A transient failure pauses the sender as a failed send would (a 429 for its
        retry_after, an unreachable chat for an hour, an outage doubling); the edit is redone later."""
        now = self.clock()
        async with self.sessionmaker() as session, session.begin():
            await _bounded(session)
            result = await record_edit(session, claimed.send_id, claimed.version, error)
            if result == "transient" and error is not None:
                outcome = classify(error)
                reason = f"edit: {outcome.error}"
                if outcome.pause_s is not None:
                    await self._pause(session, now, outcome.pause_s, reason)
                else:
                    await self._pause_doubling(session, now, reason)
        return result

    async def record(self, claimed: Claimed, outcome: Outcome) -> None:
        """Write the outcome fenced on the send: a pass whose send was swept or resent meanwhile changes
        nothing, except that a late `delivered` upgrades its own send row, and its notification while that
        still points at this send: `unknown` (swept), or `queued` (the owner resent it, nobody claimed it yet;
        a claim rebinds `current_send_id`). Otherwise the next pass would send a known-delivered message."""
        now = self.clock()
        send_status, notification_status = {
            "delivered": ("delivered", "sent"),
            "requeue": ("rejected", "queued"),
            "failed": ("rejected", "failed"),
            "unknown": ("unknown", "unknown"),
        }[outcome.kind]
        delivered = outcome.kind == "delivered"
        from_statuses = ["sending", "unknown"] if delivered else ["sending"]
        params = {"s": claimed.send_id, "n": claimed.notification_id, "now": now}
        async with self.sessionmaker() as session, session.begin():
            await _bounded(session)
            fenced = _rowcount(
                await session.execute(
                    text(
                        "UPDATE notification_sends SET status = :st, finished_at = :now, error = :err,"
                        " message_id = :mid WHERE id = :s AND status = ANY(:from)"
                    ),
                    {
                        **params,
                        "st": send_status,
                        "err": outcome.error,
                        "mid": outcome.message_id,
                        "from": from_statuses,
                    },
                )
            )
            if not fenced:
                log.warning("send %s: outcome %s arrived too late, ignored", claimed.send_id, outcome.kind)
                return
            await session.execute(
                text(
                    "UPDATE notifications SET status = :st"
                    " WHERE id = :n AND current_send_id = :s AND status = ANY(:from)"
                ),
                {
                    **params,
                    "st": notification_status,
                    "from": [*from_statuses, *(["queued"] if delivered else [])],
                },
            )
            if outcome.kind == "delivered":
                await session.execute(text("UPDATE sender_state SET pause_step = 0 WHERE id = 1"))
            elif outcome.doubling:
                await self._pause_doubling(session, now, outcome.error or outcome.kind)
            elif outcome.pause_s is not None:
                await self._pause(session, now, outcome.pause_s, outcome.error or outcome.kind)

    async def _pause(self, session: AsyncSession, now: datetime, seconds: float, reason: str) -> None:
        # GREATEST: a shorter pause never cuts a longer one short.
        await session.execute(
            text(
                "UPDATE sender_state SET paused_until = GREATEST(paused_until, :until), pause_reason = :r"
                " WHERE id = 1"
            ),
            {"until": now + timedelta(seconds=seconds), "r": reason[:500]},
        )

    async def _pause_doubling(self, session: AsyncSession, now: datetime, reason: str) -> None:
        step = await session.scalar(
            text("UPDATE sender_state SET pause_step = pause_step + 1 WHERE id = 1 RETURNING pause_step - 1")
        )
        await self._pause(session, now, min(PAUSE_BASE_S * 2 ** min(step or 0, 10), PAUSE_MAX_S), reason)


async def _bounded(session: AsyncSession) -> None:
    """Cap the transaction (lock waits included) so a pass cannot outlive arq's timeout on a slow database."""
    await session.execute(text(f"SET LOCAL transaction_timeout = '{TXN_TIMEOUT_S}s'"))
