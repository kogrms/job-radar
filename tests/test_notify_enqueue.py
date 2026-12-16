"""The enqueue cron against real Postgres, driven through the engine with fake steps (spec PR 9, "Verify:
Enqueue"): which decisions become notifications, one row per vacancy ever, vacancies without a decision
counted by cause, the daily summary."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.config import Settings
from job_radar.db import make_sessionmaker
from job_radar.notify.enqueue import (
    FIT_CAUSES,
    SAMPLE_P,
    EnqueueResult,
    enqueue_notifications,
    kind_for,
    sample_draw,
)
from job_radar.steps.engine import Engine
from job_radar.steps.extract_step import in_shadow_sample
from job_radar.worker import enqueue_notifications as enqueue_cron
from job_radar.worker import notifications_off_reason, send_notifications
from tests.notify_fakes import (
    FakeClock,
    FakeDecisionStep,
    FakeFitStep,
    FakeRulesStep,
    FakeTelegram,
    decision_by_prefix,
)
from tests.test_notify_sender import CHAT, DAY, SINCE, check, sender, statuses
from tests.test_steps_engine import T0, fetch, make_steps, posting

SAMPLED = [i for i in range(1, 40) if sample_draw(i) < SAMPLE_P]
UNSAMPLED = [i for i in range(1, 40) if sample_draw(i) >= SAMPLE_P]


def chain(*, llm_fails: frozenset[str] = frozenset(), rules_fail: frozenset[str] = frozenset()) -> list[Any]:
    return [FakeRulesStep(fail_on=rules_fail), FakeDecisionStep(decision_by_prefix, fail_on=llm_fails)]


async def settle(steps: Engine) -> None:
    for _ in range(10):
        await steps.reconcile()
        if not await steps.drain():
            return
    raise AssertionError("the pipeline did not settle")


async def enqueue(
    db: AsyncEngine,
    steps: Engine,
    *,
    since: datetime = SINCE,
    now: datetime | None = None,
    fit_gate: bool = False,
) -> EnqueueResult:
    """One pass; gate off unless asked: most tests here pin the eligibility policy, which the gate keeps."""
    return await enqueue_notifications(
        make_sessionmaker(db), steps, since=since, now=now or datetime.now(UTC), fit_gate=fit_gate
    )


async def rows(db: AsyncEngine) -> list[Any]:
    async with db.connect() as conn:
        return list((await conn.execute(text("SELECT * FROM notifications ORDER BY id"))).all())


async def rows_of(db: AsyncEngine, vacancy_id: int) -> list[Any]:
    return [r for r in await rows(db) if r.vacancy_id == vacancy_id]


def locations(n: int, pick: dict[int, str], default: str = "no x") -> list[Any]:
    """Postings 1..n (vacancy ids follow), with the given locations by id."""
    return [posting(str(i), pick.get(i, default)) for i in range(1, n + 1)]


def test_shown_decisions_become_one_row_each(db_url: str) -> None:
    sampled_no, unsampled_no = SAMPLED[0], UNSAMPLED[0]
    yes_id, unclear_id = [i for i in range(1, 10) if i not in (sampled_no, unsampled_no)][:2]

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        pick = {sampled_no: "no a", unsampled_no: "no b", yes_id: "yes c", unclear_id: "Remote"}
        await fetch(db, T0, locations(max(pick), pick, default="no z"))
        await settle(steps)
        result = await enqueue(db, steps)
        got = {(r.vacancy_id, r.kind, r.decision) for r in await rows(db)}
        assert (yes_id, "filtered", "yes") in got
        assert (unclear_id, "filtered", "unclear") in got
        assert (sampled_no, "sample", "no") in got
        assert all(v != unsampled_no for v, _, _ in got)
        assert all(decision != "no" or kind == "sample" for _, kind, decision in got)
        assert sum(result.enqueued.values()) == len(got)
        r = next(r for r in await rows(db) if r.vacancy_id == yes_id)
        assert r.snapshot["llm"]["label"] == "yes" and r.snapshot["rules"]["label"] == "unclear"
        assert (r.sample_salt, r.sample_p) == ("notify-sample-v1", SAMPLE_P)

        again = await enqueue(db, steps)
        assert again.enqueued == {}

    check(db_url, scenario)


def test_one_row_per_vacancy_ever(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        decide = FakeDecisionStep(decision_by_prefix)
        steps = make_steps(db, [FakeRulesStep(), decide])
        await fetch(db, T0, [posting("1", "yes a")])
        await settle(steps)
        await enqueue(db, steps)
        first = await rows(db)

        decide.version = "t2"  # a version bump re-runs the decision
        await settle(steps)
        await fetch(db, T0 + timedelta(hours=1), [posting("1", "unclear now")], complete=False)  # a flip
        await settle(steps)
        await enqueue(db, steps)
        assert await rows(db) == first  # same row, same snapshot

    check(db_url, scenario)


def test_an_unsampled_no_that_flips_to_yes_is_enqueued_then(db_url: str) -> None:
    vid = UNSAMPLED[0]

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, locations(vid, {}))
        await settle(steps)
        await enqueue(db, steps)
        assert await rows_of(db, vid) == []
        await fetch(db, T0 + timedelta(hours=1), locations(vid, {vid: "yes now"}), complete=False)
        await settle(steps)
        await enqueue(db, steps)
        assert [(r.vacancy_id, r.kind) for r in await rows_of(db, vid)] == [(vid, "filtered")]

    check(db_url, scenario)


def test_a_stale_shown_decision_is_not_enqueued(db_url: str) -> None:
    vid = UNSAMPLED[0]

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, locations(vid, {vid: "yes then"}))
        await steps.reconcile()  # decided `yes` ...
        await settle(steps)
        await fetch(db, T0 + timedelta(hours=1), locations(vid, {vid: "no now"}), complete=False)
        await steps.reconcile()  # ... then the content changed; the new decision is not in yet
        await enqueue(db, steps)
        assert await rows_of(db, vid) == []
        await settle(steps)
        await enqueue(db, steps)
        assert await rows_of(db, vid) == []  # unsampled `no`

    check(db_url, scenario)


# The fit at enqueue (docs/specs/week-3.md, PR 18a): recorded, not used.


async def fit_runs(db: AsyncEngine, vacancy_id: int) -> list[Any]:
    async with db.connect() as conn:
        return list(
            (
                await conn.execute(
                    text("SELECT * FROM step_runs WHERE vacancy_id = :v AND step = 'fit' ORDER BY id"),
                    {"v": vacancy_id},
                )
            ).all()
        )


def test_the_fit_at_enqueue_is_recorded_and_changes_nothing_sent(db_url: str) -> None:
    sampled_no = SAMPLED[0]
    others = [i for i in range(1, 10) if i != sampled_no]
    pick = {
        others[0]: "yes a fit:high",
        others[1]: "yes b",  # low
        others[2]: "Remote fit:unclear",
        sampled_no: "no c",  # low, in the eligibility sample
    }

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, [*chain(), FakeFitStep()])
        await fetch(db, T0, locations(max(pick), pick, default="no z"))
        await settle(steps)
        await enqueue(db, steps)
        got = {r.vacancy_id: r for r in await rows(db)}
        # The policy is today's: every kind follows the decision alone, `low` included.
        assert {v: (r.kind, r.fit_label) for v, r in got.items()} == {
            others[0]: ("filtered", "high"),
            others[1]: ("filtered", "low"),
            others[2]: ("filtered", "unclear"),
            sampled_no: ("sample", "low"),
        }
        for vid, row in got.items():
            [run] = await fit_runs(db, vid)
            assert row.fit_run_id == run.id
            assert row.snapshot["fit"] == {
                "label": run.result["fit"],
                "role": run.result["role"],
                "reason": run.result["reason"],
                "evidence": run.result["evidence"],
                "profile_sha": run.result["profile_sha"],
                "prompt_version": run.prompt_version,
                "input_hash": run.input_hash,
            }

    check(db_url, scenario)


def test_a_stale_failed_or_absent_fit_is_not_recorded(db_url: str) -> None:
    stale, failed = UNSAMPLED[0], UNSAMPLED[1]
    pick = {stale: "yes a fit:high", failed: "yes b fit:high"}

    async def scenario(db: AsyncEngine) -> None:
        fit = FakeFitStep(fail_on=frozenset({pick[failed]}))
        steps = make_steps(db, [*chain(), fit])
        await fetch(db, T0, locations(max(pick), pick))
        await settle(steps)
        fit.profile = "p2"  # an edited profile: the done run judged the old one
        await steps.reconcile()
        await enqueue(db, steps)
        got = {r.vacancy_id: r for r in await rows(db)}
        assert [r.status for r in await fit_runs(db, stale)] == ["done", "pending"]
        assert [r.status for r in await fit_runs(db, failed)] == ["failed", "pending"]
        for vid in (stale, failed):
            assert (got[vid].kind, got[vid].fit_run_id, got[vid].fit_label) == ("filtered", None, None)
            assert "fit" not in got[vid].snapshot

    check(db_url, scenario)


def test_a_fit_without_input_or_with_a_malformed_label_is_not_recorded(db_url: str) -> None:
    """No input: in the real chain, `extract` is not done. A malformed label would fail the whole pass on
    the schema's constraints, so it counts as no fit and the vacancy is still enqueued."""
    no_input, malformed = UNSAMPLED[0], UNSAMPLED[1]
    pick = {no_input: "yes a", malformed: "yes b"}

    def judge(location: str) -> str:
        return "great" if location == pick[malformed] else "high"

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, [*chain(), FakeFitStep(judge, no_input=frozenset({pick[no_input]}))])
        await fetch(db, T0, locations(max(pick), pick))
        await settle(steps)
        assert await fit_runs(db, no_input) == []
        [bad] = await fit_runs(db, malformed)
        assert (bad.status, bad.result["fit"]) == ("done", "great")
        await enqueue(db, steps)
        got = {r.vacancy_id: r for r in await rows(db)}
        for vid in (no_input, malformed):
            assert (got[vid].kind, got[vid].fit_run_id, got[vid].fit_label) == ("filtered", None, None)
            assert "fit" not in got[vid].snapshot

    check(db_url, scenario)


def test_without_a_fit_step_nothing_is_recorded(db_url: str) -> None:
    vid = UNSAMPLED[0]

    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, locations(vid, {vid: "yes a fit:high"}))
        await settle(steps)
        await enqueue(db, steps)
        [row] = await rows_of(db, vid)
        assert (row.fit_run_id, row.fit_label) == (None, None) and "fit" not in row.snapshot

    check(db_url, scenario)


def test_the_schema_keeps_the_fit_label_and_run_together(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, [*chain(), FakeFitStep()])
        await fetch(db, T0, locations(1, {1: "yes a"}))
        await settle(steps)
        await enqueue(db, steps)
        assignments = ("fit_label = NULL", "fit_run_id = NULL", "fit_label = 'great'", "fit_run_id = -1")
        for assignment in assignments:
            with pytest.raises(IntegrityError):
                async with db.begin() as conn:
                    await conn.execute(text(f"UPDATE notifications SET {assignment}"))

    check(db_url, scenario)


def test_notify_since_and_backlog(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, [posting("old", "yes a")])
        await fetch(db, T0 + timedelta(hours=2), [posting("old", "yes a"), posting("new", "yes b")])
        await settle(steps)
        live = T0 + timedelta(hours=2)  # exactly when "new" was first seen: "at or after" includes it
        await enqueue(db, steps, since=live)
        assert [(r.vacancy_id, r.backlog) for r in await rows(db)] == [(2, False)]

        await enqueue(db, steps, since=T0 - timedelta(days=30))  # NOTIFY_SINCE lowered later
        got = {r.vacancy_id: r.backlog for r in await rows(db)}
        assert got == {2: False, 1: True}  # older vacancies come as backlog (live_since stays)
        async with db.connect() as conn:
            assert await conn.scalar(text("SELECT live_since FROM sender_state")) == live

    check(db_url, scenario)


def test_closed_before_any_send_then_reopened_is_requeued_and_sent_once(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, [posting("1", "yes a"), posting("2", "yes b")])
        await settle(steps)
        await enqueue(db, steps)
        await fetch(db, T0 + timedelta(hours=1), [posting("2", "yes b")])  # 1 closes
        tg, clock = FakeTelegram(), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["cancelled_closed", "sent"]

        await fetch(db, T0 + timedelta(hours=2), [posting("1", "yes a"), posting("2", "yes b")])  # reopens
        await settle(steps)
        result = await enqueue(db, steps)
        assert result.requeued_reopened == 1
        clock.advance(60)
        await sender(db, tg, clock).run_pass()
        await enqueue(db, steps)
        clock.advance(60)
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["sent", "sent"]
        assert len(tg.arrived) == 2

    check(db_url, scenario)


def test_a_cancelled_row_waits_for_the_reopen_and_a_rejected_attempt_does_not_block_it(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, [posting("1", "yes a"), posting("2", "yes b")])
        await settle(steps)
        await enqueue(db, steps)
        tg = FakeTelegram(script=[("status", 429, "Too Many Requests", 1)])
        clock = FakeClock(DAY)
        await sender(db, tg, clock).run_pass()  # vacancy 1: rejected (certainly not sent), back in the queue
        await fetch(db, T0 + timedelta(hours=1), [posting("2", "yes b")])  # 1 closes
        clock.advance(5)
        await sender(db, tg, clock).run_pass()
        assert await statuses(db) == ["cancelled_closed", "sent"]
        assert (await enqueue(db, steps)).requeued_reopened == 0  # still closed: stays cancelled
        await fetch(db, T0 + timedelta(hours=2), [posting("1", "yes a"), posting("2", "yes b")])
        assert (await enqueue(db, steps)).requeued_reopened == 1

    check(db_url, scenario)


def test_a_reopened_vacancy_whose_message_may_have_arrived_is_not_requeued(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain())
        await fetch(db, T0, [posting("1", "yes a")])
        await settle(steps)
        await enqueue(db, steps)
        tg, clock = FakeTelegram(script=["read_timeout_after_delivery"]), FakeClock(DAY)
        await sender(db, tg, clock).run_pass()  # unknown
        async with db.begin() as conn:  # resent by the owner, but the vacancy closed meanwhile
            await conn.execute(text("UPDATE notifications SET status = 'cancelled_closed'"))
        assert (await enqueue(db, steps)).requeued_reopened == 0

    check(db_url, scenario)


# -- vacancies without a decision ----------------------------------------------------------------------------


def test_vacancies_without_a_decision_are_counted_by_cause_not_enqueued(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(
            db, chain(llm_fails=frozenset({"yes llm-fails"}), rules_fail=frozenset({"rules-fail"}))
        )
        pick = {
            1: "yes ok",
            2: "yes llm-fails",
            3: "rules-fail",
            4: "yes held",
            5: "yes absent",
            6: "yes young",
            7: "yes llm-fails",
            8: "yes llm-fails",
            9: "yes closed",
        }
        await fetch(db, T0, locations(9, pick))
        await settle(steps)
        async with db.begin() as conn:
            # 7 closed, 8 first seen before NOTIFY_SINCE: neither is counted; 9 (a `yes`) closed: not enqueued
            await conn.execute(text("UPDATE vacancies SET closed_at = :t WHERE id IN (7, 9)"), {"t": T0})
            await conn.execute(
                text("UPDATE vacancies SET first_seen_at = :t WHERE id = 8"), {"t": SINCE - timedelta(days=1)}
            )
            await conn.execute(
                text(
                    "UPDATE step_runs SET status = 'pending', result = NULL,"
                    " created_at = now() - interval '2 hours'"
                    " WHERE vacancy_id = 4 AND step = 'eligibility_llm'"
                )
            )
            await conn.execute(
                text("DELETE FROM step_runs WHERE vacancy_id = 5 AND step = 'eligibility_llm'")
            )
            await conn.execute(  # re-queued minutes ago (e.g. a retry): not held yet
                text(
                    "UPDATE step_runs SET status = 'pending', result = NULL"
                    " WHERE vacancy_id = 6 AND step = 'eligibility_llm'"
                )
            )
        await fetch(db, datetime.now(UTC), [posting("10", "yes fresh")], complete=False)  # too new to count

        result = await enqueue(db, steps)
        assert result.undecided == {
            **{"llm_failed": 1, "held_pending": 1, "absent": 1, "rules_failed": 1},
            **dict.fromkeys(FIT_CAUSES, 0),  # the gate is off here
        }
        assert [r.vacancy_id for r in await rows(db) if r.kind != "summary"] == [1]
        assert result.summary_enqueued
        async with db.connect() as conn:
            stored = (await conn.execute(text("SELECT undecided, undecided_at FROM sender_state"))).one()
        assert stored.undecided == result.undecided and stored.undecided_at is not None

    check(db_url, scenario)


def test_one_summary_per_belgrade_date_and_none_when_all_decided(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain(llm_fails=frozenset({"yes fails"})))
        await fetch(db, T0, [posting("1", "yes ok")])
        await settle(steps)
        assert not (await enqueue(db, steps)).summary_enqueued  # nothing undecided

        await fetch(db, T0 + timedelta(hours=1), [posting("1", "yes ok"), posting("2", "yes fails")])
        await settle(steps)
        late_dec_7 = datetime(2026, 12, 7, 22, 30, tzinfo=UTC)  # 23:30 in Belgrade
        assert (await enqueue(db, steps, now=late_dec_7)).summary_enqueued
        assert not (await enqueue(db, steps, now=late_dec_7 + timedelta(minutes=20))).summary_enqueued
        assert (await enqueue(db, steps, now=late_dec_7 + timedelta(hours=1))).summary_enqueued  # Dec 8 there
        async with db.connect() as conn:
            dates = (
                await conn.execute(
                    text("SELECT summary_date::text FROM notifications WHERE kind = 'summary'")
                )
            ).scalars()
            assert sorted(dates) == ["2026-12-07", "2026-12-08"]

    check(db_url, scenario)


def test_the_summary_carries_the_counts_at_send_time(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        steps = make_steps(db, chain(llm_fails=frozenset({"yes fails 1", "yes fails 2", "yes fails 3"})))
        await fetch(db, T0, [posting("1", "yes fails 1")])
        await settle(steps)
        await enqueue(db, steps)
        later = [posting("1", "yes fails 1"), posting("2", "yes fails 2"), posting("3", "yes fails 3")]
        await fetch(db, T0 + timedelta(hours=1), later)
        await settle(steps)  # a second failure after the summary was queued (the third is before SINCE)
        async with db.begin() as conn:
            await conn.execute(
                text("UPDATE vacancies SET first_seen_at = :t WHERE id = 3"), {"t": SINCE - timedelta(days=1)}
            )
        tg = FakeTelegram()
        await sender(db, tg, FakeClock(DAY)).run_pass()
        assert tg.arrived[0].startswith("Daily summary: 2 vacancies")
        assert "eligibility_llm failed: 2" in tg.arrived[0]
        assert "job-radar steps retry-failed --step eligibility_llm" in tg.arrived[0]

    check(db_url, scenario)


# -- sampling ------------------------------------------------------------------------------------------------


def test_sample_rate_and_independence_from_the_shadow_draws() -> None:
    ids = range(1, 20_001)
    sampled = [i for i in ids if sample_draw(i) < SAMPLE_P]
    assert abs(len(sampled) / 20_000 - SAMPLE_P) < 0.01
    for salt in ("eligibility-shadow-v1", "extract-shadow-v1"):
        shadow = {i for i in ids if in_shadow_sample(i, rate=0.10, salt=salt)}
        both = sum(1 for i in sampled if i in shadow)
        assert abs(both / 20_000 - SAMPLE_P * 0.10) < 0.004, salt  # independent: P(A and B) = P(A) P(B)


def test_a_yes_or_unclear_is_never_a_sample() -> None:
    for draw in (0.0, 0.1, 0.29, 0.5, 0.99):
        assert kind_for("yes", draw) == "filtered"
        assert kind_for("unclear", draw) == "filtered"
    assert kind_for("no", 0.29) == "sample"
    assert kind_for("no", 0.30) is None


# -- the off switch ------------------------------------------------------------------------------------------


def test_the_crons_are_off_without_token_owner_since_or_the_decision_step(db_url: str) -> None:
    full = {"telegram_bot_token": "t", "telegram_owner_id": CHAT, "notify_since": SINCE}

    async def scenario(db: AsyncEngine) -> None:
        with_llm, without_llm = make_steps(db, chain()), make_steps(db, [FakeRulesStep()])
        assert notifications_off_reason(Settings(_env_file=None, **full), with_llm) is None
        for missing in full:
            settings = Settings(_env_file=None, **{k: v for k, v in full.items() if k != missing})
            assert notifications_off_reason(settings, with_llm) is not None
        naive = Settings(_env_file=None, **{**full, "notify_since": datetime(2026, 12, 1)})
        assert "time zone" in (notifications_off_reason(naive, with_llm) or "")
        assert "eligibility_llm" in (
            notifications_off_reason(Settings(_env_file=None, **full), without_llm) or ""
        )

        ctx: dict[str, Any] = {"sender": None, "steps": with_llm, "sessionmaker": make_sessionmaker(db)}
        await fetch(db, T0, [posting("1", "yes a")])
        await settle(with_llm)
        assert await enqueue_cron(ctx) == {}
        assert await send_notifications(ctx) == {}
        assert await rows(db) == []

    check(db_url, scenario)
