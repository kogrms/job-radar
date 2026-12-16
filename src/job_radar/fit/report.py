"""`job-radar report fit`: the fit verdict against the owner's first decision on sent notifications.

Two sections (docs/specs/week-3.md, PR 18b):
- **Gate.** Gated `fit_sample` rows: the blind sample of fit-low vacancies the gate held back. Every apply
  there is a vacancy the gate would have lost; k / p estimates how many, with an exact Poisson (Garwood)
  interval, and k = 0 gives only an upper bound. One line per profile version (`profile_sha` in the snapshot),
  because profile edits are routine.
- **Shadow.** Rows that are not gated (before the gate, or `FIT_GATE=false`): what dropping every `low` would
  have cost. A row that recorded its fit at enqueue (PR 18a) is judged by that fit, older rows by the latest
  done fit run of the vacancy.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.notify.recall import fn_bound_k0, garwood

FITS = ("high", "unclear", "low")
SAMPLES_PER_MONTH = 30  # ~1 fit-low sample a day at the volume of 2026-12 (spec PR 18b)


class FitReportError(Exception):
    """The window cannot be reported as one (the fit sample rate changed inside it)."""


@dataclass
class GateLine:
    answered: int = 0
    applied: int = 0
    unanswered: int = 0


@dataclass
class FitReport:
    since: datetime
    table: Counter[tuple[str, str]] = field(default_factory=Counter)  # (fit, owner decision) -> n
    skip_reasons_high: Counter[str] = field(default_factory=Counter)  # why the owner skipped a `high`
    no_fit_yet: int = 0  # decided shadow notifications without a fit verdict
    fit_sample_p: float | None = None
    gate: dict[str, GateLine] = field(default_factory=dict)  # profile sha -> sent fit_sample rows


async def build_fit_report(session: AsyncSession, *, since: datetime) -> FitReport:
    report = FitReport(since=since)
    gate_rows = (
        await session.execute(
            text(
                "SELECT n.fit_sample_p, n.snapshot->'fit'->>'profile_sha' AS sha, h.first_decision"
                " FROM notifications n LEFT JOIN human_decisions h ON h.notification_id = n.id"
                " WHERE n.kind = 'fit_sample' AND n.status = 'sent' AND n.enqueued_at >= :since"
            ),
            {"since": since},
        )
    ).all()
    ps = {row.fit_sample_p for row in gate_rows}
    if len(ps) > 1:
        raise FitReportError(
            f"the fit sample rate changed inside the window ({sorted(ps)}): pick a later --since"
        )
    report.fit_sample_p = ps.pop() if ps else None
    for row in gate_rows:
        line = report.gate.setdefault(row.sha or "unknown", GateLine())
        if row.first_decision is None:
            line.unanswered += 1
        else:
            line.answered += 1
            line.applied += row.first_decision == "apply"

    rows = (
        await session.execute(
            text(
                "SELECT h.first_decision, h.decision, h.reason,"
                " COALESCE(n.fit_label, f.result->>'fit') AS fit"
                " FROM notifications n JOIN human_decisions h ON h.notification_id = n.id"
                " LEFT JOIN LATERAL (SELECT result FROM step_runs WHERE vacancy_id = n.vacancy_id"
                "  AND step = 'fit' AND status = 'done' AND n.fit_run_id IS NULL"
                "  ORDER BY id DESC LIMIT 1) f ON true"
                " WHERE n.kind != 'summary' AND NOT n.gated AND n.status = 'sent' AND n.enqueued_at >= :since"
            ),
            {"since": since},
        )
    ).all()
    for row in rows:
        if row.fit is None:
            report.no_fit_yet += 1
            continue
        report.table[(row.fit, row.first_decision)] += 1
        if row.fit == "high" and row.decision == "skip":
            report.skip_reasons_high[row.reason or "no reason"] += 1
    return report


def _lost(k: int, p: float) -> str:
    """Applies the gate lost, estimated from k applies in a sample of rate p."""
    if k == 0:
        return f"k = 0: lost applies <= {fn_bound_k0(p):.1f} (one-sided 95%), no point estimate"
    lo, hi = garwood(k)
    return f"k = {k}: lost applies ~{k / p:.1f}, 95% interval {lo / p:.1f}-{hi / p:.1f} (exact Poisson for k)"


def _gate_line(line: GateLine, p: float) -> str:
    out = f"answered {line.answered}, applied {line.applied}, unanswered {line.unanswered};"
    out += f" {_lost(line.applied, p)}"
    if line.unanswered:
        out += f"; worst case (unanswered as apply): {_lost(line.applied + line.unanswered, p)}"
    return out


def gate_lines(r: FitReport) -> list[str]:
    lines = [f"Gate: blind sample of fit-low vacancies (fit_sample), sent since {r.since:%Y-%m-%d %H:%M %Z}"]
    if r.fit_sample_p is None:
        return [*lines, "  none sent yet"]
    p = r.fit_sample_p
    lines.append(f"  p = {p:.2f}; one line per profile version")
    lines += [f"  profile {sha[:12]}: {_gate_line(line, p)}" for sha, line in r.gate.items()]
    if len(r.gate) > 1:
        pooled = GateLine(
            answered=sum(g.answered for g in r.gate.values()),
            applied=sum(g.applied for g in r.gate.values()),
            unanswered=sum(g.unanswered for g in r.gate.values()),
        )
        lines.append("  Warning: the profile changed inside the window; the pooled line mixes versions.")
        lines.append(f"  pooled: {_gate_line(pooled, p)}")
    lines.append(
        f"  What a month can tell: ~{SAMPLES_PER_MONTH} samples; k = 0 still allows up to"
        f" {fn_bound_k0(p):.0f} lost applies at 95%."
    )
    lines.append(
        "  Rule: any apply here is a profile miss. File a task card with the posting's role (no company"
        " name), and fix the profile or raise FIT_SAMPLE_P."
    )
    return lines


def fit_lines(r: FitReport) -> list[str]:
    applied = sum(n for (_, d), n in r.table.items() if d == "apply")
    skipped = sum(n for (_, d), n in r.table.items() if d == "skip")
    lines = [
        *gate_lines(r),
        f"Shadow: sent notifications not gated, since {r.since:%Y-%m-%d %H:%M %Z}, with your first decision"
        f" and a fit verdict: {applied + skipped} (apply {applied}, skip {skipped});"
        f" without a fit verdict yet: {r.no_fit_yet}",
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
