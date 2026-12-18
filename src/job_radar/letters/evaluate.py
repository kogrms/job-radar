"""The letter eval (docs/specs/week-4.md, PR 19d): two letter models on a frozen list of vacancies, every
line judged, the unsupported-claim rate per model.

- **The list.** The pool is eligible vacancies (`yes` or `unclear`) whose latest fit run is `high` under the
  current profile, newest first. A vacancy whose company already has an application folder is out: its
  folder is in the index. `letter pool --freeze` writes the 20 picked ids to the private dir; the eval uses
  that file as is, so a vacancy added to the pool later never enters.
- **Slots.** Each (vacancy, model) is a slot, written in pair order (A1, B1, A2, B2, ...) and judged right
  after its pair, so a stop leaves complete pairs. The runs of every slot go to `letters.jsonl` in the private
  dir, so a rerun (the next day, under the cap) reuses letters of the same model, prompt version and retrieval
  and pays only for what is missing. A run failed on a transient cause is retried once, in its slot; the cap,
  an empty balance or a ledger error stops the eval; a refusal or another failure stays and is reported.
- **Budget.** A letter is a dozen calls of unknown size, so the check before a letter is an estimate: 1.5
  times the costliest letter of that model so far (a prior before the first). The eval's share of the daily
  cap is the hard stop. Judge calls are checked against their upper bound, as in the retrieval eval.
"""

import json
import re
import statistics
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.letters.agent import LetterRefused
from job_radar.letters.judge import BAD, BATCH, JudgeLine, LetterLine, LineJudgments, labels_of
from job_radar.letters.judge import letter_lines as split_lines
from job_radar.letters.rate import (
    ModelChoice,
    Tally,
    choose_model,
    cluster_interval,
    nearest_rank,
    pooled_rate,
    tally,
)
from job_radar.llm.client import MAX_ATTEMPTS
from job_radar.llm.ledger import DailyCapReached, LedgerError
from job_radar.llm.pricing import estimate_usd
from job_radar.llm.provider import LLMPermanentError, LLMTransientError
from job_radar.models import LetterRun, LLMCall

FROZEN_FILE = "vacancies.json"
SLOTS_FILE = "letters.jsonl"
LABELS_FILE = "judgments.jsonl"
LIST_SIZE = 20
# A run failed on one of these is retried once in its slot; on these the eval stops and the slot stays open.
# `internal` is a bug or a database error: fix it, then rerun, and the slot is written again.
TRANSIENT = frozenset({"retries_exhausted", "interrupted", "truncated"})
STOP_CLASSES = frozenset({"daily_cap", "out_of_credits", "ledger", "internal"})
JUDGE_STOPS = (DailyCapReached, LLMTransientError, LLMPermanentError, LedgerError)
RUN_MARGIN = 1.5
# Before the first letter of a model: a run of 8 turns of 5,000 input tokens and 750 output tokens each.
PRIOR_INPUT_TOKENS = 40_000
PRIOR_OUTPUT_TOKENS = 6_000

POOL_SQL = """
WITH f AS (
    SELECT DISTINCT ON (vacancy_id) vacancy_id, result FROM step_runs
    WHERE step = 'fit' AND status = 'done' ORDER BY vacancy_id, id DESC
), e AS (
    SELECT DISTINCT ON (vacancy_id) vacancy_id, result->>'decision' AS decision FROM step_runs
    WHERE step = 'eligibility_llm' AND status = 'done' ORDER BY vacancy_id, id DESC
)
SELECT v.id, v.first_seen_at, v.title, v.company, v.closed_at IS NOT NULL AS closed
FROM f JOIN e USING (vacancy_id) JOIN vacancies v ON v.id = f.vacancy_id
WHERE f.result->>'fit' = 'high' AND f.result->>'profile_sha' = :sha AND e.decision IN ('yes', 'unclear')
  AND coalesce(v.raw_text, '') != ''
ORDER BY v.first_seen_at DESC, v.id DESC
"""


class FrozenListError(ValueError):
    pass


class WriteError(RuntimeError):
    """The writer's run raised after its row existed (a bug or a database error); the agent marked the run
    failed with class `internal`. Carries the run id, so the slot records it."""

    def __init__(self, run_id: int, cause: BaseException) -> None:
        super().__init__(f"run {run_id}: {type(cause).__name__}")
        self.run_id = run_id
        self.cause = cause


# --- the list -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PoolVacancy:
    id: int
    first_seen_at: datetime
    title: str
    company: str
    closed: bool


async def pool(sessionmaker: async_sessionmaker[AsyncSession], profile_sha: str) -> list[PoolVacancy]:
    """The eval's pool, newest first."""
    async with sessionmaker() as session:
        rows = await session.execute(text(POOL_SQL), {"sha": profile_sha})
    return [PoolVacancy(int(r.id), r.first_seen_at, r.title, r.company, bool(r.closed)) for r in rows]


def company_slug(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-")


def has_folder(company: str, folders: list[str]) -> bool:
    """A folder name starts with the first word of the company's slug: folders are `<company>-<role>` with the
    company shortened to one word, so "Northwind Fund, Inc." is the company of `northwind-ai-engineer`. A
    company sharing only a first word is left out too, which costs a vacancy, never a leak."""
    slug = company_slug(company)
    word = slug.split("-")[0]
    return bool(word) and any(f.split("-")[0] == word for f in folders)


@dataclass(frozen=True)
class Selection:
    picked: list[PoolVacancy]
    with_folder: list[PoolVacancy]
    excluded: list[PoolVacancy]  # by the owner (--exclude)
    pool: int


def select_list(
    vacancies: list[PoolVacancy],
    folders: list[str],
    *,
    size: int = LIST_SIZE,
    exclude: frozenset[int] = frozenset(),
) -> Selection:
    """The `size` newest vacancies of the pool without an application folder and not excluded."""
    with_folder = [v for v in vacancies if has_folder(v.company, folders)]
    excluded = [v for v in vacancies if v.id in exclude and v not in with_folder]
    rest = [v for v in vacancies if v not in with_folder and v.id not in exclude]
    return Selection(rest[:size], with_folder, excluded, len(vacancies))


def freeze(path: Path, selection: Selection, *, profile_sha: str) -> None:
    """Write the list once; a frozen list is never overwritten."""
    payload = {
        "frozen_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "profile_sha": profile_sha,
        "pool": selection.pool,
        "with_folder": len(selection.with_folder),
        "excluded": [v.id for v in selection.excluded],
        "vacancy_ids": [v.id for v in selection.picked],
    }
    try:
        with path.open("x", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=1) + "\n")
    except FileExistsError:
        raise FrozenListError(
            f"{path} exists: the list is frozen (move the file away to pick again)"
        ) from None


def load_frozen(path: Path) -> list[int]:
    try:
        ids = json.loads(path.read_text(encoding="utf-8"))["vacancy_ids"]
        out = [int(i) for i in ids]
    except FileNotFoundError:
        raise FrozenListError(f"{path} does not exist: run `job-radar letter pool --freeze` first") from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FrozenListError(f"{path}: not a frozen list ({type(exc).__name__})") from exc
    if len(set(out)) != len(out):
        raise FrozenListError(f"{path}: a vacancy is listed twice")
    return out


# --- slots ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotEntry:
    vacancy_id: int
    model: str
    prompt_version: str
    retrieval: dict[str, Any]
    run_id: int


@dataclass
class SlotLog:
    """The runs of every slot, in the order they were written. A line that does not parse is skipped and
    counted; its slot is written again."""

    path: Path | None
    entries: list[SlotEntry] = field(default_factory=list)
    skipped: int = 0
    _ends_open: bool = False

    @classmethod
    def load(cls, path: Path | None) -> "SlotLog":
        log = cls(path)
        if path is None or not path.exists():
            return log
        content = path.read_text(encoding="utf-8")
        log._ends_open = bool(content) and not content.endswith("\n")
        for line in content.split("\n"):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                entry = SlotEntry(
                    int(item["vacancy_id"]),
                    str(item["model"]),
                    str(item["prompt_version"]),
                    dict(item["retrieval"]),
                    int(item["run_id"]),
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                log.skipped += 1
                continue
            log.entries.append(entry)
        return log

    def append(self, entry: SlotEntry) -> None:
        self.entries.append(entry)
        if self.path is None:
            return
        line = {
            "vacancy_id": entry.vacancy_id,
            "model": entry.model,
            "prompt_version": entry.prompt_version,
            "retrieval": entry.retrieval,
            "run_id": entry.run_id,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(("\n" if self._ends_open else "") + json.dumps(line) + "\n")
        self._ends_open = False

    def run_ids(
        self, vacancy_id: int, model: str, prompt_version: str, retrieval: dict[str, Any]
    ) -> list[int]:
        return [
            e.run_id
            for e in self.entries
            if (e.vacancy_id, e.model, e.prompt_version, e.retrieval)
            == (vacancy_id, model, prompt_version, retrieval)
        ]


@dataclass(frozen=True)
class RunRow:
    id: int
    vacancy_id: int
    model: str
    status: str
    error_class: str | None
    text: str | None
    first_text: str | None
    evidence: dict[int, str]  # every chunk the run's searches returned -> the text the model saw
    searches: int
    latency_s: float | None
    cost_usd: float


async def load_runs(sessionmaker: async_sessionmaker[AsyncSession], ids: list[int]) -> dict[int, RunRow]:
    if not ids:
        return {}
    async with sessionmaker() as session:
        runs = (await session.scalars(select(LetterRun).where(LetterRun.id.in_(ids)))).all()
        sums = await session.execute(
            select(LLMCall.letter_run_id, func.coalesce(func.sum(LLMCall.cost_usd), 0))
            .where(LLMCall.letter_run_id.in_(ids))
            .group_by(LLMCall.letter_run_id)
        )
        costs = {run_id: float(total or 0) for run_id, total in sums if run_id is not None}
    out = {}
    for run in runs:
        evidence = {int(c["id"]): str(c["text"]) for s in run.searches or [] for c in s.get("chunks", [])}
        latency = (run.finished_at - run.created_at).total_seconds() if run.finished_at else None
        out[run.id] = RunRow(
            run.id,
            run.vacancy_id,
            run.model,
            run.status,
            run.error_class,
            run.text,
            run.first_text,
            evidence,
            len(run.searches or []),
            latency,
            float(costs.get(run.id, 0) or 0),
        )
    return out


@dataclass(frozen=True)
class SlotState:
    kind: str  # "letter" (a done or invalid run), "failed" (stays failed), "write" (needs a run)
    run: RunRow | None = None


def slot_state(runs: list[RunRow]) -> SlotState:
    """The slot's state from its runs, oldest first: the first letter wins; a second transient failure, a
    refusal or another failure ends the slot; a run stopped by the cap, credits, the ledger or Ctrl-C leaves
    it open."""
    transient = 0
    for run in runs:
        if run.status in ("done", "invalid"):
            return SlotState("letter", run)
        if run.status != "failed":
            continue  # cancelled, or still running
        if run.error_class in TRANSIENT:
            transient += 1
            if transient >= 2:
                return SlotState("failed", run)
            continue
        if run.error_class in STOP_CLASSES:
            continue
        return SlotState("failed", run)
    return SlotState("write")


# --- the run --------------------------------------------------------------------------------------------

Writer = Callable[[int, str], Awaitable[int]]  # (vacancy id, model) -> the letter run's id


class Judge(Protocol):
    model: str
    prompt_version: str
    cost_usd: float

    def call_usd(self, lines: list[JudgeLine]) -> float: ...

    async def judge(self, lines: list[JudgeLine]) -> list[str]: ...


@dataclass(frozen=True)
class EvalConfig:
    vacancy_ids: list[int]
    models: tuple[str, str]
    prompt_version: str
    retrieval: dict[str, Any]


@dataclass
class RunOutcome:
    stopped: str | None = None
    refused: dict[int, str] = field(default_factory=dict)  # vacancy -> why the agent refused it
    written: list[int] = field(default_factory=list)  # run ids this invocation wrote
    letters_usd: float = 0.0
    judge_usd: float = 0.0
    judged_now: int = 0  # lines this invocation judged

    @property
    def cost_usd(self) -> float:
        return self.letters_usd + self.judge_usd


def prior_usd(model: str) -> float:
    return estimate_usd(model, input_tokens=PRIOR_INPUT_TOKENS, output_tokens=PRIOR_OUTPUT_TOKENS)


async def run_letter_eval(
    sessionmaker: async_sessionmaker[AsyncSession],
    config: EvalConfig,
    *,
    write: Writer,
    judge: Judge,
    judgments: LineJudgments,
    slots: SlotLog,
    budget_usd: float,
    prior: Callable[[str], float] = prior_usd,
) -> RunOutcome:
    if (judgments.model, judgments.prompt_version) != (judge.model, judge.prompt_version):
        raise ValueError("the judge needs the labels of the same model and prompt version")
    outcome = RunOutcome()
    judge_start = judge.cost_usd

    def spent() -> float:
        return outcome.letters_usd + judge.cost_usd - judge_start

    async def runs_of(vacancy_id: int, model: str) -> list[RunRow]:
        ids = slots.run_ids(vacancy_id, model, config.prompt_version, config.retrieval)
        rows = await load_runs(sessionmaker, ids)
        return [rows[i] for i in ids if i in rows]

    costliest: dict[str, float] = {}
    known = await load_runs(sessionmaker, [e.run_id for e in slots.entries])
    for run in known.values():
        if run.status in ("done", "invalid"):
            costliest[run.model] = max(costliest.get(run.model, 0.0), run.cost_usd)

    async def fill(vacancy_id: int, model: str) -> SlotState | None:
        """Write the slot until it holds a letter or a lasting failure; None when the eval must stop."""
        while True:
            state = slot_state(await runs_of(vacancy_id, model))
            if state.kind != "write":
                return state
            estimate = RUN_MARGIN * costliest[model] if model in costliest else prior(model)
            if spent() + estimate > budget_usd:
                outcome.stopped = f"budget ${budget_usd:.2f} reached before vacancy {vacancy_id} ({model})"
                return None
            try:
                run_id = await write(vacancy_id, model)
            except LetterRefused as exc:
                outcome.refused[vacancy_id] = str(exc)
                return SlotState("failed")
            except WriteError as exc:
                run_id = exc.run_id  # recorded below; its `internal` class stops the eval
            slots.append(SlotEntry(vacancy_id, model, config.prompt_version, config.retrieval, run_id))
            outcome.written.append(run_id)
            run = (await load_runs(sessionmaker, [run_id]))[run_id]
            outcome.letters_usd += run.cost_usd
            if run.status in ("done", "invalid"):
                costliest[model] = max(costliest.get(model, 0.0), run.cost_usd)
            if run.status == "failed" and run.error_class in STOP_CLASSES:
                outcome.stopped = f"{run.error_class} in vacancy {vacancy_id} ({model}): run {run.id}"
                return None

    async def judge_letter(run: RunRow) -> bool:
        """Judge every line of the letter and its first pass the label file lacks; False when stopped."""
        pending: dict[str, JudgeLine] = {}
        for body in (run.text, run.first_text or run.text):
            for line in split_lines(body or "", run.evidence):
                jl = line.judge_line
                if jl is not None and judgments.get(jl.key) is None:
                    pending.setdefault(jl.key, jl)
        items = list(pending.values())
        for start in range(0, len(items), BATCH):
            batch = items[start : start + BATCH]
            if spent() + judge.call_usd(batch) * MAX_ATTEMPTS > budget_usd:
                outcome.stopped = f"budget ${budget_usd:.2f} reached while judging run {run.id}"
                return False
            try:
                labels = await judge.judge(batch)
            except JUDGE_STOPS as exc:
                outcome.stopped = f"{type(exc).__name__} while judging run {run.id}: {exc}"
                return False
            for jl, label in zip(batch, labels, strict=True):
                judgments.put(jl.key, label, run_id=run.id)
            outcome.judged_now += len(batch)
        return True

    try:
        for vacancy_id in config.vacancy_ids:
            states: list[SlotState] = []
            for model in config.models:
                state = await fill(vacancy_id, model)
                if state is None:
                    return outcome
                states.append(state)
                if state.kind == "failed":
                    break  # the pair can never complete: the other letter is neither written nor judged
            if any(state.kind != "letter" for state in states):
                continue
            for state in states:
                if state.run is not None and not await judge_letter(state.run):
                    return outcome
        return outcome
    finally:
        outcome.judge_usd = judge.cost_usd - judge_start


# --- the report -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Letter:
    vacancy_id: int
    model: str
    run: RunRow
    final: list[LetterLine]
    first: list[LetterLine]
    final_labels: list[str | None]
    first_labels: list[str | None]
    slot_cost_usd: float  # every run of the slot, failed attempts included

    @property
    def judged(self) -> bool:
        return None not in self.final_labels and None not in self.first_labels

    @property
    def final_tally(self) -> Tally:
        return tally([x for x in self.final_labels if x is not None])

    @property
    def first_tally(self) -> Tally:
        return tally([x for x in self.first_labels if x is not None])


@dataclass(frozen=True)
class ModelStats:
    model: str
    letters: int
    final_rate: float | None
    final_interval: tuple[float, float] | None
    first_rate: float | None
    first_interval: tuple[float, float] | None
    claims_per_letter: float
    under_two_claims: int
    no_claim_share: float
    invalid: int
    searches_per_letter: float
    p50_s: float | None
    p95_s: float | None
    cost_usd: float

    @property
    def cost_per_letter(self) -> float:
        return self.cost_usd / self.letters if self.letters else 0.0


@dataclass
class LetterEvalReport:
    vacancies: int
    models: tuple[str, str]
    pairs: list[int]  # vacancies whose two letters are written and fully judged
    stats: list[ModelStats]
    choice: ModelChoice | None
    letters: list[Letter]  # every letter of the list, judged or not
    failed: list[tuple[int, str, str]]  # (vacancy, model, error class) of slots that stay failed
    open_slots: int  # slots with no letter and no lasting failure
    refused: dict[int, str]
    outcome: RunOutcome | None = None

    @property
    def partial(self) -> bool:
        return len(self.pairs) < self.vacancies

    def unpaired(self, model: str) -> int:
        """Letters of the model outside the complete pairs (the other letter is missing or not judged)."""
        return sum(1 for x in self.letters if x.model == model and x.vacancy_id not in self.pairs)


def model_stats(model: str, letters: list[Letter]) -> ModelStats:
    finals = [x.final_tally for x in letters]
    firsts = [x.first_tally for x in letters]
    lines = sum(t.lines for t in finals)
    latencies = [x.run.latency_s for x in letters if x.run.latency_s is not None]
    return ModelStats(
        model=model,
        letters=len(letters),
        final_rate=pooled_rate(finals),
        final_interval=cluster_interval(finals),
        first_rate=pooled_rate(firsts),
        first_interval=cluster_interval(firsts),
        claims_per_letter=statistics.fmean(t.claims for t in finals) if finals else 0.0,
        under_two_claims=sum(1 for t in finals if t.claims < 2),
        no_claim_share=sum(t.no_claim for t in finals) / lines if lines else 0.0,
        invalid=sum(1 for x in letters if x.run.status == "invalid"),
        searches_per_letter=statistics.fmean(x.run.searches for x in letters) if letters else 0.0,
        p50_s=nearest_rank(latencies, 0.5),
        p95_s=nearest_rank(latencies, 0.95),
        cost_usd=sum(x.slot_cost_usd for x in letters),
    )


async def build_report(
    sessionmaker: async_sessionmaker[AsyncSession],
    config: EvalConfig,
    *,
    slots: SlotLog,
    judgments: LineJudgments,
    refused: dict[int, str] | None = None,
) -> LetterEvalReport:
    """The table from what the slots and the label file hold now: per model over the complete pairs only, so
    both columns cover the same vacancies."""
    refused = dict(refused or {})
    ids = [
        i
        for v in config.vacancy_ids
        for m in config.models
        for i in slots.run_ids(v, m, config.prompt_version, config.retrieval)
    ]
    rows = await load_runs(sessionmaker, ids)
    letters: list[Letter] = []
    failed: list[tuple[int, str, str]] = []
    open_slots = 0
    by_slot: dict[tuple[int, str], Letter] = {}
    for vacancy_id in config.vacancy_ids:
        states = {}
        for model in config.models:
            run_ids = slots.run_ids(vacancy_id, model, config.prompt_version, config.retrieval)
            slot_runs = [rows[i] for i in run_ids if i in rows]
            states[model] = (slot_state(slot_runs), sum(r.cost_usd for r in slot_runs))
        # A slot left unwritten because its pair's other slot failed is skipped with it, not open.
        pair_failed = vacancy_id in refused or any(st.kind == "failed" for st, _ in states.values())
        for model, (state, cost) in states.items():
            if state.kind == "letter" and state.run is not None:
                run = state.run
                final = split_lines(run.text or "", run.evidence)
                first = split_lines(run.first_text or run.text or "", run.evidence)
                letter = Letter(
                    vacancy_id,
                    model,
                    run,
                    final,
                    first,
                    labels_of(final, judgments),
                    labels_of(first, judgments),
                    cost,
                )
                letters.append(letter)
                by_slot[(vacancy_id, model)] = letter
            elif state.kind == "failed" and state.run is not None:
                failed.append((vacancy_id, model, state.run.error_class or state.run.status))
            elif not pair_failed:
                open_slots += 1
    a, b = config.models
    pairs = [
        v
        for v in config.vacancy_ids
        if (v, a) in by_slot and (v, b) in by_slot and by_slot[(v, a)].judged and by_slot[(v, b)].judged
    ]
    paired = {m: [by_slot[(v, m)] for v in pairs] for m in config.models}
    stats = [model_stats(m, paired[m]) for m in config.models]
    choice = None
    if pairs:
        choice = choose_model(
            config.models,
            [x.final_tally for x in paired[a]],
            [x.final_tally for x in paired[b]],
            stats[0].cost_per_letter,
            stats[1].cost_per_letter,
        )
    return LetterEvalReport(
        vacancies=len(config.vacancy_ids),
        models=config.models,
        pairs=pairs,
        stats=stats,
        choice=choice,
        letters=letters,
        failed=failed,
        open_slots=open_slots,
        refused=refused,
    )


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _interval(value: tuple[float, float] | None) -> str:
    return "n/a" if value is None else f"[{value[0]:.1%}, {value[1]:.1%}]"


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f}s"


def report_lines(report: LetterEvalReport) -> list[str]:
    """Aggregates only, never letter or chunk text."""
    lines = [
        f"{report.vacancies} vacancies x {len(report.models)} letter models; complete pairs (both letters"
        f" written and judged): {len(report.pairs)}" + (" — partial" if report.partial else ""),
        "rate = (partly + unsupported + uncited_claim) / lines that are not no_claim, pooled over letters;"
        " 95% interval by a cluster bootstrap over letters",
        "it measures support by the indexed text, not truth; the judge is the same vendor as both letter"
        " models, and it is not yet validated (owner's check: `letter judge-check`)",
    ]
    for s in report.stats:
        lines += [
            f"{s.model}: {s.letters} letters",
            f"  final rate {_pct(s.final_rate)} {_interval(s.final_interval)};"
            f" first pass {_pct(s.first_rate)} {_interval(s.first_interval)}",
            f"  claims per letter {s.claims_per_letter:.1f}; letters with fewer than 2 claims"
            f" {s.under_two_claims}; no_claim share {s.no_claim_share:.0%}; invalid runs {s.invalid}",
            f"  searches per letter {s.searches_per_letter:.1f}; latency p50 {_seconds(s.p50_s)},"
            f" p95 {_seconds(s.p95_s)}; cost ${s.cost_usd:.4f} (${s.cost_per_letter:.4f} a letter)",
        ]
        if unpaired := report.unpaired(s.model):
            lines.append(f"  {unpaired} more letters outside the complete pairs, not in the table")
    if report.pairs and len(report.pairs) < 20:
        lines.append(f"with {len(report.pairs)} pairs the interval is wide (about ±10 points at 20 letters)")
    for vacancy_id, model, error_class in report.failed:
        lines.append(f"failed slot: vacancy {vacancy_id}, {model}: {error_class}")
    for vacancy_id, why in report.refused.items():
        lines.append(f"refused: vacancy {vacancy_id}: {why}")
    if report.open_slots:
        lines.append(f"slots not written yet: {report.open_slots}; rerun to continue")
    if report.choice:
        c = report.choice
        diff = ""
        if c.interval is not None:
            lo, hi = c.interval
            diff = f"; final rate {report.models[0]} minus {report.models[1]} [{lo:+.1%}, {hi:+.1%}]"
        lines.append(f"model rule (final rate, then cost): {c.chosen} — {c.reason}{diff}")
    else:
        lines.append("model rule: no complete pair yet")
    if report.outcome is not None:
        o = report.outcome
        lines.append(
            f"this run: {len(o.written)} letters written, {o.judged_now} lines judged;"
            f" letters ${o.letters_usd:.4f}, judge ${o.judge_usd:.4f}"
        )
        if o.stopped:
            lines.append(f"stopped: {o.stopped}")
    return lines


def letter_details(report: LetterEvalReport) -> list[dict[str, Any]]:
    """Per letter, for the private dir: its lines with their labels."""
    out = []
    for x in report.letters:
        out.append(
            {
                "vacancy_id": x.vacancy_id,
                "model": x.model,
                "run_id": x.run.id,
                "status": x.run.status,
                "in_table": x.vacancy_id in report.pairs,
                "searches": x.run.searches,
                "cost_usd": round(x.run.cost_usd, 6),
                "latency_s": x.run.latency_s,
                "final": [
                    {"line": line.text, "label": label, "by": "code" if line.code_label else "judge"}
                    for line, label in zip(x.final, x.final_labels, strict=True)
                ],
                "first": [
                    {"line": line.text, "label": label, "by": "code" if line.code_label else "judge"}
                    for line, label in zip(x.first, x.first_labels, strict=True)
                ],
            }
        )
    return out


def bad_count(letter: Letter) -> int:
    """The judge's non-supported verdicts on the final text; code-labelled lines are left out (the owner's
    sheet does not show them)."""
    return sum(
        1
        for line, label in zip(letter.final, letter.final_labels, strict=True)
        if line.judge_line is not None and label in BAD
    )
