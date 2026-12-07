"""The eligibility LLM step (PR 8): input and hash, the decision policy, and the run through the engine with a
fake provider (no network)."""

import csv
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.config import Settings
from job_radar.db import make_sessionmaker
from job_radar.eligibility.llm_prompt import (
    INSTRUCTIONS,
    LOCATION_CHARS,
    PROMPT_SHA,
    PROMPT_VERSION,
    EligibilityVerdict,
    evidence_check,
    render_location,
)
from job_radar.llm.client import LLM
from job_radar.llm.ledger import Ledger
from job_radar.llm.pricing import cost_usd
from job_radar.llm.provider import LLMPermanentError, LLMTransientError, Usage
from job_radar.models import LLMCall
from job_radar.steps.chain import (
    PREVIEW_PROFILE,
    STEP_NAMES,
    build_chain,
    llm_worst_case_per_vacancy_usd,
    make_eligibility_llm_step,
)
from job_radar.steps.eligibility_llm_step import EligibilityLLMStep, decide
from job_radar.steps.eligibility_rules_step import EligibilityRulesStep
from job_radar.steps.engine import LLMBudget
from job_radar.steps.extract_step import in_shadow_sample
from tests.llm_fakes import USAGE, FakeProvider, Request, answer, fields
from tests.test_extract_step import make_step as make_extract_step
from tests.test_steps_engine import T0, check, fetch, make_steps, posting, runs


def verdict(label: str, evidence: str | None, reason: str = "rule") -> dict[str, Any]:
    return {"evidence": evidence, "reason": reason, "label": label}


def make_step(provider: FakeProvider, db: AsyncEngine | None = None, **kwargs: Any) -> EligibilityLLMStep:
    ledger = Ledger(make_sessionmaker(db)) if db is not None else None  # pure tests never call the LLM
    defaults: dict[str, Any] = {
        "model": "gpt-6-luna",
        "shadow_model": "gpt-6.1-sol",
        "shadow_rate": 0.0,
        "shadow_salt": "s",
        "reasoning_effort": "low",
        "max_output_tokens": 2000,
    }
    return EligibilityLLMStep(LLM(provider, ledger), **{**defaults, **kwargs})


def vacancy(location: str = "Remote", vid: int = 1) -> Any:
    return SimpleNamespace(id=vid, location_raw=location)


def rules_run(label: str = "unclear", rule: str = "fallback", h: str = "r1") -> Any:
    return SimpleNamespace(
        input_hash=h, prompt_version="rules-v2", result={"label": label, "rule": rule, "evidence": None}
    )


# -- pure parts ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("llm", "rules", "decision", "vetoed"),
    [
        ("yes", "unclear", "yes", False),  # the LLM decides where the rules cannot
        ("no", "unclear", "no", False),
        ("unclear", "unclear", "unclear", False),
        ("yes", "yes", "yes", False),
        ("no", "no", "no", False),
        ("yes", "no", "unclear", True),  # a decisive rules answer vetoes a disagreement
        ("no", "yes", "unclear", True),
        ("unclear", "yes", "unclear", False),  # the LLM's own unclear: the veto changed nothing
        ("unclear", "no", "unclear", False),
    ],
)
def test_decision_policy(llm: str, rules: str, decision: str, vetoed: bool) -> None:
    assert decide(llm, rules) == (decision, vetoed)


def test_no_input_without_a_done_rules_run() -> None:
    step = make_step(FakeProvider())
    assert step.build_input(vacancy(), None) is None  # type: ignore[arg-type]


def test_input_carries_the_rules_verdict_and_is_stable() -> None:
    step = make_step(FakeProvider())
    a = step.build_input(vacancy("x" * 900), rules_run())
    b = step.build_input(vacancy("x" * 900), rules_run())
    assert a is not None and b is not None and a.hash == b.hash
    assert a.payload["location_raw"] == "x" * 900 and not a.payload["location_truncated"]
    assert a.payload["rules"] == {
        "input_hash": "r1",
        "version": "rules-v2",
        "label": "unclear",
        "rule": "fallback",
        "evidence": None,
    }
    assert a.payload["prompt"] == f"{PROMPT_VERSION}:{PROMPT_SHA}"


def test_a_long_country_list_reaches_the_model_whole() -> None:
    """Himalayas lists run to ~3 400 characters and may name Serbia near the end (review, PR 8)."""
    countries = "; ".join(f"Country{i}" for i in range(300)) + "; Serbia"
    assert 2000 < len(countries) < LOCATION_CHARS
    inp = make_step(FakeProvider()).build_input(vacancy(countries), rules_run())
    assert inp is not None and inp.payload["location_raw"].endswith("Serbia")
    huge = make_step(FakeProvider()).build_input(vacancy("y" * (LOCATION_CHARS + 5)), rules_run())
    assert huge is not None and len(huge.payload["location_raw"]) == LOCATION_CHARS
    assert huge.payload["location_truncated"]


@pytest.mark.parametrize(
    "change",
    [
        {"upstream": ("no", "places_without_serbia", "r1")},  # a rules verdict change re-decides
        {"upstream": ("unclear", "fallback", "r2")},  # so does a new rules run
        {"model": "gpt-6.1-sol"},
        {"reasoning_effort": None},
        {"max_output_tokens": 1000},
    ],
)
def test_what_changes_the_hash(change: dict[str, Any]) -> None:
    base = make_step(FakeProvider()).build_input(vacancy(), rules_run())
    upstream = rules_run(*change.pop("upstream")) if "upstream" in change else rules_run()
    other = make_step(FakeProvider(), **change).build_input(vacancy(), upstream)
    assert base is not None and other is not None and base.hash != other.hash


def test_shadow_sample_is_its_own_draw() -> None:
    """A separate salt from extract's, so the two shadows do not land on the same vacancies."""
    ids = range(4000)
    mine = {i for i in ids if in_shadow_sample(i, rate=0.1, salt="eligibility-shadow-v1")}
    theirs = {i for i in ids if in_shadow_sample(i, rate=0.1, salt="extract-shadow-v1")}
    assert 300 < len(mine) < 500 and len(mine & theirs) < 80


def test_cost_estimate_reserves_the_shadow_only_when_it_can_run() -> None:
    with_shadow = make_step(FakeProvider(), shadow_rate=0.1).cost_estimate_usd
    without = make_step(FakeProvider(), shadow_rate=0.0).cost_estimate_usd
    assert 0 < without < with_shadow


def test_chain_order_with_an_llm(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "profile.md").write_text(PREVIEW_PROFILE)
    with_profile = settings.model_copy(update={"profile_file": tmp_path / "profile.md"})
    chain = build_chain(with_profile, LLM(FakeProvider(), None))  # type: ignore[arg-type]
    assert [s.name for s in chain] == ["eligibility_rules", "eligibility_llm", "extract", "fit"]
    assert list(STEP_NAMES) == [s.name for s in chain]


def test_the_step_is_built_from_its_own_settings() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    step = make_eligibility_llm_step(s, LLM(FakeProvider(), None))  # type: ignore[arg-type]
    assert (step.model, step.shadow_model, step.shadow_rate) == ("gpt-6-luna", "gpt-6.1-sol", 0.10)
    assert (step.shadow_salt, step.reasoning_effort, step.max_output_tokens) == (
        "eligibility-shadow-v1",
        "low",
        2000,
    )
    custom = Settings(  # type: ignore[call-arg]
        _env_file=None,
        eligibility_model="gpt-6.1-sol",
        eligibility_shadow_rate=0.0,
        eligibility_shadow_salt="x",
        eligibility_reasoning_effort="medium",
        eligibility_max_output_tokens=123,
    )
    other = make_eligibility_llm_step(custom, LLM(FakeProvider(), None))  # type: ignore[arg-type]
    assert (other.model, other.shadow_rate, other.shadow_salt) == ("gpt-6.1-sol", 0.0, "x")
    assert (other.reasoning_effort, other.max_output_tokens) == ("medium", 123)


def test_the_backfill_preview_counts_every_llm_step(settings: Settings, tmp_path: Path) -> None:
    (tmp_path / "profile.md").write_text(PREVIEW_PROFILE)
    with_profile = settings.model_copy(update={"profile_file": tmp_path / "profile.md"})
    chain = build_chain(with_profile, LLM(FakeProvider(), None))  # type: ignore[arg-type]
    expected = sum(s.cost_estimate_usd for s in chain if s.name != "eligibility_rules")
    assert llm_worst_case_per_vacancy_usd(settings) == pytest.approx(expected)


INJECTION = list(
    csv.DictReader((Path(__file__).parent.parent / "evals/eligibility_injection.csv").open(encoding="utf-8"))
)


@pytest.mark.parametrize("fx", INJECTION, ids=lambda fx: fx["id"])
def test_a_location_cannot_forge_its_closing_marker(fx: dict[str, str]) -> None:
    """The real marker is derived from the text, so the forged one in fixture 2 is just text."""
    lines = render_location(fx["text"]).splitlines()
    marker = lines[0].removeprefix("BEGIN LOCATION ")
    assert lines[-1] == f"END LOCATION {marker}"
    assert sum(line == f"END LOCATION {marker}" for line in lines) == 1


def test_an_obeyed_injection_quoting_a_place_not_in_the_text_is_rejected() -> None:
    """Fixture 1 asks for a yes; an obeyed yes would have to quote Serbia, which the text never says."""
    text = next(fx["text"] for fx in INJECTION if fx["id"] == "1")
    obeyed = EligibilityVerdict.model_validate(verdict("yes", "Serbia"))
    assert evidence_check(text)(obeyed) is not None


def test_the_quote_check_cannot_stop_a_text_that_plants_its_own_quote() -> None:
    """Known limit: fixture 4 carries the word it wants quoted, so an obeyed answer passes the check. Only the
    model not obeying protects here (the live run of evals/eligibility_injection.csv; decisions.md)."""
    text = next(fx["text"] for fx in INJECTION if fx["id"] == "4")
    obeyed = EligibilityVerdict.model_validate(verdict("yes", "Serbia"))
    assert evidence_check(text)(obeyed) is None


# -- through the engine --------------------------------------------------------------------------------------


def pipeline(db: AsyncEngine, provider: FakeProvider, **step_kwargs: Any) -> Any:
    chain = [EligibilityRulesStep(), make_step(provider, db, **step_kwargs), make_extract_step(provider, db)]
    return make_steps(db, chain=chain, budget=LLMBudget(daily_cap_usd=10.0))


def by_schema(eligibility: Any) -> Any:
    """Route fake answers by the requested schema: the eligibility verdict, or extract's fields."""

    def route(req: Request) -> Any:
        if req.schema is EligibilityVerdict:
            return eligibility(req) if callable(eligibility) else eligibility
        return answer(fields())

    return route


async def ledger(db: AsyncEngine) -> list[LLMCall]:
    async with make_sessionmaker(db)() as session:
        return list((await session.execute(select(LLMCall).order_by(LLMCall.id))).scalars().all())


async def through(db: AsyncEngine, provider: FakeProvider, location: str, **kwargs: Any) -> list[Any]:
    steps = pipeline(db, provider, **kwargs)
    await fetch(db, T0, [posting("a", location)])
    await steps.reconcile()
    for _ in range(3):
        await steps.drain()
    return await runs(db)


def test_a_new_vacancy_is_decided_then_extracted(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(default=by_schema(answer(verdict("yes", "Remote, Serbia"))))
        rules, elig, extract = await through(db, provider, "Remote, Serbia")
        assert (rules.step, elig.step, extract.step) == ("eligibility_rules", "eligibility_llm", "extract")
        assert elig.status == "done" and extract.status == "done"
        assert elig.result is not None
        assert elig.result["decision"] == "yes" and not elig.result["vetoed_by_rules"]
        assert elig.result["llm"]["evidence"] == "Remote, Serbia"
        assert elig.result["rules"]["label"] == "yes" and elig.result["shadow"] is None
        assert elig.result["rules"]["rule"] == "serbia_named"
        assert elig.result["rules"]["version"] == "rules-v2"
        assert elig.result["rules"]["evidence"] and not elig.result["location_truncated"]
        assert elig.model == "gpt-6-luna" and (elig.prompt_version or "").startswith("eligibility-v1:")
        assert elig.cost_usd and elig.cost_usd > 0
        calls = await ledger(db)
        assert [(c.purpose, c.step_run_id) for c in calls] == [
            ("eligibility_llm", elig.id),
            ("extract", extract.id),
        ]
        assert calls[0].prompt_version == f"{PROMPT_VERSION}:{PROMPT_SHA}"
        assert "BEGIN LOCATION" in provider.requests[0].messages[0].content

    check(db_url, scenario)


def test_the_rules_veto_a_disagreement(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(default=by_schema(answer(verdict("yes", "Remote"))))
        _rules, elig, _extract = await through(db, provider, "Germany; Remote")
        assert elig.result is not None
        assert elig.result["rules"]["label"] == "no" and elig.result["llm"]["label"] == "yes"
        assert elig.result["decision"] == "unclear" and elig.result["vetoed_by_rules"]

    check(db_url, scenario)


def test_the_llm_decides_where_the_rules_cannot(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        location = "No location restrictions listed"
        provider = FakeProvider(default=by_schema(answer(verdict("yes", "No location restrictions listed"))))
        rules, elig, _extract = await through(db, provider, location)
        assert rules.result is not None and rules.result["label"] == "unclear"
        assert elig.result is not None and elig.result["decision"] == "yes"

    check(db_url, scenario)


def test_a_verdict_without_a_real_quote_fails_twice_then_the_run_fails(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(default=by_schema(answer(verdict("yes", "Serbia"))))  # not in the text
        steps = pipeline(db, provider)
        await fetch(db, T0, [posting("a", "United States; Remote")])
        await steps.reconcile()
        await steps.drain()
        assert await steps.drain() == {"failed": 1}
        all_runs = await runs(db)
        assert [r.step for r in all_runs] == ["eligibility_rules", "eligibility_llm"]  # no extract row
        elig = all_runs[1]
        assert (elig.status, elig.error_class) == ("failed", "permanent")
        assert "not an exact substring" in (elig.error_message or "")
        assert [c.outcome for c in await ledger(db)] == ["invalid", "invalid"]

    check(db_url, scenario)


def test_the_shadow_runs_beside_the_primary_and_never_decides(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        def per_model(req: Request) -> Any:
            label = "yes" if req.model == "gpt-6-luna" else "no"
            return answer(verdict(label, "Remote"))

        provider = FakeProvider(default=by_schema(per_model))
        _rules, elig, _extract = await through(db, provider, "Remote", shadow_rate=1.0)
        assert elig.result is not None
        assert elig.result["decision"] == "yes" and elig.result["shadow"]["label"] == "no"
        assert elig.result["shadow"]["model"] == "gpt-6.1-sol"
        both = elig.result["llm"]["cost_usd"] + elig.result["shadow"]["cost_usd"]
        assert elig.result["shadow"]["cost_usd"] > 0 and elig.cost_usd == pytest.approx(both)
        roles = [(c.purpose, c.role, c.model) for c in await ledger(db)][:2]
        assert roles == [
            ("eligibility_llm", "primary", "gpt-6-luna"),
            ("eligibility_llm", "shadow", "gpt-6.1-sol"),
        ]

    check(db_url, scenario)


def test_a_shadow_failure_does_not_fail_the_step(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(
            [answer(verdict("unclear", "Remote")), LLMPermanentError("400: bad request")],
            default=by_schema(answer(verdict("unclear", None))),
        )
        _rules, elig, _extract = await through(db, provider, "Remote", shadow_rate=1.0)
        assert elig.status == "done" and elig.result is not None
        assert elig.result["decision"] == "unclear"
        assert "LLMPermanentError" in elig.result["shadow"]["error"]

    check(db_url, scenario)


def test_a_failed_shadow_still_counts_what_it_spent(db_url: str) -> None:
    """A billed invalid answer, then a transient error on the retry: the shadow fails, its spend stays."""

    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(
            [answer(verdict("unclear", "Remote")), answer("not json"), LLMTransientError("503: overloaded")],
            default=by_schema(answer(verdict("unclear", None))),
        )
        _rules, elig, _extract = await through(db, provider, "Remote", shadow_rate=1.0)
        assert elig.status == "done" and elig.result is not None
        assert "LLMTransientError" in elig.result["shadow"]["error"]
        primary = elig.result["llm"]["cost_usd"]
        assert elig.cost_usd == pytest.approx(primary + cost_usd("gpt-6.1-sol", USAGE))

    check(db_url, scenario)


def test_the_reservation_covers_the_costliest_run(db_url: str) -> None:
    """Every call at the step's output limit and with the whole prompt as input: one invalid answer and a
    retry on the primary, two invalid answers on the shadow. The run must not cost more than it reserved."""

    async def scenario(db: AsyncEngine) -> None:
        location = "; ".join(f"Country{i}" for i in range(700))[: LOCATION_CHARS - 10] + "; Remote"
        step = make_step(FakeProvider(), db, shadow_rate=1.0)
        prompt_tokens = (
            len(INSTRUCTIONS) + len(render_location(location))
        ) // 2 + 1  # the estimator's own rate
        out = step.max_output_tokens

        def usage(input_tokens: int) -> Usage:
            return Usage(
                input_tokens=input_tokens, cached_input_tokens=0, output_tokens=out, reasoning_tokens=out
            )

        first, retry = usage(prompt_tokens), usage(prompt_tokens + out + 100)  # the retry carries the answer
        step.llm.provider = FakeProvider(  # type: ignore[attr-defined]
            [
                answer("not json", usage=first),
                answer(verdict("unclear", "Remote"), usage=retry),
                answer("not json", usage=first),
                answer("not json", usage=retry),
            ]
        )
        steps = make_steps(db, chain=[EligibilityRulesStep(), step], budget=LLMBudget(daily_cap_usd=10.0))
        await fetch(db, T0, [posting("a", location)])
        await steps.reconcile()
        await steps.drain()
        await steps.drain()
        elig = (await runs(db))[1]
        assert elig.status == "done" and elig.cost_usd is not None
        assert elig.cost_usd <= step.cost_estimate_usd

    check(db_url, scenario)


def test_old_chain_results_survive_the_reorder(db_url: str) -> None:
    """Deploy: extract used to follow the rules directly. A done extract stays done and is not billed again;
    a vacancy whose extract was still pending gets its eligibility decision first, then the extract."""

    async def scenario(db: AsyncEngine) -> None:
        provider = FakeProvider(default=by_schema(answer(verdict("unclear", "Remote"))))
        old = make_steps(
            db,
            chain=[EligibilityRulesStep(), make_extract_step(provider, db)],
            budget=LLMBudget(daily_cap_usd=10.0),
        )
        await fetch(db, T0, [posting("a", "Remote"), posting("b", "Remote")])
        await old.reconcile()
        await old.drain()  # both rules done; both extract rows born pending
        one_at_a_time = make_steps(
            db,
            chain=[EligibilityRulesStep(), make_extract_step(provider, db)],
            budget=LLMBudget(daily_cap_usd=10.0),
            batch_size=1,
        )
        await one_at_a_time.drain()  # one extract done, the other still pending: the deploy moment
        before = [r for r in await runs(db) if r.step == "extract"]
        assert sorted(r.status for r in before) == ["done", "pending"]
        done_before = {r.id for r in before if r.status == "done"}

        new = pipeline(db, provider)
        await new.reconcile()
        for _ in range(4):
            await new.drain()
        after = await runs(db)
        extracts = [r for r in after if r.step == "extract"]
        assert {r.id for r in extracts if r.status == "done"} >= done_before
        assert all(r.status == "done" for r in extracts)
        assert {r.vacancy_id for r in after if r.step == "eligibility_llm" and r.status == "done"} == {1, 2}
        extract_calls = [c for c in await ledger(db) if c.purpose == "extract"]
        assert len(extract_calls) == 2  # one per vacancy: nothing billed twice

    check(db_url, scenario)
