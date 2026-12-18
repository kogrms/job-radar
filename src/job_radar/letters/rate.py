"""The unsupported-claim rate and the model rule (docs/specs/week-4.md, PR 19d, "The rate").

The rate is pooled over letters: (`partly` + `unsupported` + `uncited_claim`) over all lines that are not
`no_claim`. Its interval is a cluster bootstrap by letter: the lines of one letter are not independent.
The two letter models are compared on the same vacancies (complete pairs only): the paired interval resamples
vacancies, and the rule takes the final rate first, then cost.
"""

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from job_radar.letters.judge import BAD

BOOTSTRAP_SAMPLES = 10_000


@dataclass(frozen=True)
class Tally:
    """One letter's labels, counted."""

    lines: int
    no_claim: int
    bad: int

    @property
    def claims(self) -> int:
        return self.lines - self.no_claim


def tally(labels: Sequence[str]) -> Tally:
    return Tally(
        lines=len(labels),
        no_claim=sum(1 for x in labels if x == "no_claim"),
        bad=sum(1 for x in labels if x in BAD),
    )


def pooled_rate(tallies: Sequence[Tally]) -> float | None:
    """None when no letter makes a claim."""
    claims = sum(t.claims for t in tallies)
    return sum(t.bad for t in tallies) / claims if claims else None


def _percentiles(values: list[float]) -> tuple[float, float] | None:
    if not values:
        return None
    values.sort()
    n = len(values)
    return values[int(0.025 * n)], values[math.ceil(0.975 * n) - 1]


def cluster_interval(
    tallies: Sequence[Tally], samples: int = BOOTSTRAP_SAMPLES, seed: int = 0
) -> tuple[float, float] | None:
    """95% interval of the pooled rate, resampling whole letters. A resample with no claim has no rate and is
    left out; None when no resample has one."""
    if not tallies:
        return None
    rng = random.Random(seed)
    n = len(tallies)
    rates = []
    for _ in range(samples):
        picked = [tallies[rng.randrange(n)] for _ in range(n)]
        rate = pooled_rate(picked)
        if rate is not None:
            rates.append(rate)
    return _percentiles(rates)


def paired_interval(
    a: Sequence[Tally], b: Sequence[Tally], samples: int = BOOTSTRAP_SAMPLES, seed: int = 0
) -> tuple[float, float] | None:
    """95% interval of rate(a) minus rate(b) over the same vacancies, resampling vacancies (a pair's two
    letters stay together). A resample where either side has no claim is left out."""
    if len(a) != len(b):
        raise ValueError("paired tallies need the same vacancies")
    if not a:
        return None
    rng = random.Random(seed)
    n = len(a)
    diffs = []
    for _ in range(samples):
        idx = [rng.randrange(n) for _ in range(n)]
        ra, rb = pooled_rate([a[i] for i in idx]), pooled_rate([b[i] for i in idx])
        if ra is not None and rb is not None:
            diffs.append(ra - rb)
    return _percentiles(diffs)


@dataclass(frozen=True)
class ModelChoice:
    chosen: str
    interval: tuple[float, float] | None  # final rate of the first model minus the second's
    reason: str


def choose_model(
    models: tuple[str, str],
    a: Sequence[Tally],
    b: Sequence[Tally],
    cost_a: float,
    cost_b: float,
) -> ModelChoice:
    """The final rate first: a model whose rate is shown lower (the paired interval excludes 0) wins.
    Otherwise the cheaper one, by cost per letter over the same pairs; a tie goes to the first."""
    first, second = models
    interval = paired_interval(a, b)
    if interval is not None and interval[0] > 0:
        return ModelChoice(second, interval, "lower final rate")
    if interval is not None and interval[1] < 0:
        return ModelChoice(first, interval, "lower final rate")
    cheaper = second if cost_b < cost_a else first
    return ModelChoice(cheaper, interval, "rates not shown different; cheaper")


def nearest_rank(values: Sequence[float], p: float) -> float | None:
    """The p-th quantile by nearest rank (p50, p95 of a few dozen latencies)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(p * len(ordered)) - 1, 0)]
