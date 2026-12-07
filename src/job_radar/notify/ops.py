"""Operator queries and commands over the outbox: `job-radar notifications ...` and the bot's `/status`."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.models import NOTIFICATION_STATUSES
from job_radar.notify.render import UNDECIDED_CAUSES, defang

ATTENTION_IDS = 20  # unknown / failed ids listed by status, newest first


@dataclass(frozen=True)
class OutboxStatus:
    counts: dict[str, int] = field(default_factory=dict)  # by notification status, all keys present
    paused_until: datetime | None = None
    pause_reason: str | None = None
    oldest_queued_at: datetime | None = None
    undecided: dict[str, int] | None = None  # as of the last enqueue pass
    undecided_at: datetime | None = None
    attention: dict[str, list[int]] = field(default_factory=dict)  # unknown / failed ids, newest first


async def outbox_status(session: AsyncSession) -> OutboxStatus:
    counts = dict.fromkeys(NOTIFICATION_STATUSES, 0)
    for status, n in await session.execute(text("SELECT status, count(*) FROM notifications GROUP BY 1")):
        counts[status] = n
    state = (
        await session.execute(
            text("SELECT paused_until, pause_reason, undecided, undecided_at FROM sender_state WHERE id = 1")
        )
    ).one()
    oldest = await session.scalar(text("SELECT min(enqueued_at) FROM notifications WHERE status = 'queued'"))
    attention: dict[str, list[int]] = {}
    for status in ("unknown", "failed"):
        rows = await session.execute(
            text("SELECT id FROM notifications WHERE status = :s ORDER BY id DESC LIMIT :n"),
            {"s": status, "n": ATTENTION_IDS},
        )
        attention[status] = list(rows.scalars())
    return OutboxStatus(
        counts=counts,
        paused_until=state.paused_until,
        pause_reason=state.pause_reason,
        oldest_queued_at=oldest,
        undecided=state.undecided,
        undecided_at=state.undecided_at,
        attention=attention,
    )


def _age(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


def status_lines(st: OutboxStatus, *, spent_usd: float, cap_usd: float, now: datetime) -> list[str]:
    """The text of `job-radar notifications status` and of the bot's `/status` (plain text)."""
    lines = ["Notifications: " + ", ".join(f"{k} {v}" for k, v in st.counts.items())]
    if st.paused_until is not None and st.paused_until > now:
        reason = defang(st.pause_reason or "", 300)  # may quote Telegram's error description
        lines.append(
            f"Paused for {_age(st.paused_until - now)} (until {st.paused_until:%Y-%m-%d %H:%M} UTC): {reason}"
        )
    if st.oldest_queued_at is not None:
        lines.append(f"Oldest queued: {_age(now - st.oldest_queued_at)} ago")
    if st.undecided is not None and st.undecided_at is not None:
        causes = [f"{UNDECIDED_CAUSES.get(k, k)}: {n}" for k, n in st.undecided.items() if n]
        lines.append(
            f"Without a decision ({_age(now - st.undecided_at)} ago): " + ("; ".join(causes) or "none")
        )
    for status, ids in st.attention.items():
        if ids:
            more = " …" if st.counts.get(status, 0) > len(ids) else ""
            lines.append(f"{status.capitalize()}: {' '.join(map(str, ids))}{more}")
    if any(st.attention.values()):
        lines.append("Resend: job-radar notifications resend <ids> | --unknown | --failed")
    lines.append(f"LLM spend today (UTC): ${spent_usd:.4f} of ${cap_usd:.2f}")
    return lines


async def list_notifications(
    session: AsyncSession, *, statuses: list[str] | None = None, limit: int = 50
) -> list[Any]:
    """Newest first, with the last send's outcome. Titles are untrusted text: the CLI prints them as data."""
    where = "WHERE n.status IN :statuses" if statuses else ""
    stmt = text(
        "SELECT n.id, n.kind, n.status, n.decision, n.enqueued_at, v.title, s.id AS send_id,"
        " s.status AS send_status, s.error FROM notifications n"
        " LEFT JOIN vacancies v ON v.id = n.vacancy_id"
        f" LEFT JOIN notification_sends s ON s.id = n.current_send_id {where}"
        " ORDER BY n.id DESC LIMIT :limit"
    )
    params: dict[str, Any] = {"limit": limit}
    if statuses:
        stmt = stmt.bindparams(bindparam("statuses", expanding=True))
        params["statuses"] = statuses
    return list((await session.execute(stmt, params)).all())


async def resend(
    session: AsyncSession, *, ids: list[int] | None = None, status: str | None = None, force: bool = False
) -> list[int]:
    """Queue `unknown` / `failed` notifications again (`sent` too with `force`): by ids, or all of one status.

    One conditional UPDATE, so it cannot race a claim (a row being sent is `sending`, never matched).
    Resending an `unknown` one may duplicate a message that did arrive: the owner's call. Caller commits.
    """
    allowed = ["unknown", "failed"] + (["sent"] if force else [])
    if (ids is None) == (status is None):
        raise ValueError("give either ids or a status")
    if status is not None and status not in allowed:
        raise ValueError(f"status must be one of {allowed}")
    by = "id IN :ids" if ids is not None else "status = :status"
    stmt = text(
        f"UPDATE notifications SET status = 'queued' WHERE {by} AND status IN :allowed RETURNING id"
    ).bindparams(bindparam("allowed", expanding=True))
    params: dict[str, Any] = {"allowed": allowed}
    if ids is not None:
        stmt = stmt.bindparams(bindparam("ids", expanding=True))
        params["ids"] = ids
    else:
        params["status"] = status
    return sorted(r[0] for r in await session.execute(stmt, params))
