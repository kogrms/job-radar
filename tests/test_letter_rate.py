"""The unsupported-claim rate, its cluster bootstrap and the model rule, pinned on hand-built labels
(docs/specs/week-4.md, PR 19d, "Verify")."""

import pytest

from job_radar.letters.rate import (
    Tally,
    choose_model,
    cluster_interval,
    nearest_rank,
    paired_interval,
    pooled_rate,
    tally,
)

S, P, U, C, N = "supported", "partly", "unsupported", "uncited_claim", "no_claim"


def test_a_tally_counts_bad_lines_and_no_claim_lines() -> None:
    t = tally([S, P, U, C, N, N])
    assert t == Tally(lines=6, no_claim=2, bad=3)
    assert t.claims == 4


def test_the_rate_is_pooled_over_letters_not_a_mean_of_letter_rates() -> None:
    letters = [tally([S, S, N, P]), tally([U, C, S, N]), tally([S, S])]
    # 1 + 2 + 0 bad lines over 3 + 3 + 2 claims; the mean of letter rates would be (1/3 + 2/3 + 0) / 3.
    assert pooled_rate(letters) == pytest.approx(3 / 8)


def test_no_claim_lines_leave_the_denominator_and_no_claim_at_all_has_no_rate() -> None:
    assert pooled_rate([tally([S, N, N, N])]) == 0.0
    assert pooled_rate([tally([U, N, N, N])]) == 1.0
    assert pooled_rate([tally([N, N])]) is None
    assert pooled_rate([]) is None


def test_the_interval_resamples_whole_letters() -> None:
    # One letter with 2 bad claims, one with 8 good ones: the pooled rate is 0.2. Resampling letters gives
    # 1.0 (both copies of the first), 0.2 or 0.0, so the interval spans [0, 1]; resampling lines would give
    # a narrow interval around 0.2.
    letters = [Tally(lines=2, no_claim=0, bad=2), Tally(lines=8, no_claim=0, bad=0)]
    assert pooled_rate(letters) == pytest.approx(0.2)
    assert cluster_interval(letters) == (0.0, 1.0)


def test_the_interval_cuts_at_2_5_and_97_5_percent() -> None:
    # 10 letters of one claim, 3 of them bad: a resample's bad count is Binomial(10, 0.3). P(0 bad) = 2.8%,
    # so the 2.5th percentile is 0.0 and the 5th would be 0.1; P(at most 5) = 95.3% and P(at most 6) = 98.9%,
    # so the 97.5th percentile is 0.6 and the 95th would be 0.5.
    letters = [tally([U])] * 3 + [tally([S])] * 7
    assert cluster_interval(letters) == (0.0, 0.6)


def test_the_percentile_indices() -> None:
    from job_radar.letters.rate import _percentiles

    assert _percentiles([float(i) for i in range(10_000)]) == (250.0, 9749.0)
    assert _percentiles([float(i) for i in range(40)]) == (1.0, 38.0)
    assert _percentiles([]) is None


def test_an_interval_ending_at_zero_is_not_shown_lower() -> None:
    # The first model is never worse and better in some resamples: the interval is [-1, 0], which does not
    # exclude 0, so the cheaper model wins.
    a = [tally([S]), tally([S])]
    b = [tally([U]), tally([S])]
    choice = choose_model(("luna", "sol"), a, b, cost_a=0.05, cost_b=0.001)
    assert choice.interval == (-1.0, 0.0) and choice.chosen == "sol"


def test_identical_letters_give_a_point_interval() -> None:
    letters = [tally([S, U, N])] * 5
    assert cluster_interval(letters) == (0.5, 0.5)


def test_a_resample_with_no_claim_is_left_out_not_counted_as_zero() -> None:
    letters = [tally([U]), tally([N])]
    # Resamples: (U, U) 1.0, (U, N) 1.0, (N, N) no rate. Counting the last as 0 would pull the low end to 0.
    assert cluster_interval(letters) == (1.0, 1.0)
    assert cluster_interval([tally([N])]) is None
    assert cluster_interval([]) is None


def test_the_interval_is_seeded_and_holds_the_estimate() -> None:
    letters = [tally(x) for x in ([S, S, U], [S, P, N], [S, S, S, S], [C, S], [U, U, S, N], [S, N])]
    first = cluster_interval(letters, samples=2000, seed=3)
    assert first == cluster_interval(letters, samples=2000, seed=3)
    assert first is not None
    rate = pooled_rate(letters)
    assert rate is not None and first[0] <= rate <= first[1]
    assert first[0] < first[1]


def test_the_paired_interval_keeps_a_vacancy_s_two_letters_together() -> None:
    a = [tally([U, S]), tally([S, S])]
    b = [tally([U, S]), tally([S, S])]
    assert paired_interval(a, b) == (0.0, 0.0)
    # Swapping b's letters would give a nonzero spread if pairs were broken; kept together, every resample
    # of identical pairs differs by exactly 0.
    with pytest.raises(ValueError, match="same vacancies"):
        paired_interval(a, b[:1])
    assert paired_interval([], []) is None


def test_the_model_rule_takes_the_lower_final_rate_when_it_is_shown() -> None:
    bad = [tally([U, U, S])] * 10
    good = [tally([S, S, S])] * 10
    choice = choose_model(("luna", "sol"), bad, good, cost_a=0.001, cost_b=0.05)
    assert choice.chosen == "sol" and choice.reason == "lower final rate"
    assert choice.interval is not None and choice.interval[0] > 0
    choice = choose_model(("luna", "sol"), good, bad, cost_a=0.05, cost_b=0.001)
    assert choice.chosen == "luna" and choice.interval is not None and choice.interval[1] < 0


def test_without_a_shown_difference_the_cheaper_model_wins_and_a_tie_goes_to_the_first() -> None:
    a = [tally([U, S]), tally([S, S]), tally([S, U])]
    b = [tally([S, U]), tally([U, S]), tally([S, S])]
    assert choose_model(("luna", "sol"), a, b, cost_a=0.002, cost_b=0.04).chosen == "luna"
    assert choose_model(("luna", "sol"), a, b, cost_a=0.04, cost_b=0.002).chosen == "sol"
    tie = choose_model(("luna", "sol"), a, b, cost_a=0.01, cost_b=0.01)
    assert tie.chosen == "luna" and tie.reason == "rates not shown different; cheaper"


def test_nearest_rank_quantiles() -> None:
    values = [float(x) for x in range(1, 21)]
    assert nearest_rank(values, 0.5) == 10.0
    assert nearest_rank(values, 0.95) == 19.0
    assert nearest_rank([7.0], 0.95) == 7.0
    assert nearest_rank([], 0.5) is None
