"""`job-radar report fit`: the shadow fit verdict against the owner's first decision on sent notifications.

What it answers before fit may filter anything: if every `low` were dropped, how many vacancies the owner
applied to would be lost, and how many skips would be saved. Only notifications with a first decision and a
done fit run of the vacancy count; the rest are shown beside.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FITS = ("high", "unclear", "low")


@dataclass
class FitReport:
    since: datetime
    table: Counter[tuple[str, str]] = field(default_factory=Counter)  # (fit, owner decision) -> n
    skip_reasons_high: Counter[str] = field(default_factory=Counter)  # why the owner skipped a `high`
    no_fit_yet: int = 0  # decided notifications whose vacancy has no done fit run


async def build_fit_report(session: AsyncSession, *, since: datetime) -> FitReport:
    rows = (
        await session.execute(
            text(
                "SELECT h.first_decision, h.decision, h.reason, f.result->>'fit' AS fit"
                " FROM notifications n JOIN human_decisions h ON h.notification_id = n.id"
                " LEFT JOIN LATERAL (SELECT result FROM step_runs WHERE vacancy_id = n.vacancy_id"
                "  AND step = 'fit' AND status = 'done' ORDER BY id DESC LIMIT 1) f ON true"
                " WHERE n.kind != 'summary' AND n.status = 'sent' AND n.enqueued_at >= :since"
            ),
            {"since": since},
        )
    ).all()
    report = FitReport(since=since)
    for row in rows:
        if row.fit is None:
            report.no_fit_yet += 1
            continue
        report.table[(row.fit, row.first_decision)] += 1
        if row.fit == "high" and row.decision == "skip":
            report.skip_reasons_high[row.reason or "no reason"] += 1
    return report


def fit_lines(r: FitReport) -> list[str]:
    applied = sum(n for (_, d), n in r.table.items() if d == "apply")
    skipped = sum(n for (_, d), n in r.table.items() if d == "skip")
    lines = [
        f"Sent notifications since {r.since:%Y-%m-%d %H:%M %Z} with your first decision and a fit verdict:"
        f" {applied + skipped} (apply {applied}, skip {skipped}); without a fit verdict yet: {r.no_fit_yet}",
        "fit      apply  skip",
    ]
    lines += [f"{fit:8} {r.table[(fit, 'apply')]:5}  {r.table[(fit, 'skip')]:4}" for fit in FITS]
    lost, saved = r.table[("low", "apply")], r.table[("low", "skip")]
    lines.append(
        f"If `low` were filtered: {lost} of {applied} applies lost, {saved} of {skipped} skips saved"
    )
    if r.skip_reasons_high:
        reasons = ", ".join(f"{k} {n}" for k, n in r.skip_reasons_high.most_common())
        lines.append(f"Skipped although fit said high (your reasons): {reasons}")
    return lines
