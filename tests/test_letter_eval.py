"""The letter eval with a scripted writer and judge (docs/specs/week-4.md, PR 19d, "Verify"): pair order, the
budget and failure stops, retries in a slot, judging `invalid` runs and first passes, the frozen list, and the
report. The agent itself is tested in test_letter_agent.py; here a writer stores runs directly."""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.letters.agent import LetterRefused
from job_radar.letters.evaluate import (
    EvalConfig,
    FrozenListError,
    LetterEvalReport,
    RunOutcome,
    RunRow,
    SlotEntry,
    SlotLog,
    WriteError,
    build_report,
    company_slug,
    freeze,
    has_folder,
    letter_details,
    load_frozen,
    pool,
    report_lines,
    run_letter_eval,
    select_list,
    slot_state,
)
from job_radar.letters.judge import JudgeLine, LineJudgments
from job_radar.llm.client import MAX_ATTEMPTS
from tests.letter_fakes import reset
from tests.test_rag_index import engine_for

A, B = "model-a", "model-b"
RETRIEVAL = {"strategy": "structure", "method": "hybrid+rerank", "k": 5}
EVIDENCE = {
    12: "Built a React dashboard for clients.",
    40: "Wrote the Python backend.",
    13: "WRONG: a hobby page.",
}
# {tag} makes every letter's lines distinct, so the label cache never answers for another letter.
GOOD = (
    "I built a React dashboard ({tag}). [c:12]\nI wrote its backend ({tag}). [c:40]\nI like your product.\n"
    "Let us talk."
)
BAD = "I led a team of 50 ({tag}). [c:13]\nI wrote its backend ({tag}). [c:40]\nI like your product.\nThanks."


@dataclass
class FakeRun:
    status: str = "done"
    text: str | None = GOOD
    first_text: str | None = None
    error_class: str | None = None
    cost: float = 0.01
    seconds: float = 30.0
    raises: bool = False  # the agent marked the run `internal` and raised: the writer raises WriteError


Step = FakeRun | BaseException


@dataclass
class Writer:
    """Stores one letter run per call, as the agent would: the row, its searches' evidence, a ledger row."""

    db: AsyncEngine
    script: dict[tuple[int, str], list[Step]] = field(default_factory=dict)
    default: FakeRun = field(default_factory=FakeRun)
    events: list[Any] = field(default_factory=list)
    calls: list[tuple[int, str]] = field(default_factory=list)

    async def __call__(self, vacancy_id: int, model: str) -> int:
        self.calls.append((vacancy_id, model))
        self.events.append(("write", vacancy_id, model))
        queue = self.script.get((vacancy_id, model))
        step = queue.pop(0) if queue else self.default
        if isinstance(step, BaseException):
            raise step
        tag = f"{vacancy_id}{model}{len(self.calls)}"
        body = step.text.format(tag=tag) if step.text else None
        first = step.first_text.format(tag=tag) if step.first_text else body
        searches = [
            {
                "query": "q",
                "chunks": [
                    {"id": i, "embed_sha": hashlib.sha256(t.encode()).hexdigest(), "path": "p", "text": t}
                    for i, t in EVIDENCE.items()
                ],
            }
        ]
        created = datetime.now(UTC)
        async with self.db.begin() as conn:
            run_id: int = await conn.scalar(
                text(
                    "INSERT INTO letter_runs (vacancy_id, status, model, prompt_version, retrieval, searches,"
                    " first_text, text, error_class, created_at, finished_at) VALUES (:v, :s, :m, 'pv',"
                    " CAST(:r AS jsonb), CAST(:q AS jsonb), :f, :t, :e, :c, :fin) RETURNING id"
                ),
                {
                    "v": vacancy_id,
                    "s": step.status,
                    "m": model,
                    "r": json.dumps(RETRIEVAL),
                    "q": json.dumps(searches),
                    "f": first if step.status in ("done", "invalid") else None,
                    "t": body if step.status in ("done", "invalid") else None,
                    "e": step.error_class,
                    "c": created,
                    "fin": created + timedelta(seconds=step.seconds),
                },
            )
            await conn.execute(
                text(
                    "INSERT INTO llm_calls (purpose, role, attempt, model, outcome, cost_usd, letter_run_id)"
                    " VALUES ('eval:letter', 'primary', 1, :m, 'ok', :c, :r)"
                ),
                {"m": model, "c": step.cost, "r": run_id},
            )
        if step.raises:
            raise WriteError(run_id, RuntimeError("a bug"))
        return run_id


@dataclass
class FakeJudge:
    """Labels a line `unsupported` when a cited passage says WRONG, `supported` when it cites, `no_claim`
    otherwise; each call costs `per_call`, and its bound is `bound`."""

    events: list[Any]
    model: str = "judge-model"
    prompt_version: str = "jp"
    cost_usd: float = 0.0
    per_call: float = 0.0
    bound: float = 0.0
    calls: list[list[JudgeLine]] = field(default_factory=list)

    def call_usd(self, lines: list[JudgeLine]) -> float:
        return self.bound

    async def judge(self, lines: list[JudgeLine]) -> list[str]:
        self.calls.append(lines)
        self.events.append(("judge", len(lines)))
        self.cost_usd += self.per_call
        return [
            "no_claim"
            if not line.passages
            else "unsupported"
            if any("WRONG" in t for _, t in line.passages)
            else "supported"
            for line in line_list(lines)
        ]


def line_list(lines: list[JudgeLine]) -> list[JudgeLine]:
    return list(lines)


async def add_vacancies(db: AsyncEngine, n: int) -> list[int]:
    ids = []
    now = datetime.now(UTC)
    async with db.begin() as conn:
        board = await conn.scalar(
            text("INSERT INTO boards (source, org) VALUES ('greenhouse', 'acme') RETURNING id")
        )
        for i in range(n):
            ids.append(
                await conn.scalar(
                    text(
                        "INSERT INTO vacancies (board_id, source_job_id, url, title, company, location_raw,"
                        " raw_text, raw_payload, content_hash, dedup_key, first_seen_at, last_seen_at) VALUES"
                        " (:b, :j, 'https://x', 'Engineer', 'Acme', 'Remote', 'We build things.',"
                        " '{}'::jsonb, 'h', :d, :now, :now) RETURNING id"
                    ),
                    {"b": board, "j": f"job-{i}", "d": f"dedup-{i}", "now": now - timedelta(days=i)},
                )
            )
    return ids


@dataclass
class Harness:
    db: AsyncEngine
    ids: list[int]
    writer: Writer
    judge: FakeJudge
    judgments: LineJudgments
    slots: SlotLog
    events: list[Any]

    @property
    def config(self) -> EvalConfig:
        return EvalConfig(self.ids, (A, B), "pv", RETRIEVAL)

    async def run(self, budget: float = 10.0, prior: float = 0.01) -> RunOutcome:
        return await run_letter_eval(
            make_sessionmaker(self.db),
            self.config,
            write=self.writer,
            judge=self.judge,
            judgments=self.judgments,
            slots=self.slots,
            budget_usd=budget,
            prior=lambda _model: prior,
        )

    async def report(self, outcome: RunOutcome | None = None) -> LetterEvalReport:
        report = await build_report(
            make_sessionmaker(self.db),
            self.config,
            slots=self.slots,
            judgments=self.judgments,
            refused=outcome.refused if outcome else None,
        )
        report.outcome = outcome
        return report


def check(url: str, n: int, scenario: Callable[[Harness], Awaitable[None]], tmp: Path | None = None) -> None:
    async def run() -> None:
        db = engine_for(url)
        try:
            await reset(db)
            ids = await add_vacancies(db, n)
            events: list[Any] = []
            writer = Writer(db, events=events)
            judge = FakeJudge(events)
            judgments = LineJudgments(
                tmp / "judgments.jsonl" if tmp else None, judge.model, judge.prompt_version
            )
            slots = SlotLog(tmp / "letters.jsonl" if tmp else None)
            await scenario(Harness(db, ids, writer, judge, judgments, slots, events))
        finally:
            await db.dispose()

    asyncio.run(run())


def test_letters_are_written_in_pair_order_and_judged_after_each_pair(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        outcome = await h.run()
        v1, v2, v3 = h.ids
        assert h.writer.calls == [(v1, A), (v1, B), (v2, A), (v2, B), (v3, A), (v3, B)]
        kinds = [e[0] for e in h.events]
        # Each pair: two writes, then its judging (one call per letter: the first pass equals the final text).
        assert kinds == ["write", "write", "judge", "judge"] * 3
        assert outcome.stopped is None and len(outcome.written) == 6
        assert outcome.letters_usd == pytest.approx(0.06)
        report = await h.report(outcome)
        assert report.pairs == h.ids and not report.partial
        a = report.stats[0]
        assert (a.model, a.letters, a.final_rate, a.first_rate) == (A, 3, 0.0, 0.0)
        assert a.claims_per_letter == 2.0 and a.no_claim_share == 0.5 and a.under_two_claims == 0
        assert a.searches_per_letter == 1.0 and a.p50_s == 30.0 and a.cost_usd == pytest.approx(0.03)
        assert report.choice is not None and report.choice.chosen == A  # equal rates, equal cost: the first

    check(db_url, 3, scenario)


def test_a_budget_stop_after_a3_leaves_two_complete_pairs_and_a_partial_table(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2, v3 = h.ids
        h.writer.script[(v3, A)] = [FakeRun(text=BAD)]
        # Letters cost $0.01; the check before a letter adds 1.5 x the costliest so far: before B3 the spend
        # is $0.05 and $0.05 + $0.015 passes $0.062 (without the margin, $0.06 would not).
        outcome = await h.run(budget=0.062)
        assert h.writer.calls[-1] == (v3, A) and len(h.writer.calls) == 5
        assert outcome.stopped is not None and "budget $0.06 reached before vacancy" in outcome.stopped
        assert f"before vacancy {v3} ({B})" in outcome.stopped
        report = await h.report(outcome)
        assert report.pairs == [v1, v2] and report.partial
        assert report.unpaired(A) == 1 and report.unpaired(B) == 0 and report.open_slots == 1
        a = report.stats[0]
        assert a.letters == 2 and a.final_rate == 0.0  # the bad A3 is not in the table
        lines = report_lines(report)
        assert "complete pairs (both letters written and judged): 2 — partial" in lines[0]
        assert "  1 more letters outside the complete pairs, not in the table" in lines
        assert any(x.startswith("stopped: budget $0.06") for x in lines)

    check(db_url, 3, scenario)


def test_the_model_decision_ignores_a_judged_letter_whose_pair_is_incomplete(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        from job_radar.llm.provider import LLMTransientError

        v1, v2, _ = h.ids
        h.writer.script[(v2, A)] = [FakeRun(text=BAD)]
        original = h.judge.judge

        async def flaky(lines: list[JudgeLine]) -> list[str]:
            if len(h.judge.calls) == 3:  # A2 is judged, B2 is not
                raise LLMTransientError("timeout")
            return await original(lines)

        h.judge.judge = flaky  # type: ignore[method-assign]
        outcome = await h.run()
        report = await h.report(outcome)
        assert report.pairs == [v1]
        bad_a2 = next(x for x in report.letters if (x.vacancy_id, x.model) == (v2, A))
        assert bad_a2.judged and bad_a2.final_tally.bad == 1
        assert report.stats[0].final_rate == 0.0 and report.unpaired(A) == 1
        assert report.choice is not None and report.choice.interval == (0.0, 0.0)

    check(db_url, 3, scenario)


def test_a_failed_slot_skips_its_pair_letter_and_its_judging(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2, v3 = h.ids
        h.writer.script[(v2, B)] = [FakeRun(status="failed", text=None, error_class="refusal")]
        h.writer.script[(v3, A)] = [FakeRun(status="failed", text=None, error_class="provider_error")]
        outcome = await h.run()
        assert outcome.stopped is None
        # A2 was written before B2 failed, but is not judged; after A3 failed, B3 is not written.
        assert h.writer.calls == [(v1, A), (v1, B), (v2, A), (v2, B), (v3, A)]
        assert len(h.judge.calls) == 2
        report = await h.report(outcome)
        assert report.pairs == [v1] and report.open_slots == 0
        assert report.failed == [(v2, B, "refusal"), (v3, A, "provider_error")]
        assert report.unpaired(A) == 1 and report.unpaired(B) == 0
        assert "failed slot: vacancy" in "\n".join(report_lines(report))
        # A rerun does not write B3 either: A3 stays failed.
        h.writer.calls.clear()
        await h.run()
        assert h.writer.calls == []

    check(db_url, 3, scenario)


def test_a_letter_with_one_claim_counts_as_under_two(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        one = "I built a React dashboard ({tag}). [c:12]\nI like your product.\nThanks.\nBye."
        h.writer.script[(h.ids[0], A)] = [FakeRun(text=one)]
        await h.run()
        a, b = (await h.report()).stats
        assert (a.under_two_claims, a.claims_per_letter) == (1, 1.0)
        assert (b.under_two_claims, b.claims_per_letter) == (0, 2.0)

    check(db_url, 1, scenario)


def test_invalid_runs_are_judged_and_counted(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, _ = h.ids
        # An invalid run may keep a marker to a chunk it never retrieved: code labels that line.
        invalid = "I led a team of 50 ({tag}). [c:999]\nI wrote its backend ({tag}). [c:40]\nThanks."
        h.writer.script[(v1, A)] = [FakeRun(status="invalid", text=invalid)]
        await h.run()
        report = await h.report()
        a = report.stats[0]
        assert a.invalid == 1 and a.letters == 2
        # Claims: A1 has 2 (one bad), A2 has 2: 1 of 4.
        assert a.final_rate == pytest.approx(0.25)
        details = letter_details(report)
        first = next(d for d in details if d["vacancy_id"] == v1 and d["model"] == A)
        assert first["status"] == "invalid" and first["final"][0] == {
            "line": invalid.splitlines()[0].format(tag=f"{v1}{A}1"),
            "label": "unsupported",
            "by": "code",
        }

    check(db_url, 2, scenario)


def test_a_first_pass_line_citing_an_unretrieved_chunk_is_unsupported_without_a_judge_call(
    db_url: str,
) -> None:
    async def scenario(h: Harness) -> None:
        (v1,) = h.ids
        first = "I led a team of 50 ({tag}). [c:999]\nI wrote its backend ({tag}). [c:40]\nI like it.\nBye."
        h.writer.script[(v1, A)] = [FakeRun(first_text=first)]
        await h.run()
        judged = [line.text for call in h.judge.calls for line in call]
        assert not any("team of 50" in t for t in judged)
        report = await h.report()
        a = report.stats[0]
        assert a.final_rate == 0.0 and a.first_rate == pytest.approx(0.5)  # 1 of 2 claims in the first pass
        letter = next(x for x in report.letters if x.model == A)
        assert letter.first_labels[0] == "unsupported" and letter.first[0].code_label == "unsupported"

    check(db_url, 1, scenario)


def test_lines_shared_by_the_final_text_and_the_first_pass_are_judged_once(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        first = GOOD + "\nOne more line ({tag})."  # the repair only dropped a line
        h.writer.script[(h.ids[0], A)] = [FakeRun(first_text=first)]
        await h.run()
        a_call = h.judge.calls[0]
        assert len(a_call) == 5  # 4 shared lines once, plus the dropped line

    check(db_url, 1, scenario)


def test_a_transient_failure_is_retried_once_in_its_slot(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2 = h.ids
        h.writer.script[(v1, A)] = [FakeRun(status="failed", text=None, error_class="retries_exhausted")]
        outcome = await h.run()
        assert h.writer.calls == [(v1, A), (v1, A), (v1, B), (v2, A), (v2, B)]
        assert len(h.slots.run_ids(v1, A, "pv", RETRIEVAL)) == 2
        report = await h.report(outcome)
        assert report.pairs == [v1, v2] and report.failed == []
        # The failed attempt's cost belongs to the model: $0.01 + $0.01 for A1, $0.01 for A2.
        assert report.stats[0].cost_usd == pytest.approx(0.03) and report.stats[1].cost_usd == pytest.approx(
            0.02
        )

    check(db_url, 2, scenario)


def test_a_second_transient_failure_fails_the_slot_and_the_eval_goes_on(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2 = h.ids
        h.writer.script[(v1, A)] = [
            FakeRun(status="failed", text=None, error_class="truncated"),
            FakeRun(status="failed", text=None, error_class="interrupted"),
        ]
        outcome = await h.run()
        assert h.writer.calls == [(v1, A), (v1, A), (v2, A), (v2, B)]
        report = await h.report(outcome)
        assert report.failed == [(v1, A, "interrupted")] and report.pairs == [v2]
        assert report.unpaired(B) == 0 and report.open_slots == 0

    check(db_url, 2, scenario)


def test_a_daily_cap_failure_stops_the_eval_without_a_retry_and_leaves_the_slot_open(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2, _ = h.ids
        h.writer.script[(v2, A)] = [FakeRun(status="failed", text=None, error_class="daily_cap", cost=0.0)]
        outcome = await h.run()
        assert h.writer.calls == [(v1, A), (v1, B), (v2, A)]
        assert outcome.stopped is not None and outcome.stopped.startswith("daily_cap in vacancy")
        report = await h.report(outcome)
        assert report.pairs == [v1] and report.failed == [] and report.open_slots == 4
        # The next run (say, the next day) writes the slot again and goes on.
        h.writer.calls.clear()
        await h.run()
        assert h.writer.calls[0] == (v2, A)
        assert (await h.report()).pairs == h.ids

    check(db_url, 3, scenario)


def test_an_internal_error_is_recorded_in_its_slot_and_stops_the_eval(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2 = h.ids
        h.writer.script[(v1, B)] = [FakeRun(status="failed", text=None, error_class="internal", raises=True)]
        outcome = await h.run()
        assert h.writer.calls == [(v1, A), (v1, B)]
        assert outcome.stopped is not None and outcome.stopped.startswith(f"internal in vacancy {v1} ({B})")
        [run_id] = h.slots.run_ids(v1, B, "pv", RETRIEVAL)
        assert run_id == outcome.written[-1]
        # After the fix, a rerun writes the slot again.
        h.writer.calls.clear()
        await h.run()
        assert h.writer.calls == [(v1, B), (v2, A), (v2, B)]
        assert (await h.report()).pairs == [v1, v2]

    check(db_url, 2, scenario)


def test_out_of_credits_also_stops_the_eval(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        h.writer.script[(h.ids[0], B)] = [FakeRun(status="failed", text=None, error_class="out_of_credits")]
        outcome = await h.run()
        assert outcome.stopped is not None and outcome.stopped.startswith("out_of_credits")
        assert len(h.writer.calls) == 2 and h.judge.calls == []

    check(db_url, 2, scenario)


def test_a_budget_stop_while_judging_leaves_only_fully_judged_pairs(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2, _ = h.ids
        h.writer.default = FakeRun(cost=0.0)
        h.judge.per_call = h.judge.bound = 0.01
        # One call per letter. Before the judge call of B2, $0.03 is spent; the bound needs 0.01 x attempts.
        budget = 0.02 + 0.01 * MAX_ATTEMPTS + 0.005
        outcome = await h.run(budget=budget, prior=0.0)
        assert outcome.stopped is not None and "reached while judging run" in outcome.stopped
        assert len(h.judge.calls) == 3 and h.writer.calls[-1] == (v2, B)
        report = await h.report(outcome)
        assert report.pairs == [v1] and report.unpaired(A) == 1 and report.unpaired(B) == 1
        # 4 lines in the first letter; the later ones share their two uncited lines with it (cached).
        assert outcome.judge_usd == pytest.approx(0.03) and outcome.judged_now == 4 + 2 + 2

    check(db_url, 3, scenario)


def test_a_rerun_reuses_letters_and_labels_and_a_new_prompt_writes_new_ones(
    db_url: str, tmp_path: Path
) -> None:
    async def scenario(h: Harness) -> None:
        await h.run()
        assert len(h.writer.calls) == 4 and len(h.judge.calls) == 4
        # A fresh process: the slots and labels come back from their files.
        h.slots = SlotLog.load(tmp_path / "letters.jsonl")
        h.judgments = LineJudgments.load(tmp_path / "judgments.jsonl", h.judge.model, h.judge.prompt_version)
        h.writer.calls.clear()
        h.judge.calls.clear()
        outcome = await h.run()
        assert h.writer.calls == [] and h.judge.calls == [] and outcome.cost_usd == 0
        assert (await h.report()).pairs == h.ids
        # A changed prompt (say, new letter rules) matches no slot.
        config = EvalConfig(h.ids, (A, B), "pv2", RETRIEVAL)
        await run_letter_eval(
            make_sessionmaker(h.db),
            config,
            write=h.writer,
            judge=h.judge,
            judgments=h.judgments,
            slots=h.slots,
            budget_usd=10,
            prior=lambda _m: 0.01,
        )
        assert len(h.writer.calls) == 4

    check(db_url, 2, scenario, tmp_path)


def test_a_refused_vacancy_is_reported_and_its_pair_skipped(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2, v3 = h.ids
        h.writer.script[(v2, A)] = [LetterRefused(f"vacancy {v2} has no text")]
        outcome = await h.run()
        assert (v2, B) not in h.writer.calls and (v3, A) in h.writer.calls
        report = await h.report(outcome)
        assert report.refused == {v2: f"vacancy {v2} has no text"} and report.pairs == [v1, v3]
        assert report.open_slots == 0
        assert f"refused: vacancy {v2}: vacancy {v2} has no text" in report_lines(report)

    check(db_url, 3, scenario)


def test_a_judge_error_stops_the_eval_and_keeps_the_labels_so_far(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        from job_radar.llm.provider import LLMTransientError

        original = h.judge.judge

        async def flaky(lines: list[JudgeLine]) -> list[str]:
            if len(h.judge.calls) == 2:
                raise LLMTransientError("timeout")
            return await original(lines)

        h.judge.judge = flaky  # type: ignore[method-assign]
        outcome = await h.run()
        assert outcome.stopped is not None and outcome.stopped.startswith("LLMTransientError while judging")
        assert len(h.writer.calls) == 4  # the second pair was written, then judging stopped
        report = await h.report(outcome)
        assert report.pairs == [h.ids[0]]

    check(db_url, 2, scenario)


def test_a_ledger_error_while_judging_stops_the_eval(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        from job_radar.llm.ledger import LedgerError

        async def broken(lines: list[JudgeLine]) -> list[str]:
            raise LedgerError("llm_calls insert failed: OperationalError")

        h.judge.judge = broken  # type: ignore[method-assign]
        outcome = await h.run()
        assert outcome.stopped is not None and outcome.stopped.startswith("LedgerError while judging run")
        assert len(h.writer.calls) == 2

    check(db_url, 2, scenario)


def test_the_judge_must_match_its_labels(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        h.judgments = LineJudgments(None, h.judge.model, "another-prompt")
        with pytest.raises(ValueError, match="same model and prompt version"):
            await h.run()
        h.judgments = LineJudgments(None, "another-model", h.judge.prompt_version)
        with pytest.raises(ValueError, match="same model and prompt version"):
            await h.run()
        assert h.writer.calls == []

    check(db_url, 1, scenario)


def test_a_pair_needs_both_letters_judged(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        (v1,) = h.ids
        await h.run()
        assert (await h.report()).pairs == [v1]
        letter_a = next(x for x in (await h.report()).letters if x.model == A)
        for line in letter_a.final:  # forget A's labels: B stays judged
            if line.judge_line is not None and line.markers:
                h.judgments.labels.pop(line.judge_line.key)
        report = await h.report()
        assert report.pairs == [] and report.unpaired(A) == 1 and report.unpaired(B) == 1

    check(db_url, 1, scenario)


def test_the_letter_estimate_uses_letters_of_earlier_runs(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        v1, v2 = h.ids
        h.ids = [v1]
        await h.run()
        # A fresh run over a longer list: the first letters of this run are estimated from the earlier ones
        # (1.5 x $0.01), not from the prior, which alone would pass the budget.
        h.ids = [v1, v2]
        h.writer.calls.clear()
        outcome = await h.run(budget=0.05, prior=1.0)
        assert h.writer.calls == [(v2, A), (v2, B)] and outcome.stopped is None

    check(db_url, 2, scenario)


def test_the_budget_counts_only_this_run_s_judge_spend(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        h.judge.cost_usd = 5.0  # spent before this run started
        outcome = await h.run(budget=1.0)
        assert outcome.stopped is None and len(h.writer.calls) == 2

    check(db_url, 1, scenario)


def test_long_first_passes_are_judged_in_batches(db_url: str) -> None:
    async def scenario(h: Harness) -> None:
        first = GOOD + "".join(f"\nExtra line {i} ({{tag}})." for i in range(13))
        h.writer.script[(h.ids[0], A)] = [FakeRun(first_text=first)]
        await h.run()
        # 4 lines of the final text and 13 more in the first pass: 12 per call.
        assert [len(c) for c in h.judge.calls[:2]] == [12, 5]

    check(db_url, 1, scenario)


def run_row(status: str, error_class: str | None = None, run_id: int = 1) -> RunRow:
    return RunRow(
        run_id, 1, A, status, error_class, "x" if status != "failed" else None, None, {}, 0, None, 0.0
    )


def test_slot_state_rules() -> None:
    assert slot_state([]).kind == "write"
    assert slot_state([run_row("done")]).kind == "letter"
    assert slot_state([run_row("invalid")]).kind == "letter"
    assert slot_state([run_row("failed", "retries_exhausted")]).kind == "write"
    two = [run_row("failed", "retries_exhausted", 1), run_row("failed", "truncated", 2)]
    assert (
        slot_state(two) == slot_state(two)
        and slot_state(two).kind == "failed"
        and slot_state(two).run == two[1]
    )
    assert slot_state([*two[:1], run_row("done", run_id=3)]).kind == "letter"
    for stop in ("daily_cap", "out_of_credits", "ledger", "internal"):
        assert slot_state([run_row("failed", stop)]).kind == "write"
    assert slot_state([run_row("cancelled"), run_row("running")]).kind == "write"
    for lasting in ("refusal", "provider_error"):
        assert slot_state([run_row("failed", lasting)]).kind == "failed"
    # Stop failures do not use up the retry.
    assert slot_state([run_row("failed", "daily_cap"), run_row("failed", "interrupted")]).kind == "write"


def test_the_slot_log_skips_broken_lines(tmp_path: Path) -> None:
    path = tmp_path / "letters.jsonl"
    log = SlotLog.load(path)
    log.append(SlotEntry(1, A, "pv", RETRIEVAL, 10))
    with path.open("a") as fh:
        fh.write('{"vacancy_id": 2, "model"')
    again = SlotLog.load(path)
    assert again.skipped == 1 and again.run_ids(1, A, "pv", RETRIEVAL) == [10]
    assert again.run_ids(1, A, "pv", {**RETRIEVAL, "k": 8}) == []
    again.append(SlotEntry(2, B, "pv", RETRIEVAL, 11))
    assert SlotLog.load(path).run_ids(2, B, "pv", RETRIEVAL) == [11]


# --- the list -------------------------------------------------------------------------------------------


async def pool_vacancy(
    db: AsyncEngine,
    company: str,
    days_ago: int,
    *,
    fit: str = "high",
    decision: str = "yes",
    sha: str = "profile1",
    raw: str = "We build things.",
) -> int:
    now = datetime.now(UTC)
    async with db.begin() as conn:
        board = await conn.scalar(
            text(
                "INSERT INTO boards (source, org) VALUES ('greenhouse', 'acme')"
                " ON CONFLICT (source, org) DO UPDATE SET org = excluded.org RETURNING id"
            )
        )
        vacancy: int = await conn.scalar(
            text(
                "INSERT INTO vacancies (board_id, source_job_id, url, title, company, location_raw, raw_text,"
                " raw_payload, content_hash, dedup_key, first_seen_at, last_seen_at) VALUES (:b, :j, 'https://x',"
                " 'Engineer', :c, 'Remote', :r, '{}'::jsonb, 'h', :d, :t, :t) RETURNING id"
            ),
            {
                "b": board,
                "j": f"{company}-{days_ago}-{fit}-{decision}-{sha}",
                "d": f"d-{company}-{days_ago}-{fit}-{decision}-{sha}",
                "c": company,
                "r": raw,
                "t": now - timedelta(days=days_ago),
            },
        )
        for step, result in (
            ("eligibility_llm", {"decision": decision}),
            ("fit", {"fit": fit, "profile_sha": sha}),
        ):
            await conn.execute(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result) VALUES"
                    " (:v, :s, :h, 'done', CAST(:r AS jsonb))"
                ),
                {"v": vacancy, "s": step, "h": f"h-{step}", "r": json.dumps(result)},
            )
    return vacancy


def test_the_pool_is_eligible_high_fit_vacancies_under_the_current_profile(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        newest = await pool_vacancy(db, "Northwind", 1)
        unclear = await pool_vacancy(db, "Contoso", 2, decision="unclear")
        await pool_vacancy(db, "Fabrikam", 3, decision="no")
        await pool_vacancy(db, "Tailspin Toys", 4, fit="low")
        await pool_vacancy(db, "Initech", 5, sha="profile0")
        await pool_vacancy(db, "Umbrella", 6, raw="")
        refit = await pool_vacancy(db, "Hooli", 7, fit="low")
        async with db.begin() as conn:  # a later fit run of the same vacancy wins
            await conn.execute(
                text(
                    "INSERT INTO step_runs (vacancy_id, step, input_hash, status, result) VALUES"
                    " (:v, 'fit', 'h-fit-2', 'done', CAST(:r AS jsonb))"
                ),
                {"v": refit, "r": json.dumps({"fit": "high", "profile_sha": "profile1"})},
            )
        found = await pool(make_sessionmaker(db), "profile1")
        assert [v.id for v in found] == [newest, unclear, refit]
        assert found[0].company == "Northwind" and not found[0].closed

    async def run() -> None:
        db = engine_for(db_url)
        try:
            await reset(db)
            await scenario(db)
        finally:
            await db.dispose()

    asyncio.run(run())


def test_a_company_with_an_application_folder_is_left_out() -> None:
    folders = ["northwind-senior-fullstack", "contoso", "acmecorp-backend"]
    assert company_slug("Northwind Traders, Inc.") == "northwind-traders-inc"
    assert has_folder("Northwind", folders) and has_folder("Contoso", folders)
    # Folders name the company by its first word: "Northwind Traders, Inc." is the northwind folder's company.
    assert has_folder("Northwind Traders, Inc.", folders) and has_folder("Contoso Ltd", folders)
    assert not has_folder("Acme", folders)  # first words are compared whole
    assert not has_folder("Компания", folders)  # no slug: never matches
    assert not has_folder("Fabrikam Northwind", folders)


def test_the_list_takes_the_newest_without_a_folder_and_honours_exclusions(tmp_path: Path) -> None:
    from job_radar.letters.evaluate import PoolVacancy

    now = datetime.now(UTC)
    vacancies = [PoolVacancy(i, now - timedelta(days=i), "Eng", f"Firm{i} Ltd", False) for i in range(1, 8)]
    selection = select_list(vacancies, ["firm2-backend"], size=3, exclude=frozenset({4}))
    assert [v.id for v in selection.picked] == [1, 3, 5]
    assert [v.id for v in selection.with_folder] == [2] and [v.id for v in selection.excluded] == [4]
    assert selection.pool == 7

    path = tmp_path / "vacancies.json"
    freeze(path, selection, profile_sha="profile1")
    assert load_frozen(path) == [1, 3, 5]
    # A later pool does not change the frozen list, and the list is never overwritten.
    later = select_list([PoolVacancy(99, now, "Eng", "New Co", False), *vacancies], [], size=3)
    with pytest.raises(FrozenListError, match="frozen"):
        freeze(path, later, profile_sha="profile1")
    assert load_frozen(path) == [1, 3, 5]
    with pytest.raises(FrozenListError, match="letter pool --freeze"):
        load_frozen(tmp_path / "missing.json")
    (tmp_path / "twice.json").write_text('{"vacancy_ids": [1, 1]}')
    with pytest.raises(FrozenListError, match="twice"):
        load_frozen(tmp_path / "twice.json")


def test_the_eval_writes_only_the_frozen_vacancies(db_url: str, tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        frozen = tmp_path / "vacancies.json"
        frozen.write_text(json.dumps({"vacancy_ids": h.ids[:2]}))
        h.ids = load_frozen(frozen)
        await add_vacancies_more(h.db)
        await h.run()
        assert {v for v, _ in h.writer.calls} == set(load_frozen(frozen))

    check(db_url, 3, scenario)


async def add_vacancies_more(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        board = await conn.scalar(text("SELECT id FROM boards LIMIT 1"))
        await conn.execute(
            text(
                "INSERT INTO vacancies (board_id, source_job_id, url, title, company, location_raw, raw_text,"
                " raw_payload, content_hash, dedup_key, first_seen_at, last_seen_at) VALUES (:b, 'job-late',"
                " 'https://x', 'Engineer', 'Late', 'Remote', 'Text.', '{}'::jsonb, 'h', 'd-late', now(),"
                " now())"
            ),
            {"b": board},
        )
