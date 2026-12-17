"""Retrieval metrics and the default rule (docs/specs/week-4.md, PR 19b, "Relevance", "Metrics", "Default").

Each retrieved chunk carries a label: the numbers (1-based) of the question's facts it states. A chunk
states a fact when it covers at least half of one of the fact's gold quotes, or when the judge says so
(rag/judge.py). recall@k is the share of a question's facts stated in the top k; precision@5 the share of the
top 5 that state any fact; MRR uses the rank of the first chunk that states any fact.
"""

import random
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field

from job_radar.rag.evalset import Question, Quote

# The method that costs money per query; every other method is free once the index exists.
PAID_METHOD = "hybrid+rerank"
BOOTSTRAP_SAMPLES = 10_000


@dataclass(frozen=True)
class Span:
    """A retrieved chunk as the hit rule sees it."""

    path: str
    start: int
    end: int


def hits(span: Span, quote: Quote) -> bool:
    if span.path != quote.path:
        return False
    overlap = min(span.end, quote.end) - max(span.start, quote.start)
    return overlap > 0 and 2 * overlap >= quote.end - quote.start


def quote_facts(question: Question, span: Span) -> frozenset[int]:
    """The facts whose gold quotes the chunk hits."""
    return frozenset(n for n, fact in enumerate(question.facts, 1) if any(hits(span, q) for q in fact.quotes))


def recall_at(labels: Sequence[frozenset[int]], n_facts: int, k: int) -> float:
    stated = set().union(*labels[:k]) & set(range(1, n_facts + 1))
    return len(stated) / n_facts


def precision_at(labels: Sequence[frozenset[int]], k: int) -> float:
    """Missing results (a method returned fewer than k) count as not relevant."""
    return sum(1 for label in labels[:k] if label) / k


def reciprocal_rank(labels: Sequence[frozenset[int]]) -> float:
    for rank, label in enumerate(labels, 1):
        if label:
            return 1.0 / rank
    return 0.0


def paired_interval(
    a: Sequence[float], b: Sequence[float], samples: int = BOOTSTRAP_SAMPLES, seed: int = 0
) -> tuple[float, float]:
    """95% bootstrap interval of mean(a - b), resampling questions (pairs stay together)."""
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(samples))
    return means[int(0.025 * samples)], means[int(0.975 * samples) - 1]


@dataclass
class Row:
    strategy: str
    method: str
    # Per question, in eval-set order; for a method run several times, the mean over runs.
    recall5: list[float]
    recall10: list[float]
    precision5: list[float]
    rr: list[float]
    mean_chunk_chars: float
    mean_top5_tokens: float
    run_recall5: list[float] = field(default_factory=list)  # the aggregate recall@5 of each run
    partial: bool = False

    @property
    def r5(self) -> float:
        return statistics.fmean(self.recall5) if self.recall5 else 0.0

    @property
    def r10(self) -> float:
        return statistics.fmean(self.recall10) if self.recall10 else 0.0

    @property
    def p5(self) -> float:
        return statistics.fmean(self.precision5) if self.precision5 else 0.0

    @property
    def mrr(self) -> float:
        return statistics.fmean(self.rr) if self.rr else 0.0

    @property
    def rank(self) -> tuple[float, float, float]:
        """Higher is better: recall@5, then MRR, then fewer tokens in the top 5."""
        return self.r5, self.mrr, -self.mean_top5_tokens

    @property
    def name(self) -> str:
        return f"{self.strategy} + {self.method}"


@dataclass(frozen=True)
class Choice:
    free: Row  # the free row with the best recall@5
    paid: Row | None  # the best complete rerank row, if any
    interval: tuple[float, float] | None  # 95% interval of paid minus free, recall@5 per question
    chosen: Row


def choose(rows: Sequence[Row]) -> Choice:
    """The free row with the best recall@5 (then MRR, then fewer tokens), unless the best rerank row is shown
    better than it: its 95% interval of the per-question difference lies above 0. Free rows cost the same,
    so the best of them wins outright; a rerank call is paid on every query, so it must earn its place.
    Partial rows never compete."""
    complete = [r for r in rows if not r.partial]
    free = [r for r in complete if r.method != PAID_METHOD]
    if not free:
        raise ValueError("no complete free row to choose from")
    best_free = max(free, key=lambda r: r.rank)
    paid = [r for r in complete if r.method == PAID_METHOD]
    if not paid:
        return Choice(best_free, None, None, best_free)
    best_paid = max(paid, key=lambda r: r.rank)
    lo, hi = paired_interval(best_paid.recall5, best_free.recall5)
    return Choice(best_free, best_paid, (lo, hi), best_paid if lo > 0 else best_free)
