"""The fit gate (docs/specs/week-3.md, PR 18b) against real Postgres, driven through the engine with fake
steps in the real chain's order (rules, decision, extract, fit): what reaches the bot, what waits and why,
the stored `gated` mark, the constraints, the shortcut that keeps a pass cheap."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar import worker
from job_radar.config import Settings
from job_radar.notify import enqueue as enqueue_module
from job_radar.notify.enqueue import (
    FIT_SAMPLE_P,
    FIT_SAMPLE_SALT,
    SAMPLE_P,
    fit_sample_draw,
    gated_kind,
    sample_draw,
)
from job_radar.notify.render import render_summary
from job_radar.steps.engine import Engine
from tests.notify_fakes import (
    FakeClock,
    FakeDecisionStep,
    FakeExtractStep,
    FakeFitStep,
    FakeRulesStep,
    FakeTelegram,
    decision_by_prefix,
)
from tests.test_notify_enqueue import enqueue, fit_runs, locations, rows, settle
from tests.test_notify_sender import DAY, check, sender
from tests.test_steps_engine import T0, fetch, make_steps

IDS = range(1, 80)


def pick(pred: Callable[[int], bool], used: set[int]) -> int:
    """The first vacancy id with the given draws, not used yet."""
    vid = next(i for i in IDS if i not in used and pred(i))
    used.add(vid)
    return vid


def in_fit_sample(i: int) -> bool:
    return fit_sample_draw(i) < FIT_SAMPLE_P


def in_sample(i: int) -> bool:
    return sample_draw(i) < SAMPLE_P


def gate_chain(fit: FakeFitStep | None = None, *, extract_fails: frozenset[str] = frozenset()) -> list[Any]:
    return [
        FakeRulesStep(),
        FakeDecisionStep(decision_by_prefix),
        FakeExtractStep(fail_on=extract_fails),
        fit or FakeFitStep(),
    ]


async def gate(db: AsyncEngine, steps: Engine, *, now: datetime | None = None) -> Any:
    return await enqueue(db, steps, now=now, fit_gate=True)


async def vacancy_rows(db: AsyncEngine) -> list[Any]:
    return [r for r in await rows(db) if r.kind != "summary"]


def later() -> datetime:
    """Past the hour after the eligibility decisions (their `finished_at` is the database's now())."""
    return datetime.now(UTC) + timedelta(hours=2)


# -- the policy, cell by cell --------------------------------------------------------------------------------


def test_the_policy_table_cell_by_cell_with_both_boundaries_of_each_draw() -> None:
    below_s, at_s = SAMPLE_P - 1e-9, SAMPLE_P
    below_f, at_f = FIT_SAMPLE_P - 1e-9, FIT_SAMPLE_P
    for decision in ("yes", "unclear"):
        for fit in ("high", "unclear"):
            for fit_draw in (0.0, below_f, at_f, 0.99):
                assert gated_kind(decision, 0.5, fit, fit_draw) == "filtered"
        assert gated_kind(decision, 0.5, "low", below_f) == "fit_sample"
        assert gated_kind(decision, 0.5, "low", at_f) is None
    for fit in ("high", "unclear"):
        assert gated_kind("no", below_s, fit, 0.5) == "sample"
        assert gated_kind("no", at_s, fit, 0.5) is None
    for draw in (0.0, below_s, at_s):
        for fit_draw in (0.0, below_f, at_f):
            assert gated_kind("no", draw, "low", fit_draw) is None  # a fit-low `no` is never sent


def test_the_fit_sample_draw_is_its_own() -> None:
    draws = [fit_sample_draw(i) for i in range(1, 20001)]
    assert FIT_SAMPLE_SALT == "fit-sample-v1"
    assert abs(sum(d < FIT_SAMPLE_P for d in draws) / len(draws) - FIT_SAMPLE_P) < 0.01
    # Independent of the eligibility sample: the share inside it is the same as outside.
    inside = [fit_sample_draw(i) < FIT_SAMPLE_P for i in range(1, 20001) if sample_draw(i) < SAMPLE_P]
    assert abs(sum(inside) / len(inside) - FIT_SAMPLE_P) < 0.02


# -- what reaches the bot ------------------------------------------------------------------------------------


def test_gated_rows_follow_the_table_and_store_the_mark(db_url: str) -> None:
    used: set[int] = set()
    yes_high = pick(lambda i: True, used)
    unclear_unclear = pick(lambda i: True, used)
    yes_low_sampled = pick(in_fit_sample, used)
    yes_low_unsampled = pick(lambda i: not in_fit_sample(i), used)
    no_high_sampled = pick(in_sample, used)
    no_low_sampled = pick(lambda i: in_sample(i) and in_fit_sample(i), used)
    no_high_unsampled = pick(lambda i: not in_sample(i), used)
    where = {
        yes_high: "yes a fit:high",
        unclear_unclear: "Remote fit:unclear",
        yes_low_sampled: "yes b",
        yes_low_unsampled: "yes c",
        no_high_sampled: "no d fit:high",
        no_low_sampled: "no e",
        no_high_unsampled: "no f fit:high",
    }

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(max(where), where, default="no z"))
        await settle(steps)
        result = await gate(db, steps)
        got = {r.vacancy_id: r for r in await rows(db)}
        assert {v: (r.kind, r.fit_label) for v, r in got.items()} == {
            yes_high: ("filtered", "high"),
            unclear_unclear: ("filtered", "unclear"),
            yes_low_sampled: ("fit_sample", "low"),
            no_high_sampled: ("sample", "high"),
        }
        assert result.enqueued == {"filtered": 2, "fit_sample": 1, "sample": 1}
        for vid, r in got.items():
            [run] = await fit_runs(db, vid)
            assert r.gated and r.fit_run_id == run.id
            assert (r.fit_sample_p, r.fit_sample_salt) == (FIT_SAMPLE_P, FIT_SAMPLE_SALT)
            assert r.fit_sample_draw == fit_sample_draw(vid)
            assert (r.sample_p, r.sample_draw) == (SAMPLE_P, sample_draw(vid))  # recall's p stays one value
            assert r.snapshot["fit"]["label"] == r.fit_label
        assert sum(result.undecided.values()) == 0
        assert (await gate(db, steps)).enqueued == {}

    check(db_url, scenario)


def test_the_gate_off_keeps_the_policy_before_it_and_writes_rows_not_gated(db_url: str) -> None:
    used: set[int] = set()
    yes_low = pick(lambda i: not in_fit_sample(i), used)
    no_low = pick(in_sample, used)
    where = {yes_low: "yes a", no_low: "no b"}

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(max(where), where, default="no z"))
        await settle(steps)
        await enqueue(db, steps, fit_gate=False)
        got = {r.vacancy_id: r for r in await rows(db)}
        assert {v: (r.kind, r.fit_label) for v, r in got.items() if v in where} == {
            yes_low: ("filtered", "low"),
            no_low: ("sample", "low"),
        }
        for r in got.values():
            assert not r.gated
            assert (r.fit_sample_p, r.fit_sample_salt, r.fit_sample_draw) == (None, None, None)

    check(db_url, scenario)


def test_the_gate_switched_on_off_on_marks_each_row_by_the_pass_that_wrote_it(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, [locations(1, {1: "yes a fit:high"})[0]])
        await settle(steps)
        await gate(db, steps)
        two = locations(2, {1: "yes a fit:high", 2: "yes b fit:high"})
        await fetch(db, T0 + timedelta(hours=1), two, complete=False)
        await settle(steps)
        await enqueue(db, steps, fit_gate=False)
        three = locations(3, {1: "yes a fit:high", 2: "yes b fit:high", 3: "yes c fit:high"})
        await fetch(db, T0 + timedelta(hours=2), three)
        await settle(steps)
        await gate(db, steps)
        assert [(r.vacancy_id, r.gated) for r in await rows(db)] == [(1, True), (2, False), (3, True)]

    check(db_url, scenario)


def test_two_passes_at_once_insert_one_row(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(3, {1: "yes a fit:high", 2: "Remote fit:unclear", 3: "yes c fit:high"}))
        await settle(steps)
        first, second = await asyncio.gather(gate(db, steps), gate(db, steps))
        assert sum(first.enqueued.values()) + sum(second.enqueued.values()) == 3
        assert sorted(r.vacancy_id for r in await rows(db)) == [1, 2, 3]

    check(db_url, scenario)


def test_a_profile_change_that_turns_an_unsent_low_high_sends_it(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: not in_fit_sample(i), used)
    verdicts = {"p1": "low", "p2": "high"}
    fit = FakeFitStep(lambda location: verdicts[fit.profile])

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(vid, {vid: "yes a"}, default="no z"))
        await settle(steps)
        await gate(db, steps)
        assert [r for r in await rows(db) if r.vacancy_id == vid] == []
        fit.profile = "p2"
        await settle(steps)
        await gate(db, steps)
        [row] = [r for r in await rows(db) if r.vacancy_id == vid]
        assert (row.kind, row.fit_label, row.snapshot["fit"]["profile_sha"]) == ("filtered", "high", "p2")

    check(db_url, scenario)


# -- what waits, and why -------------------------------------------------------------------------------------


def test_a_shown_vacancy_waits_for_its_current_fit_and_a_stale_one_does_not_count(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep()
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(1, {1: "yes a fit:high"}))
        await settle(steps)
        fit.profile = "p2"  # the done `high` judged the old profile
        await steps.reconcile()
        young = await gate(db, steps)
        assert await vacancy_rows(db) == [] and young.undecided["fit_held"] == 0  # young: it just waits
        held = await gate(db, steps, now=later())
        assert (
            await vacancy_rows(db) == [] and held.undecided["fit_held"] == 1
        )  # clock: eligibility finished_at
        await settle(steps)
        await gate(db, steps)
        [row] = await vacancy_rows(db)
        assert (row.kind, row.snapshot["fit"]["profile_sha"]) == ("filtered", "p2")

    check(db_url, scenario)


def test_failed_fit_failed_extract_and_held_fit_are_counted(db_url: str) -> None:
    where = {1: "yes a fit:high", 2: "yes b fit:high", 3: "yes c fit:high"}

    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep(fail_on=frozenset({where[1]}), no_input=frozenset({where[3]}))
        steps = make_steps(db, gate_chain(fit, extract_fails=frozenset({where[2]})))
        await fetch(db, T0, locations(3, where))
        await settle(steps)
        young = await gate(db, steps)
        assert (young.undecided["fit_failed"], young.undecided["extract_failed"]) == (1, 1)
        assert young.undecided["fit_held"] == 0  # failures count at once, holds after an hour
        assert young.summary_enqueued
        old = await gate(db, steps, now=later())
        assert {k: old.undecided[k] for k in ("fit_failed", "extract_failed", "fit_held")} == {
            "fit_failed": 1,
            "extract_failed": 1,
            "fit_held": 1,
        }
        assert await vacancy_rows(db) == []

    check(db_url, scenario)


def test_an_unsampled_no_never_waits_for_fit_and_gets_no_cause(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: not in_sample(i), used)

    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep(no_input=frozenset({"no a fit:high"}))
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(vid, {vid: "no a fit:high"}, default="yes z fit:high"))
        await settle(steps)
        result = await gate(db, steps, now=later())
        assert sum(result.undecided.values()) == 0
        assert all(r.vacancy_id != vid for r in await rows(db))

    check(db_url, scenario)


def test_a_stale_low_with_a_pending_or_failed_rerun_is_held_or_failed(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: not in_fit_sample(i), used)  # a low outside the sample: settled by the shortcut

    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep()
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(vid, {vid: "yes a"}, default="no z"))
        await settle(steps)
        assert (await gate(db, steps, now=later())).undecided["fit_held"] == 0  # settled low
        fit.profile = "p2"
        await steps.reconcile()  # the re-run is pending: the latest run is no longer the done `low`
        assert (await gate(db, steps, now=later())).undecided["fit_held"] == 1
        fit.fail_on = frozenset({"yes a"})
        await settle(steps)
        assert [r.status for r in await fit_runs(db, vid)] == ["done", "failed"]
        result = await gate(db, steps, now=later())
        assert (result.undecided["fit_failed"], result.undecided["fit_held"]) == (1, 0)

    check(db_url, scenario)


def test_no_fit_step_sends_nothing_and_says_so(db_url: str) -> None:
    used: set[int] = set()
    sampled_no = pick(in_sample, used)
    unsampled_no = pick(lambda i: not in_sample(i), used)
    yes = pick(lambda i: True, used)
    where = {sampled_no: "no a", unsampled_no: "no b", yes: "yes c"}

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain()[:3])  # the profile is missing: build_chain leaves fit out
        await fetch(db, T0, locations(max(where), where, default="no z"))
        await settle(steps)
        result = await gate(db, steps, now=later())
        shown = sum(v == yes or in_sample(v) for v in range(1, max(where) + 1))  # every other id is `no z`
        assert result.undecided["no_fit_step"] == shown >= 2
        assert sum(result.undecided.values()) == shown  # counted once, not also as held
        assert result.enqueued == {} and result.summary_enqueued
        assert [r.kind for r in await rows(db)] == ["summary"]
        text_ = render_summary(result.undecided, 1)
        assert f"no fit step: the profile is missing or empty, nothing is sent: {shown}" in text_
        assert "Mount PROFILE_FILE" in text_

    check(db_url, scenario)


# -- the cost of a pass --------------------------------------------------------------------------------------


def test_desired_inputs_calls_per_pass_are_bounded_by_shown_candidates(db_url: str) -> None:
    used: set[int] = set()
    yes_high = pick(lambda i: True, used)
    yes_low_out = pick(lambda i: not in_fit_sample(i), used)
    no_low_sampled_in = pick(lambda i: in_sample(i) and in_fit_sample(i), used)  # never sent, at any draw
    no_unsampled = pick(lambda i: not in_sample(i), used)
    where = {yes_high: "yes a fit:high", yes_low_out: "yes b", no_low_sampled_in: "no c"}
    where[no_unsampled] = "no d"
    n = max(where)

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(n, where, default="no z"))
        await settle(steps)
        calls: list[int] = []
        real = steps.desired_inputs

        async def counted(session: Any, vacancy: Any) -> Any:
            calls.append(vacancy.id)
            return await real(session, vacancy)

        steps.desired_inputs = counted  # type: ignore[method-assign]
        await gate(db, steps)
        # Only the `high` is computed; every fit-low is settled from its rows, sampled `no` included.
        assert calls == [yes_high]
        calls.clear()
        await gate(db, steps)
        assert calls == []  # the `high` has its row now

    check(db_url, scenario)


# -- the constraints -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "assignment",
    [
        "kind = 'fit_sample', fit_label = 'high'",  # a fit sample of a fitting vacancy
        "fit_label = 'low'",  # a gated `filtered` that does not fit
        "fit_sample_p = NULL",  # a gated row without its draw
        "kind = 'fit_sample', fit_label = 'low', fit_sample_draw = 0.5",  # outside the sample
        "gated = false",  # fit_sample_* on a row not gated
    ],
)
def test_the_constraints_reject_rows_the_gate_cannot_write(db_url: str, assignment: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(1, {1: "yes a fit:high"}))
        await settle(steps)
        await gate(db, steps)
        with pytest.raises(IntegrityError):
            async with db.begin() as conn:
                await conn.execute(text(f"UPDATE notifications SET {assignment}"))

    check(db_url, scenario)


def test_the_constraints_accept_a_low_filtered_row_not_gated(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(1, {1: "yes a"}))
        await settle(steps)
        await enqueue(db, steps, fit_gate=False)
        [row] = await rows(db)
        assert (row.kind, row.fit_label, row.gated) == ("filtered", "low", False)

    check(db_url, scenario)


# -- the setting ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("env", "gate_on"), [(None, True), ("false", False), ("true", True)])
def test_the_worker_passes_fit_gate_default_on(
    monkeypatch: pytest.MonkeyPatch, env: str | None, gate_on: bool
) -> None:

    if env is not None:
        monkeypatch.setenv("FIT_GATE", env)
    settings = Settings(_env_file=None, notify_since=T0)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    seen: dict[str, Any] = {}

    async def fake(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return enqueue_module.EnqueueResult()

    monkeypatch.setattr(enqueue_module, "enqueue_notifications", fake)
    asyncio.run(worker.enqueue_notifications({"sender": object(), "steps": None, "sessionmaker": None}))
    assert seen["fit_gate"] is gate_on


def test_compose_gives_the_worker_fit_gate_on_by_default() -> None:

    worker_env = yaml.safe_load(Path("compose.yml").read_text())["services"]["worker"]["environment"]
    assert worker_env["FIT_GATE"] == "${FIT_GATE:-true}"


# -- found in review (agent-log.md, PR 18b review) -----------------------------------------------------------


def test_the_sent_summary_names_the_fit_gate_causes(db_url: str) -> None:
    """The summary is rendered at send time: the gate's causes come from the last pass's stored counts."""

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain()[:3])  # no fit step
        await fetch(db, T0, locations(1, {1: "yes a"}))
        await settle(steps)
        await gate(db, steps)
        tg = FakeTelegram()
        await sender(db, tg, FakeClock(DAY)).run_pass()
        [summary] = tg.arrived
        assert summary.startswith("Daily summary: 1 vacancies are waiting for a decision.")
        assert "no fit step: the profile is missing or empty, nothing is sent: 1" in summary
        assert "Mount PROFILE_FILE" in summary

    check(db_url, scenario)


def test_a_reverted_profile_makes_the_older_verdict_current_again(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: not in_fit_sample(i), used)  # a `low` here would be settled by the shortcut
    verdicts = {"p1": "high", "p2": "low"}
    fit = FakeFitStep(lambda location: verdicts[fit.profile])

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(vid, {vid: "yes a"}, default="no z"))
        await settle(steps)
        fit.profile = "p2"
        await settle(steps)  # a newer done `low`
        fit.profile = "p1"  # reverted: the p1 run is current again, no new run is created
        await settle(steps)
        assert [r.result["fit"] for r in await fit_runs(db, vid)] == ["high", "low"]
        await gate(db, steps)
        [row] = await vacancy_rows(db)
        assert (row.kind, row.fit_label) == ("filtered", "high")

    check(db_url, scenario)


def test_a_vacancy_shown_by_its_current_yes_after_a_stale_sampled_no_gets_its_fit_sample(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: in_sample(i) and in_fit_sample(i), used)

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain())
        await fetch(db, T0, locations(vid, {vid: "no a"}, default="no z"))
        await settle(steps)
        await gate(db, steps)  # a sampled `no` with fit low: never sent
        await fetch(db, T0 + timedelta(hours=1), locations(vid, {vid: "yes a"}, default="no z"))
        await settle(steps)  # two shown runs now: the stale `no` and the current `yes`, fit still low
        await gate(db, steps)
        [row] = await vacancy_rows(db)
        assert (row.kind, row.decision, row.fit_label) == ("fit_sample", "yes", "low")

    check(db_url, scenario)


def test_a_done_fit_without_a_valid_label_is_counted_failed(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain(FakeFitStep(lambda location: "great")))
        await fetch(db, T0, locations(1, {1: "yes a"}))
        await settle(steps)
        result = await gate(db, steps)
        assert result.undecided["fit_failed"] == 1 and await vacancy_rows(db) == []

    check(db_url, scenario)


@pytest.mark.parametrize(("minutes", "held"), [(59, 0), (61, 1)])
def test_the_held_clock_starts_when_the_eligibility_run_finished(
    db_url: str, minutes: int, held: int
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, gate_chain(FakeFitStep(no_input=frozenset({"yes a"}))))
        await fetch(db, T0, locations(1, {1: "yes a"}))
        await settle(steps)
        async with db.begin() as conn:  # created long before it finished: the clock is finished_at
            finished = await conn.scalar(
                text(
                    "UPDATE step_runs SET created_at = finished_at - interval '3 hours'"
                    " WHERE step = 'eligibility_llm' RETURNING finished_at"
                )
            )
        result = await gate(db, steps, now=finished + timedelta(minutes=minutes))
        assert result.undecided["fit_held"] == held

    check(db_url, scenario)


def test_a_superseded_rerun_does_not_hide_the_settled_low(db_url: str) -> None:
    used: set[int] = set()
    vid = pick(lambda i: not in_fit_sample(i), used)

    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep()
        steps = make_steps(db, gate_chain(fit))
        await fetch(db, T0, locations(vid, {vid: "yes a"}, default="no z"))
        await settle(steps)
        fit.profile = "p2"
        await steps.reconcile()  # a pending re-run ...
        fit.profile = "p1"
        await steps.reconcile()  # ... superseded by the revert: skipped
        assert [r.status for r in await fit_runs(db, vid)] == ["done", "skipped"]
        calls: list[int] = []
        real = steps.desired_inputs

        async def counted(session: Any, vacancy: Any) -> Any:
            calls.append(vacancy.id)
            return await real(session, vacancy)

        steps.desired_inputs = counted  # type: ignore[method-assign]
        await gate(db, steps)
        assert vid not in calls

    check(db_url, scenario)
