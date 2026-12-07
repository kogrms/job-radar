"""Operator queries and commands over the outbox (`job-radar notifications ...`; `/status` in PR 9b)."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.models import NOTIFICATION_STATUSES


@dataclass(frozen=True)
class OutboxStatus:
    counts: dict[str, int] = field(default_factory=dict)  # by notification status, all keys present
    paused_until: datetime | None = None
    pause_reason: str | None = None
    oldest_queued_at: datetime | None = None
    undecided: dict[str, int] | None = None  # as of the last enqueue pass
    undecided_at: datetime | None = None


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
    return OutboxStatus(
        counts=counts,
        paused_until=state.paused_until,
        pause_reason=state.pause_reason,
        oldest_queued_at=oldest,
        undecided=state.undecided,
        undecided_at=state.undecided_at,
    )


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
