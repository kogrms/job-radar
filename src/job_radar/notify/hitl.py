"""Buttons, taps, labels and edits (docs/specs/week-2.md, PR 10).

A delivered vacancy message carries apply / skip / why; after a skip, a row of fixed reasons. Every tap is a
row of `decision_events` (append-only, unique by Telegram's `update_id`); the label is derived by the
`human_decisions` view. A message is edited by rebuilding its text from state — the stored send text plus one
line with the current decision — so an edit is idempotent and a correction replaces the line.

Every decision event bumps `edit_version` on each send of the notification. Whoever edits (the bot
right after a tap, the sender as repair) sets `edited_version` to the version it rendered, never to the
current one: a stale edit that lands late leaves the send behind, and the sender redoes it.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.models import SKIP_REASONS_HUMAN
from job_radar.notify.render import defang, reference
from job_radar.notify.telegram import TelegramAPIError

ACTIONS = ("apply", "skip", "why")
REASONS = SKIP_REASONS_HUMAN
LABELS = {
    "apply": "Apply",
    "skip": "Skip",
    "why": "Why",
    "location": "Location",
    "stack": "Stack",
    "seniority": "Seniority",
    "company": "Company",
    "other": "Other",
}
CHOSEN = "✓ "
CALLBACK_BYTES = 64  # Telegram's limit on callback_data
MAX_ID = 2**63 - 1
MESSAGE_CHARS = 4096
EDIT_ERRORS_DEAD = 3
NOT_MODIFIED = "message is not modified"
EDIT_GONE = "message to edit not found"
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


class NotOurMessage(Exception):
    """A tap that names no vacancy message of ours (a summary, an unknown send, another message)."""


class SendInFlight(Exception):
    """The tapped message's send is still `sending`: its outcome is recorded within seconds. Transient."""


@dataclass(frozen=True)
class Tap:
    action: str  # apply | skip | why | reason
    send_id: int
    reason: str | None = None


@dataclass(frozen=True)
class Label:
    decision: str  # apply | skip
    reason: str | None
    first_decision: str


def callback_data(action: str, send_id: int, reason: str | None = None) -> str:
    ref = reference(send_id)
    data = f"reason:{reason}:{ref}" if action == "reason" else f"{action}:{ref}"
    assert len(data.encode()) <= CALLBACK_BYTES
    return data


def parse_callback(data: object) -> Tap | None:
    """None for anything this bot did not put on a button."""
    if not isinstance(data, str) or len(data.encode()) > CALLBACK_BYTES:
        return None
    parts = data.split(":")
    if len(parts) == 2 and parts[0] in ACTIONS:
        action, reason, ref = parts[0], None, parts[1]
    elif len(parts) == 3 and parts[0] == "reason" and parts[1] in REASONS:
        action, reason, ref = "reason", parts[1], parts[2]
    else:
        return None
    if not ref or len(ref) > 13 or any(ch not in _DIGITS for ch in ref):
        return None
    send_id = int(ref, 36)
    if send_id > MAX_ID:  # beyond bigint: forged data would make the database raise
        return None
    return Tap(action, send_id, reason)


def keyboard(send_id: int, label: Label | None) -> dict[str, Any]:
    """apply / skip / why, the current choice marked; the reason row while the decision is skip."""

    def button(action: str, chosen: bool, reason: str | None = None) -> dict[str, str]:
        name = reason or action
        return {
            "text": (CHOSEN if chosen else "") + LABELS[name],
            "callback_data": callback_data(action, send_id, reason),
        }

    decision = label.decision if label else None
    rows = [[button("apply", decision == "apply"), button("skip", decision == "skip"), button("why", False)]]
    if decision == "skip":
        assert label is not None
        rows.append([button("reason", label.reason == r, r) for r in REASONS])
    return {"inline_keyboard": rows}


def decision_line(label: Label, closed: bool) -> str:
    if label.decision == "skip":
        line = f"Decision: skip ({label.reason})" if label.reason else "Decision: skip (pick a reason)"
    else:
        line = "Decision: apply"
    return line + ("; the vacancy is closed" if closed else "")


def edit_text(send_text: str, label: Label | None, closed: bool) -> str:
    """The stored text plus exactly one decision line (≤ 3800 + reference + one line < 4096)."""
    if label is None:
        return send_text
    return f"{send_text}\n{decision_line(label, closed)}"


async def current_label(session: AsyncSession, notification_id: int) -> Label | None:
    row = (
        await session.execute(
            text("SELECT decision, reason, first_decision FROM human_decisions WHERE notification_id = :n"),
            {"n": notification_id},
        )
    ).first()
    return Label(row.decision, row.reason, row.first_decision) if row else None


@dataclass(frozen=True)
class TapResult:
    action: str
    recorded: bool  # False: a re-delivered update, nothing new stored
    notification_id: int
    send_id: int
    chat_id: int
    message_id: int
    closed: bool
    label: Label | None
    version: int  # the send's edit_version after this tap
    text: str  # the edit for a decision tap, the explanation for why
    markup: dict[str, Any]


async def record_tap(
    session: AsyncSession, *, tap: Tap, update_id: int, chat_id: int, message_id: int, now: datetime
) -> TapResult:
    """Store one tap and return what to edit or show. Caller commits."""
    row = (
        await session.execute(
            text(
                "SELECT s.id, s.status, s.chat_id, s.message_id, s.text, n.id AS notification_id, n.kind,"
                " n.decision, n.snapshot, n.sample_p, n.fit_run_id, n.gated, n.fit_sample_p, v.closed_at,"
                " v.location_raw, v.first_seen_at, b.source,"
                # The latest fit run only for rows that did not record theirs (before PR 18a).
                " CASE WHEN n.fit_run_id IS NULL THEN (SELECT f.result FROM step_runs f"
                "  WHERE f.vacancy_id = v.id AND f.step = 'fit' AND f.status = 'done'"
                "  ORDER BY f.id DESC LIMIT 1) END AS fit"
                " FROM notification_sends s JOIN notifications n ON n.id = s.notification_id"
                " LEFT JOIN vacancies v ON v.id = n.vacancy_id LEFT JOIN boards b ON b.id = v.board_id"
                " WHERE s.id = :s FOR UPDATE OF n"
            ),
            {"s": tap.send_id},
        )
    ).first()
    if row is None or row.kind == "summary" or row.chat_id != chat_id or row.text is None:
        raise NotOurMessage(f"send {tap.send_id}")
    if row.message_id is not None and row.message_id != message_id:
        raise NotOurMessage(f"send {tap.send_id} is message {row.message_id}, the tap came from {message_id}")
    if row.status == "sending":
        raise SendInFlight(f"send {tap.send_id}")
    n = row.notification_id
    if row.message_id is None:
        # The message exists, so the send was delivered whatever its recorded outcome said. The notification
        # becomes `sent` only if it still waits on this send as `unknown`: never over a resend in progress.
        await session.execute(
            text(
                "UPDATE notification_sends SET message_id = :mid, status = 'delivered',"
                " finished_at = COALESCE(finished_at, :now) WHERE id = :s AND message_id IS NULL"
            ),
            {"mid": message_id, "now": now, "s": row.id},
        )
        await session.execute(
            text(
                "UPDATE notifications SET status = 'sent'"
                " WHERE id = :n AND status = 'unknown' AND current_send_id = :s"
            ),
            {"n": n, "s": row.id},
        )
    ignored = False
    if tap.action == "reason":
        current = await session.scalar(
            text(
                "SELECT action FROM decision_events"
                " WHERE notification_id = :n AND action IN ('apply', 'skip')"
                " AND NOT ignored ORDER BY id DESC LIMIT 1"
            ),
            {"n": n},
        )
        ignored = current != "skip"
    recorded = (
        await session.scalar(
            text(
                "INSERT INTO decision_events"
                " (notification_id, send_id, action, reason, update_id, ignored, at)"
                " VALUES (:n, :s, :a, :r, :u, :ig, :now) ON CONFLICT (update_id) DO NOTHING RETURNING id"
            ),
            {
                "n": n,
                "s": row.id,
                "a": tap.action,
                "r": tap.reason,
                "u": update_id,
                "ig": ignored,
                "now": now,
            },
        )
    ) is not None
    if recorded and tap.action != "why":
        # Every copy, not only delivered ones: a copy still in flight, or `unknown` and later found delivered
        # by a tap, must catch up once delivered (the repair picks only delivered sends).
        await session.execute(
            text("UPDATE notification_sends SET edit_version = edit_version + 1 WHERE notification_id = :n"),
            {"n": n},
        )
    version = await session.scalar(
        text("SELECT edit_version FROM notification_sends WHERE id = :s"), {"s": row.id}
    )
    label = await current_label(session, n)
    closed = row.closed_at is not None
    body = why_text(row, label) if tap.action == "why" else edit_text(row.text, label, closed)
    return TapResult(
        action=tap.action,
        recorded=recorded,
        notification_id=n,
        send_id=row.id,
        chat_id=row.chat_id,
        message_id=message_id,
        closed=closed,
        label=label,
        version=int(version or 0),
        text=body,
        markup=keyboard(row.id, label),
    )


def why_text(row: Any, label: Label | None) -> str:
    """Before the first decision: only the vacancy's own facts, the same for every kind, so it cannot reveal
    the sample. After it: the snapshot, both verdicts with their quotes, the veto, the sample mark. Model and
    rule text is untrusted: defanged like the message fields."""
    facts = [
        f"Source: {row.source}, first seen {row.first_seen_at:%Y-%m-%d}",
        f"Location field: {defang(row.location_raw or '', 300)}",
    ]
    if label is None:
        return "\n".join([*facts, "Decide first (apply or skip); then Why shows the model's verdict."])
    snap = row.snapshot or {}
    llm, rules = snap.get("llm") or {}, snap.get("rules") or {}

    def quote(value: object) -> str:
        return defang(str(value), 300) if value else "-"

    shown = _shown_by(row)
    lines = [
        f"Your decision: {label.decision}"
        + (f" ({label.reason})" if label.reason else "")
        + (f"; first: {label.first_decision}" if label.first_decision != label.decision else ""),
        f"Policy decision when sent: {row.decision}; shown by: {shown}",
        f"LLM ({defang(str(llm.get('model') or '-'), 40)}): {quote(llm.get('label'))}:"
        f" {quote(llm.get('reason'))}",
        f"LLM quote: {quote(llm.get('evidence'))}",
        f"Rules ({defang(str(rules.get('version') or '-'), 40)}): {quote(rules.get('label'))}:"
        f" {quote(rules.get('rule'))}",
        f"Rules quote: {quote(rules.get('evidence'))}",
        f"Rules veto: {'yes' if snap.get('vetoed_by_rules') else 'no'}",
        *_fit_lines(row, quote),
        *facts,
    ]
    return "\n".join(lines)[:MESSAGE_CHARS]


def _shown_by(row: Any) -> str:
    """Which part of the policy sent the row: shown only after a decision, so a sample stays blind."""
    if row.kind == "fit_sample":
        return f"sample of fit-low vacancies (p = {row.fit_sample_p:.2f})"
    if row.kind == "sample" and row.gated:
        return f"sample of location-rejected vacancies that fit (p = {row.sample_p:.2f})"
    if row.kind == "sample":
        return f"unfiltered sample of rejected vacancies (p = {row.sample_p:.2f})"
    return "filter"


def _fit_lines(row: Any, quote: Callable[[object], str]) -> list[str]:
    """The fit verdict (week 3): shown only after a decision, so it cannot steer the label it is measured
    against. A row that recorded its fit at enqueue (spec PR 18a) shows that one, from the snapshot; an
    older row shows the latest fit run."""
    if row.fit_run_id is not None:
        fit = (row.snapshot or {}).get("fit") or {}
        head, label = "Fit at enqueue", fit.get("label")
    elif row.fit:
        fit = row.fit
        head, label = "Fit (shadow, does not filter)", fit.get("fit")
    else:
        return ["Fit (shadow): not computed yet"]
    return [
        f"{head}: {quote(label)} as {quote(fit.get('role'))}: {quote(fit.get('reason'))}",
        f"Fit quote: {quote(fit.get('evidence'))}",
    ]


def edit_failure(exc: BaseException) -> str:
    """`not_modified` (done), `gone` (dead), `refused` (counts toward dead), or `transient` (try later)."""
    if isinstance(exc, TelegramAPIError) and exc.status == 400:
        description = exc.description.lower()
        if NOT_MODIFIED in description:
            return "not_modified"
        if EDIT_GONE in description:
            return "gone"
        if "chat not found" not in description:
            return "refused"
    return "transient"


async def record_edit(session: AsyncSession, send_id: int, version: int, exc: BaseException | None) -> str:
    """Write what an edit of `version` achieved. Returns done | dead | refused | transient. Caller commits."""
    outcome = "done" if exc is None else edit_failure(exc)
    if outcome in ("done", "not_modified"):
        await session.execute(
            text("UPDATE notification_sends SET edited_version = :v, edit_errors = 0 WHERE id = :s"),
            {"v": version, "s": send_id},
        )
        return "done"
    if outcome == "gone":
        await session.execute(
            text("UPDATE notification_sends SET edit_dead = true WHERE id = :s"), {"s": send_id}
        )
        return "dead"
    if outcome == "refused":
        await session.execute(
            text(
                "UPDATE notification_sends SET edit_errors = edit_errors + 1,"
                " edit_dead = edit_errors + 1 >= :dead WHERE id = :s"
            ),
            {"s": send_id, "dead": EDIT_ERRORS_DEAD},
        )
        return "refused"
    return "transient"
