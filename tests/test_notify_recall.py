"""The recall report (spec PR 10, "Recall report" and its Verify list): the statistics against published
values and hand computation, a coverage simulation, and the report on real Postgres."""

import asyncio
import json
import random
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar import cli
from job_radar.config import Settings
from job_radar.db import make_sessionmaker
from job_radar.notify import recall as recall_module
from job_radar.notify.recall import RecallError, build_report, estimate, fn_bound_k0, garwood, report_lines
from tests.test_notify_sender import CHAT, check, seed
from tests.test_steps_engine import T0, posting

# Garwood (1936) exact 95% limits for a Poisson count, as tabulated (e.g. Ulm 1990):
# k -> (lower, upper).
PUBLISHED = {
    0: (0.0, 3.689),
    1: (0.0253, 5.572),
    2: (0.2422, 7.225),
    5: (1.623, 11.668),
    10: (4.795, 18.390),
    30: (20.241, 42.827),
}


@pytest.mark.parametrize("k", sorted(PUBLISHED))
def test_garwood_limits_match_the_published_table(k: int) -> None:
    lower, upper = garwood(k)
    assert lower == pytest.approx(PUBLISHED[k][0], abs=0.002)
    assert upper == pytest.approx(PUBLISHED[k][1], abs=0.002)


# The chi-square relation, computed independently with scipy (review, PR 10b): lower = chi2.ppf(a/2, 2k)/2,
# upper = chi2.ppf(1 - a/2, 2k + 2)/2. Tight enough to catch a wrong alpha, scale or bisection tolerance.
CHI_SQUARE = {
    5: (1.62348639, 11.66833208),
    30: (20.2408740, 42.8268654),
    200: (173.240882681, 229.721981665),
    1000: (938.97301841, 1063.95213602),
}


@pytest.mark.parametrize("k", sorted(CHI_SQUARE))
def test_garwood_limits_match_the_chi_square_relation_to_1e6(k: int) -> None:
    lower, upper = garwood(k)
    assert lower == pytest.approx(CHI_SQUARE[k][0], abs=1e-6)
    assert upper == pytest.approx(CHI_SQUARE[k][1], abs=1e-6)


@pytest.mark.parametrize("p", [0.0, 1.0, -0.1, 1.5])
def test_the_sample_rate_must_be_a_rate(p: float) -> None:
    with pytest.raises(ValueError, match="sample rate"):
        estimate(5, 1, p)


def test_no_apply_through_the_filter_reads_as_such() -> None:
    line = recall_module._describe(estimate(0, 7, 0.3))
    assert line.startswith("0%: no vacancy you applied to passed the filter") and "interval" not in line


def test_the_k0_bound_is_the_exact_binomial_one() -> None:
    bound = fn_bound_k0(0.3)
    assert bound == pytest.approx(8.40, abs=0.01)  # the spec's number, tighter than Garwood's 3.689 / 0.3
    assert (1 - 0.3) ** bound == pytest.approx(0.05)


def test_an_estimate_computed_by_hand() -> None:
    # TP = 20, k = 6 at p = 0.3: FN-hat = 20, recall 0.5; Garwood(6) = (2.202, 13.060) scaled by 1 / 0.3.
    e = estimate(20, 6, 0.3)
    assert e.fn_hat == pytest.approx(20.0)
    assert e.point == pytest.approx(0.5)
    assert e.lower == pytest.approx(20 / (20 + 13.060 / 0.3), abs=0.001)
    assert e.upper == pytest.approx(20 / (20 + 2.202 / 0.3), abs=0.001)


def test_fewer_than_five_sampled_positives_give_bounds_only() -> None:
    e = estimate(20, 4, 0.3)
    assert e.point is None and e.lower is not None and e.upper is not None
    assert e.lower < 20 / (20 + 4 / 0.3) < e.upper


def test_k0_gives_a_one_sided_lower_bound() -> None:
    e = estimate(20, 0, 0.3)
    assert e.one_sided and e.point is None
    assert e.lower == pytest.approx(20 / (20 + 8.40), abs=0.001)


def test_nothing_to_estimate_without_any_apply() -> None:
    e = estimate(0, 0, 0.3)
    assert e.lower is None and e.upper is None


@pytest.mark.parametrize("true_recall", [0.5, 0.8, 0.95])
def test_the_interval_covers_the_true_recall_in_at_least_93_percent_of_draws(true_recall: float) -> None:
    """1 000 windows of 60 vacancies the owner would apply to: the filter passes each with the true recall,
    the sample shows each rejected one with p = 0.3. The interval (one-sided at k = 0) must cover the
    window's recall in >= 93% of them (Garwood is conservative: nominal 95%)."""
    rng = random.Random(f"recall-{true_recall}")
    covered = 0
    for _ in range(1000):
        tp = sum(rng.random() < true_recall for _ in range(60))
        fn = 60 - tp
        k = sum(rng.random() < 0.3 for _ in range(fn))
        actual = tp / (tp + fn)
        e = estimate(tp, k, 0.3)
        assert e.lower is not None and e.upper is not None
        covered += e.lower <= actual <= e.upper
    assert covered >= 930


# -- the report on real Postgres -----------------------------------------------------------------------------


async def outcome(db: AsyncEngine, nid: int, status: str, *taps: str) -> None:
    """Give notification `nid` its status and, if it was delivered, a send and the owner's taps."""
    async with db.begin() as conn:
        await conn.execute(
            text("UPDATE notifications SET status = :s WHERE id = :n"), {"s": status, "n": nid}
        )
        if status != "sent":
            return
        send = await conn.scalar(
            text(
                "INSERT INTO notification_sends"
                " (notification_id, status, started_at, chat_id, message_id, text)"
                " VALUES (:n, 'delivered', :at, :chat, :n, 'x') RETURNING id"
            ),
            {"n": nid, "at": T0, "chat": CHAT},
        )
        for action in taps:
            await conn.execute(
                text(
                    "INSERT INTO decision_events (notification_id, send_id, action, update_id, at)"
                    " VALUES (:n, :s, :a, nextval('decision_events_id_seq') + 1000000, :at)"
                ),
                {"n": nid, "s": send, "a": action, "at": T0},
            )


async def window(db: AsyncEngine) -> None:
    """10 filtered and 8 sampled notifications, every status and answer the report must sort."""
    await seed(db, [posting(f"f{i}", "Belgrade") for i in range(10)], kind="filtered")
    await seed(
        db, [posting(f"s{i}", "Belgrade") for i in range(8)], kind="sample", at=T0 + timedelta(seconds=1)
    )
    plan: list[tuple[str, tuple[str, ...]]] = [
        # filtered 1-10: TP = 6 (one corrected to skip later: the first decision counts)
        *[("sent", ("apply",))] * 5,
        ("sent", ("apply", "skip")),
        ("sent", ("skip",)),
        ("sent", ("skip",)),  # with the correction above, first and current decisions differ in TP (6 vs 5)
        ("sent", ()),  # unanswered
        ("cancelled_closed", ()),
        # sample 11-18: k = 5
        *[("sent", ("apply",))] * 5,
        ("sent", ("skip",)),
        ("unknown", ()),
        ("sent", ("why",)),  # a why is not an answer
    ]
    for nid, (status, taps) in enumerate(plan, 1):
        await outcome(db, nid, status, *taps)
    async with db.begin() as conn:  # a summary in the window: no sample rate, never counted
        await conn.execute(
            text(
                "INSERT INTO notifications (kind, summary_date, enqueued_at, status)"
                " VALUES ('summary', '2026-12-07', :at, 'sent')"
            ),
            {"at": T0},
        )


def test_the_report_against_a_hand_computed_window(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await window(db)
        async with make_sessionmaker(db)() as session:
            r = await build_report(session, since=T0 - timedelta(days=1))
        assert dict(r.counts["filtered"]) == {"sent": 9, "cancelled_closed": 1}
        assert dict(r.counts["sample"]) == {"sent": 7, "unknown": 1}
        assert (r.answered["filtered"], r.applied["filtered"], r.unanswered["filtered"]) == (8, 6, 1)
        assert (r.answered["sample"], r.applied["sample"], r.unanswered["sample"]) == (6, 5, 1)
        assert r.result is not None and r.worst is not None
        # By hand: FN-hat = 5 / 0.3 = 16.67, recall = 6 / 22.67 = 0.265; worst case k = 6: 6 / 26 = 0.231.
        assert r.result.point == pytest.approx(6 / (6 + 5 / 0.3))
        assert r.worst.point == pytest.approx(6 / (6 + 6 / 0.3))
        lines = report_lines(r)
        assert "  filtered: 10 (sent 9, cancelled_closed 1); closed before sending 1 of 10 (10%)" in lines
        assert "Filtered, answered 8: apply (TP) 6" in lines
        assert "Sample (p = 0.30), answered 6: apply (k) 5, FN estimate 16.7" in lines
        assert any(line.startswith("Recall: recall 26%, 95% interval") for line in lines)
        assert any(
            line.startswith("Worst case (unanswered: sample as apply, filtered as skip): recall 23%")
            for line in lines
        )

    check(db_url, scenario)


def test_no_answered_sample_gives_no_estimate(db_url: str) -> None:
    """k = 0 bounds assume the sample was answered; with nothing answered there is no evidence at all."""

    async def scenario(db: AsyncEngine) -> None:
        await seed(db, [posting(f"f{i}", "Belgrade") for i in range(3)], kind="filtered")
        await seed(
            db, [posting(f"s{i}", "Belgrade") for i in range(2)], kind="sample", at=T0 + timedelta(seconds=1)
        )
        for nid in (1, 2, 3):
            await outcome(db, nid, "sent", "apply")
        for nid in (4, 5):
            await outcome(db, nid, "sent")
        async with make_sessionmaker(db)() as session:
            r = await build_report(session, since=T0 - timedelta(days=1))
        assert r.result is None and r.worst is None
        assert (
            report_lines(r)[-1]
            == "Recall: no notification from the sample has been answered yet: no estimate"
        )

    check(db_url, scenario)


def test_notifications_before_the_window_are_left_out(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await window(db)
        async with make_sessionmaker(db)() as session:
            r = await build_report(session, since=T0 + timedelta(seconds=1))
        assert sum(r.counts["filtered"].values()) == 0 and sum(r.counts["sample"].values()) == 8
        assert r.result is not None and r.result.tp == 0

    check(db_url, scenario)


def test_a_window_in_which_p_changed_is_refused(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await window(db)
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE notifications SET sample_p = 0.2, sample_draw = 0.1 WHERE id = 18")
            )
        async with make_sessionmaker(db)() as session:
            with pytest.raises(RecallError, match="changed"):
                await build_report(session, since=T0 - timedelta(days=1))

    check(db_url, scenario)


def test_vacancies_without_a_decision_are_counted_beside_not_in(db_url: str) -> None:
    """As the last enqueue pass stored them, the fit gate's causes included (spec PR 18b)."""

    async def scenario(db: AsyncEngine) -> None:
        await window(db)
        stored = {"llm_failed": 1, "held_pending": 0, "fit_held": 2, "no_fit_step": 0}
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE sender_state SET undecided = CAST(:u AS jsonb) WHERE id = 1"),
                {"u": json.dumps(stored)},
            )
        async with make_sessionmaker(db)() as session:
            r = await build_report(session, since=T0 - timedelta(days=1))
        assert r.undecided == 3
        assert "vacancies without a decision now (not windowed): 3;" in report_lines(r)[4]
        assert r.result is not None and (r.result.tp, r.result.k) == (6, 5)

    check(db_url, scenario)


def test_the_cli_prints_the_report_and_refuses_a_changed_p(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(_env_file=None, database_url=db_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    args = cli._parser().parse_args(["report", "recall", "--since", "2000-01-01"])

    async def scenario(db: AsyncEngine) -> None:
        await window(db)

    check(db_url, scenario)
    assert asyncio.run(cli._run(args)) == 0
    out = capsys.readouterr().out
    assert (
        out.startswith("Notifications enqueued since 2000-01-01 00:00 CET:") and "Recall: recall 26%" in out
    )

    async def change_p(db: AsyncEngine) -> None:
        await window(db)
        async with db.begin() as conn:
            await conn.execute(text("UPDATE notifications SET sample_p = 0.2 WHERE id = 18"))

    check(db_url, change_p)
    assert asyncio.run(cli._run(args)) == 2
    assert "changed" in capsys.readouterr().err


# -- the fit gate (docs/specs/week-3.md, PR 18b) -------------------------------------------------------------


async def make_gated(db: AsyncEngine, where: str, *, kind: str | None = None, label: str = "high") -> None:
    """Turn rows into what the gate writes: a done fit run, the mark, the fit sample's draw."""
    async with db.begin() as conn:
        ids = list(
            (await conn.execute(text(f"SELECT id, vacancy_id FROM notifications WHERE {where}"))).all()
        )
        for nid, vid in ids:
            run = await conn.scalar(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result)"
                    " VALUES (:v, 'fit', 'f', 'done', CAST(:r AS jsonb)) RETURNING id"
                ),
                {"v": vid, "r": json.dumps({"fit": label})},
            )
            await conn.execute(
                text(
                    "UPDATE notifications SET kind = COALESCE(:k, kind), gated = true, fit_run_id = :f,"
                    " fit_label = :l, fit_sample_p = 0.1, fit_sample_salt = 'fit-sample-v1',"
                    " fit_sample_draw = 0.05 WHERE id = :n"
                ),
                {"k": kind, "f": run, "l": label, "n": nid},
            )


def test_a_gated_window_with_all_three_kinds_keeps_the_fit_sample_out_of_the_estimate(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await window(db)
        await make_gated(db, "kind != 'summary'")
        await seed(db, [posting(f"q{i}", "Belgrade") for i in range(3)], at=T0 + timedelta(seconds=2))
        await make_gated(db, "id > 19", kind="fit_sample", label="low")  # ids 20-22: after the summary
        await outcome(db, 20, "sent", "apply")
        await outcome(db, 21, "sent")
        await outcome(db, 22, "cancelled_closed")
        async with make_sessionmaker(db)() as session:
            r = await build_report(session, since=T0 - timedelta(days=1))
        assert dict(r.counts["fit_sample"]) == {"sent": 2, "cancelled_closed": 1}
        assert r.result is not None and (r.result.tp, r.result.k) == (6, 5)  # as without them
        assert (r.answered["fit_sample"], r.unanswered["fit_sample"], r.applied["fit_sample"]) == (0, 0, 0)
        lines = report_lines(r)
        assert "  fit_sample: 3 (sent 2, cancelled_closed 1); closed before sending 1 of 3 (33%)" in lines
        assert lines[4].startswith("Not in the estimate: 2 not sent;") and lines[4].endswith(
            "fit sample 3 (see report fit)"
        )

    check(db_url, scenario)


def test_a_window_mixing_gated_and_ungated_rows_is_refused_with_a_since_that_works(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(_env_file=None, database_url=db_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def scenario(db: AsyncEngine) -> None:
        await window(db)  # before the gate: 2026-11-01 (Belgrade)
        midnight = datetime(2026, 11, 2, tzinfo=recall_module.BELGRADE)  # the last ungated row, on --until
        await seed(db, [posting("m", "Belgrade")], at=midnight)
        await seed(db, [posting(f"g{i}", "Belgrade") for i in range(2)], at=T0 + timedelta(days=3))
        await make_gated(db, "id > 20")

    check(db_url, scenario)
    mixed = cli._parser().parse_args(["report", "recall", "--since", "2026-10-31"])
    assert asyncio.run(cli._run(mixed)) == 2
    err = capsys.readouterr().err
    assert "mixes notifications" in err and "--since 2026-11-03" in err  # the day after the LAST ungated row
    gated = cli._parser().parse_args(["report", "recall", "--since", "2026-11-03"])
    assert asyncio.run(cli._run(gated)) == 0
    assert "  filtered: 2 (queued 2)" in capsys.readouterr().out
    before = cli._parser().parse_args(["report", "recall", "--since", "2026-10-31", "--until", "2026-11-02"])
    assert asyncio.run(cli._run(before)) == 0
    out = capsys.readouterr().out
    assert out.startswith("Notifications enqueued since 2026-10-31 00:00 CET until 2026-11-02 00:00 CET:")
    assert "  filtered: 10 (sent 9, cancelled_closed 1)" in out and "Recall: recall 26%" in out  # not 11
