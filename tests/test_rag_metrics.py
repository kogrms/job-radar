"""Retrieval metrics and the default rule on hand-built cases (docs/specs/week-4.md, PR 19b)."""

import pytest

from job_radar.rag.evalset import Fact, Question, Quote
from job_radar.rag.metrics import (
    Row,
    Span,
    choose,
    hits,
    paired_interval,
    precision_at,
    quote_facts,
    recall_at,
    reciprocal_rank,
)

Q = Quote("a.md", 100, 200)
NONE: frozenset[int] = frozenset()


def test_the_hit_rule_needs_half_the_quote() -> None:
    assert hits(Span("a.md", 150, 300), Q)  # 50 of 100
    assert not hits(Span("a.md", 151, 300), Q)  # 49 of 100
    assert hits(Span("a.md", 0, 1000), Q)
    assert not hits(Span("b.md", 0, 1000), Q)
    odd = Quote("a.md", 100, 201)  # 101 characters: 50 is under half, 51 is over
    assert not hits(Span("a.md", 151, 300), odd)
    assert hits(Span("a.md", 150, 300), odd)


def question() -> Question:
    # fact 1 has two equivalent quotes in different files; fact 2 has one
    return Question(
        "q",
        "en",
        "?",
        (Fact((Quote("a.md", 0, 10), Quote("b.md", 50, 60))), Fact((Quote("c.md", 0, 10),))),
    )


def test_a_chunk_states_the_facts_whose_quotes_it_hits() -> None:
    q = question()
    assert quote_facts(q, Span("b.md", 50, 60)) == {1}  # fact 1 through its second quote
    assert quote_facts(q, Span("c.md", 0, 10)) == {2}
    assert quote_facts(q, Span("z.md", 0, 10)) == NONE
    assert quote_facts(q, Span("a.md", 6, 10)) == NONE  # 4 of 10: under half


def test_recall_precision_and_reciprocal_rank_by_hand() -> None:
    ranked = [NONE, NONE, frozenset({1}), NONE, NONE, frozenset({2})]
    assert recall_at(ranked, 2, 5) == 0.5
    assert recall_at(ranked, 2, 10) == 1.0
    assert recall_at([frozenset({1}), frozenset({1})], 2, 5) == 0.5  # one fact, stated twice
    assert recall_at([frozenset({1, 2})], 2, 5) == 1.0  # one chunk, both facts
    assert recall_at([frozenset({3})], 2, 5) == 0.0  # a fact number the question does not have
    assert precision_at(ranked, 5) == pytest.approx(1 / 5)
    assert precision_at([frozenset({1})] * 3, 5) == pytest.approx(3 / 5)  # missing results are misses
    assert reciprocal_rank(ranked) == pytest.approx(1 / 3)
    assert reciprocal_rank([NONE]) == 0.0
    assert reciprocal_rank([]) == 0.0


def test_the_paired_interval() -> None:
    assert paired_interval([1, 0, 1], [1, 0, 1]) == (0.0, 0.0)
    lo, hi = paired_interval([1.0] * 25, [0.0] * 25)
    assert lo == hi == 1.0
    lo, hi = paired_interval([1, 0] * 12 + [1], [0, 1] * 12 + [0])
    assert lo < 0 < hi


def row(
    method: str,
    recall5: list[float],
    tokens: float = 100.0,
    partial: bool = False,
    strategy: str = "fixed",
    rr: list[float] | None = None,
) -> Row:
    return Row(strategy, method, recall5, recall5, recall5, rr or recall5, 500.0, tokens, partial=partial)


NOISY = [1.0] * 13 + [0.0] * 12
BETTER = [1.0] * 14 + [0.0] * 11  # one more question: inside the noise


def test_the_best_free_row_wins_outright() -> None:
    choice = choose([row("vector", NOISY), row("hybrid", BETTER), row("fts", [0.0] * 25)])
    assert choice.free.method == "hybrid" and choice.chosen.method == "hybrid"
    assert choice.paid is None and choice.interval is None


def test_rerank_must_be_shown_better_than_the_best_free_row() -> None:
    choice = choose([row("hybrid", NOISY), row("hybrid+rerank", BETTER)])
    assert choice.paid is not None and choice.paid.method == "hybrid+rerank"
    assert choice.interval is not None and choice.interval[0] <= 0
    assert choice.chosen.method == "hybrid"  # better on average, not shown better
    clear = choose([row("hybrid", [0.0] * 25), row("hybrid+rerank", [1.0] * 25)])
    assert clear.interval == (1.0, 1.0) and clear.chosen.method == "hybrid+rerank"


def test_rerank_is_compared_with_the_best_free_row_not_the_worst() -> None:
    rows = [row("vector", [0.0] * 25), row("hybrid", NOISY), row("hybrid+rerank", BETTER)]
    assert choose(rows).chosen.method == "hybrid"
    assert choose(list(reversed(rows))).chosen.method == "hybrid"


def test_the_interval_boundary_keeps_the_free_row() -> None:
    # Every question equal but one, which is better by 1: some resamples miss it, so the low end is 0.
    free = [0.0] * 25
    paid = [1.0] + [0.0] * 24
    choice = choose([row("vector", free), row("hybrid+rerank", paid)])
    assert choice.interval is not None and choice.interval[0] == 0.0
    assert choice.chosen.method == "vector"  # 0 is not above 0


def test_ties_go_to_mrr_then_fewer_tokens_and_partial_rows_never_compete() -> None:
    same = [1.0] * 25
    by_mrr = choose(
        [
            row("vector", same, rr=[0.5] * 25),
            row("fts", same, rr=[1.0] * 25),
        ]
    )
    assert by_mrr.chosen.method == "fts"
    by_tokens = choose(
        [
            row("hybrid", same, tokens=900, strategy="fixed"),
            row("hybrid", same, tokens=400, strategy="structure"),
            row("vector", [1.0] * 25, tokens=10, partial=True),
        ]
    )
    assert by_tokens.chosen.name == "structure + hybrid"
    with pytest.raises(ValueError, match="no complete free row"):
        choose([row("vector", same, partial=True), row("hybrid+rerank", same)])


def test_the_best_rerank_row_is_the_one_compared() -> None:
    rows = [
        row("hybrid", [0.0] * 25),
        row("hybrid+rerank", NOISY, strategy="fixed"),
        row("hybrid+rerank", [1.0] * 25, strategy="structure"),
        row("hybrid+rerank", [1.0] * 25, strategy="fixed", partial=True),
    ]
    choice = choose(rows)
    assert choice.paid is not None and choice.paid.name == "structure + hybrid+rerank"
    assert choice.chosen is choice.paid


def test_the_interval_is_95_percent_and_pairs_must_match() -> None:
    import random

    a = [1.0, 0.0, 1.0, 1.0, 0.0, 0.5, 1.0, 0.0, 1.0, 1.0]
    b = [0.0, 0.0, 1.0, 0.0, 0.0, 0.5, 1.0, 1.0, 0.0, 1.0]
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    rng = random.Random(0)
    means = sorted(sum(diffs[rng.randrange(10)] for _ in range(10)) / 10 for _ in range(10_000))
    assert paired_interval(a, b) == (means[250], means[9749])
    with pytest.raises(ValueError):
        paired_interval([1.0, 0.0], [1.0])
