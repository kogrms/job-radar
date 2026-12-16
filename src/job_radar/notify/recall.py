"""The recall report (docs/specs/week-2.md, PR 10, "Recall report"): how many vacancies the owner would apply
to does the filter let through?

Only `sent` notifications with a first decision enter the estimate. TP = `filtered` ones first decided
`apply`. The unfiltered sample shows each rejected vacancy with probability p; k = sampled ones first decided
`apply`, and FN-hat = k / p (Horvitz-Thompson). The interval is exact Poisson (Garwood) for k, scaled by 1/p
and mapped monotonically to recall = TP / (TP + FN); it is conservative, since k is binomial given FN. k = 0
gives the exact one-sided 95% binomial bound FN <= ln 20 / -ln(1 - p) instead (8.4 at p = 0.3), reported as a
lower bound on recall. With fewer than 5 sampled positives there is no point estimate, only bounds.

Everything else is shown beside the estimate, never in it: notifications not sent (queued, sending, unknown,
failed, closed before sending), sent but unanswered ones (also as a worst case: apply in the sample, skip in
the filtered part), vacancies without a decision, and the fit gate's own sample (`fit_sample`, measured by
`report fit`). A window in which p changed is refused, and so is one that mixes rows written with the fit
gate and without it (docs/specs/week-3.md, PR 18b): the two filters let different populations through.
"""

import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.models import NOTIFICATION_STATUSES

BELGRADE = ZoneInfo("Europe/Belgrade")
KINDS = ("filtered", "sample", "fit_sample")
ALPHA = 0.05
MIN_POINT_K = 5  # fewer sampled positives: bounds only


class RecallError(Exception):
    """The window cannot be estimated as one (p changed inside it, or it mixes gated and non-gated rows)."""


def _log_poisson_cdf(k: int, lam: float) -> float:
    """log P(X <= k) for X ~ Poisson(lam), summed in log space (exact for the k this report sees)."""
    if k < 0:
        return -math.inf
    if lam == 0:
        return 0.0
    terms = [i * math.log(lam) - lam - math.lgamma(i + 1) for i in range(k + 1)]
    top = max(terms)
    return top + math.log(sum(math.exp(t - top) for t in terms))


def _solve(f: Callable[[float], float], target: float, hi: float) -> float:
    """lam with f(lam) == target, f decreasing in lam on [0, hi]; bisection to 1e-10."""
    lo = 0.0
    while f(hi) > target:
        hi *= 2
    for _ in range(200):
        mid = (lo + hi) / 2
        if f(mid) > target:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-10:
            break
    return (lo + hi) / 2


def garwood(k: int, alpha: float = ALPHA) -> tuple[float, float]:
    """Exact two-sided (1 - alpha) limits for a Poisson mean given k observed events."""
    if k < 0:
        raise ValueError("k must be >= 0")
    upper = _solve(lambda lam: math.exp(_log_poisson_cdf(k, lam)), alpha / 2, hi=k + 10.0)
    if k == 0:
        return 0.0, upper
    # P(X >= k; lam) = alpha / 2  <=>  P(X <= k - 1; lam) = 1 - alpha / 2
    lower = _solve(lambda lam: math.exp(_log_poisson_cdf(k - 1, lam)), 1 - alpha / 2, hi=k + 10.0)
    return lower, upper


def fn_bound_k0(p: float, alpha: float = ALPHA) -> float:
    """One-sided bound on FN when no sampled positive was seen: (1 - p)^FN >= alpha."""
    return math.log(1 / alpha) / -math.log(1 - p)


@dataclass(frozen=True)
class Estimate:
    tp: int
    k: int
    p: float
    fn_hat: float
    point: float | None  # None: fewer than MIN_POINT_K sampled positives, or nothing to estimate
    lower: float | None
    upper: float | None
    one_sided: bool  # k = 0: only the lower bound means anything


def estimate(tp: int, k: int, p: float, alpha: float = ALPHA) -> Estimate:
    if not 0 < p < 1:
        raise ValueError(f"the sample rate must be in (0, 1), got {p}")

    def recall(fn: float) -> float | None:
        return tp / (tp + fn) if tp + fn > 0 else None

    fn_hat = k / p
    if tp == 0 and k == 0:  # no apply anywhere: recall is undefined, not 0
        return Estimate(tp, k, p, 0.0, None, None, None, False)
    if k == 0:
        return Estimate(tp, k, p, 0.0, None, recall(fn_bound_k0(p, alpha)), 1.0 if tp else None, True)
    lam_lo, lam_hi = garwood(k, alpha)
    point = recall(fn_hat) if k >= MIN_POINT_K else None
    # Recall falls as FN grows: the upper FN limit gives the lower recall bound.
    return Estimate(tp, k, p, fn_hat, point, recall(lam_hi / p), recall(lam_lo / p), False)


@dataclass
class RecallReport:
    since: datetime
    until: datetime | None = None
    counts: dict[str, Counter[str]] = field(default_factory=dict)  # kind -> status -> n
    answered: Counter[str] = field(default_factory=Counter)  # kind -> sent with a first decision
    applied: Counter[str] = field(default_factory=Counter)  # kind -> first decision apply
    unanswered: Counter[str] = field(default_factory=Counter)  # kind -> sent, no decision
    p: float | None = None
    undecided: int = 0
    result: Estimate | None = None
    worst: Estimate | None = None
    no_estimate: str | None = None  # why there is none, when there are notifications


async def build_report(
    session: AsyncSession, *, since: datetime, until: datetime | None = None
) -> RecallReport:
    """Notifications enqueued in [since, until); `until` None: up to now."""
    rows = (
        await session.execute(
            text(
                "SELECT n.kind, n.status, n.sample_p, n.gated, n.enqueued_at, h.first_decision"
                " FROM notifications n"
                " LEFT JOIN human_decisions h ON h.notification_id = n.id"
                " WHERE n.kind != 'summary' AND n.enqueued_at >= :since"
                " AND (CAST(:until AS timestamptz) IS NULL OR n.enqueued_at < :until)"
            ),
            {"since": since, "until": until},
        )
    ).all()
    report = RecallReport(since=since, until=until)
    report.counts = {kind: Counter() for kind in KINDS}
    ps = {row.sample_p for row in rows}
    if len(ps) > 1:
        raise RecallError(f"the sample rate changed inside the window ({sorted(ps)}): pick a later --since")
    ungated = [row.enqueued_at for row in rows if not row.gated]
    if ungated and len(ungated) < len(rows):
        day = (max(ungated).astimezone(BELGRADE) + timedelta(days=1)).date()
        raise RecallError(
            "the window mixes notifications from before the fit gate (or with FIT_GATE=false) and with it:"
            f" the filters differ. Gate only: --since {day:%Y-%m-%d}; before it: --until the gate's first day"
        )
    report.p = ps.pop() if ps else None
    for row in rows:
        report.counts[row.kind][row.status] += 1
        if row.status != "sent" or row.kind == "fit_sample":
            continue
        if row.first_decision is None:
            report.unanswered[row.kind] += 1
            continue
        report.answered[row.kind] += 1
        if row.first_decision == "apply":
            report.applied[row.kind] += 1
    # As the last enqueue pass stored it: the gate's causes are computed there, from the draws.
    stored = await session.scalar(text("SELECT undecided FROM sender_state WHERE id = 1"))
    report.undecided = sum((stored or {}).values())
    if report.p is not None and report.answered["sample"] == 0:
        # k = 0 bounds assume the sample was shown and answered; with no answered sample they say nothing
        # (review, PR 10b: "recall >= 54%" from no evidence at all).
        report.no_estimate = "no notification from the sample has been answered yet: no estimate"
    elif report.p is not None:
        tp, k = report.applied["filtered"], report.applied["sample"]
        report.result = estimate(tp, k, report.p)
        # Worst case for the unanswered: every sampled one an apply (more missed), every filtered one a skip.
        report.worst = estimate(tp, k + report.unanswered["sample"], report.p)
    return report


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:.0%}"


def _describe(e: Estimate) -> str:
    if e.tp == 0 and e.k == 0:
        return "nothing to estimate yet: no apply in either part"
    if e.tp == 0:
        return f"0%: no vacancy you applied to passed the filter (k = {e.k}, FN estimate {e.fn_hat:.1f})"
    if e.one_sided:
        return (
            f"recall >= {_pct(e.lower)} (one-sided 95%; k = 0, so FN <= {fn_bound_k0(e.p):.1f}"
            f" at p = {e.p:.2f})"
        )
    bounds = f"95% interval {_pct(e.lower)}-{_pct(e.upper)} (exact Poisson for k, conservative)"
    if e.point is None:
        return f"fewer than {MIN_POINT_K} sampled positives (k = {e.k}): no point estimate; {bounds}"
    return f"recall {_pct(e.point)}, {bounds}"


def report_lines(r: RecallReport) -> list[str]:
    until = f" until {r.until:%Y-%m-%d %H:%M %Z}" if r.until is not None else ""
    lines = [f"Notifications enqueued since {r.since:%Y-%m-%d %H:%M %Z}{until}:"]
    for kind, by_status in r.counts.items():
        total = sum(by_status.values())
        parts = ", ".join(f"{s} {by_status[s]}" for s in NOTIFICATION_STATUSES if by_status[s])
        closed = by_status["cancelled_closed"]
        share = f"; closed before sending {closed} of {total} ({_pct(closed / total)})" if total else ""
        lines.append(f"  {kind}: {total} ({parts or 'none'}){share}")
    not_sent = sum(n for kind in ("filtered", "sample") for s, n in r.counts[kind].items() if s != "sent")
    lines.append(
        f"Not in the estimate: {not_sent} not sent; sent but unanswered: filtered {r.unanswered['filtered']},"
        f" sample {r.unanswered['sample']}; vacancies without a decision now (not windowed): {r.undecided};"
        f" fit sample {sum(r.counts['fit_sample'].values())} (see report fit)"
    )
    if r.no_estimate is not None:
        lines.append("Recall: " + r.no_estimate)
        return lines
    if r.result is None:
        lines.append("No vacancy notifications in the window.")
        return lines
    lines.append(f"Filtered, answered {r.answered['filtered']}: apply (TP) {r.result.tp}")
    lines.append(
        f"Sample (p = {r.result.p:.2f}), answered {r.answered['sample']}: apply (k) {r.result.k},"
        f" FN estimate {r.result.fn_hat:.1f}"
    )
    lines.append("Recall: " + _describe(r.result))
    if r.worst is not None and (r.unanswered["sample"] or r.unanswered["filtered"]):
        lines.append("Worst case (unanswered: sample as apply, filtered as skip): " + _describe(r.worst))
    return lines
