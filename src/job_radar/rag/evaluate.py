"""The retrieval eval (docs/specs/week-4.md, PR 19b): both strategies x four methods over the private question
set, the 2 x 4 table, and the default rule.

A chunk states a fact when it hits one of the fact's gold quotes or when the judge says so (rag/judge.py). The
judge reads every chunk a row returns in its top K, once per question; its labels are kept, so a rerun pays
only for chunks it has not seen. The free rows run and are judged first, the rerank rows after, so a budget
or cap stop only ever cuts rerank rows. Rerank rows run several times (an LLM call is not deterministic) and
report the mean and the range. The eval refuses a stale or partial index: gold offsets are taken from the
current sources, so the index must hold exactly those texts."""

import hashlib
import statistics
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.llm.client import MAX_ATTEMPTS
from job_radar.llm.ledger import DailyCapReached, LedgerError
from job_radar.llm.pricing import estimate_tokens, estimate_usd
from job_radar.llm.provider import LLMPermanentError, LLMTransientError
from job_radar.models import RAG_STRATEGIES, RagChunk, RagDocument
from job_radar.rag.embed import Embedder
from job_radar.rag.evalset import Question
from job_radar.rag.index import INDEX_VERSION
from job_radar.rag.judge import (
    BATCH,
    RETRY_EXTRA_TOKENS,
    Judgments,
    fact_wordings,
    passage_key,
    question_key,
)
from job_radar.rag.judge import INSTRUCTIONS as JUDGE_INSTRUCTIONS
from job_radar.rag.metrics import (
    PAID_METHOD,
    Choice,
    Row,
    Span,
    choose,
    precision_at,
    quote_facts,
    recall_at,
    reciprocal_rank,
)
from job_radar.rag.rerank import LLMReranker
from job_radar.rag.search import CANDIDATES, METHODS, RERANK_TOP, Found, Retriever

K = 10
# An upper bound per rerank call: RERANK_TOP passages of at most ~1,400 characters, the instructions, the
# output limit. Used for the preview and the budget check, never for billing.
RERANK_INPUT_TOKENS = RERANK_TOP * 700 + 600
# The same bound for any judge attempt: the instructions, a question, up to 3 facts of 3 wordings of 400
# characters, BATCH passages with their tags, and a retry's rejected answer and note.
JUDGE_INPUT_TOKENS = estimate_tokens(JUDGE_INSTRUCTIONS) + 200 + 9 * 210 + BATCH * 720 + RETRY_EXTRA_TOKENS
STOPS = (DailyCapReached, LLMTransientError, LLMPermanentError, LedgerError)

RowKey = tuple[str, str]  # (strategy, method)


class StaleIndex(RuntimeError):
    """The index does not hold the current text of a document the eval needs."""


class Judge(Protocol):
    model: str
    prompt_version: str
    max_output_tokens: int
    cost_usd: float

    def call_usd(self, question: str, facts: list[list[str]], passages: list[str]) -> float: ...

    async def judge(
        self, question: str, facts: list[list[str]], passages: list[str]
    ) -> list[frozenset[int]]: ...


@dataclass
class EvalReport:
    rows: list[Row]
    choice: Choice | None
    cost_usd: float
    stopped: str | None = None
    pool: int = 0  # distinct (question, passage) pairs the rows returned
    judged_now: int = 0  # of them, judged by this run (the rest came from the label file)
    gold_facts: int = 0  # facts stated by gold-quote hits among judged pairs
    gold_agreed: int = 0  # of them, also marked by the judge: its sensitivity on known positives
    details: list[dict[str, Any]] = field(default_factory=list)  # per question, row and run


def rerank_call_usd(model: str, max_output_tokens: int) -> float:
    return estimate_usd(model, input_tokens=RERANK_INPUT_TOKENS, output_tokens=max_output_tokens)


def judge_call_usd(model: str, max_output_tokens: int) -> float:
    return estimate_usd(
        model, input_tokens=JUDGE_INPUT_TOKENS + max_output_tokens, output_tokens=max_output_tokens
    )


def preview_usd(
    questions: list[Question],
    *,
    embed_model: str,
    rerank_model: str,
    rerank_max_output: int,
    runs: int,
    judge_model: str | None = None,
    judge_max_output: int = 2000,
) -> tuple[float, float]:
    """Upper bounds of the eval's spend, printed before it runs: (embeddings and rerank, judging with an empty
    label file). Every row returns at most K chunks per question."""
    embed = estimate_usd(
        embed_model, input_tokens=sum(estimate_tokens(q.text) for q in questions), output_tokens=0
    )
    calls = len(questions) * len(RAG_STRATEGIES) * runs
    search = embed + calls * MAX_ATTEMPTS * rerank_call_usd(rerank_model, rerank_max_output)
    if judge_model is None:
        return search, 0.0
    # Each stage (free rows, then rerank runs) batches its own new passages: a ceiling per stage.
    free_pairs = len(RAG_STRATEGIES) * (len(METHODS) - 1) * K
    paid_pairs = len(RAG_STRATEGIES) * runs * K
    per_question = -(-free_pairs // BATCH) + -(-paid_pairs // BATCH)
    judge = len(questions) * per_question * MAX_ATTEMPTS * judge_call_usd(judge_model, judge_max_output)
    return search, judge


async def stale_documents(session: AsyncSession, docs: dict[str, str], paths: set[str]) -> list[str]:
    """Paths whose indexed text is not the current masked text (or was made by another index version)."""
    rows = await session.execute(
        select(RagDocument.path, RagDocument.sha256, RagDocument.index_version).where(
            RagDocument.path.in_(paths)
        )
    )
    indexed = {r.path: (r.sha256, r.index_version) for r in rows}
    stale = []
    for path in sorted(paths):
        sha = hashlib.sha256(docs[path].encode()).hexdigest()
        if indexed.get(path) != (sha, INDEX_VERSION):
            stale.append(path)
    return stale


async def run_eval(
    sessionmaker: async_sessionmaker[AsyncSession],
    questions: list[Question],
    docs: dict[str, str],
    *,
    embedder: Embedder,
    reranker: LLMReranker | None,
    budget_usd: float,
    judge: Judge | None = None,
    judgments: Judgments | None = None,
    runs: int = 3,
    methods: tuple[str, ...] = METHODS,
) -> EvalReport:
    """Without a judge, only gold-quote hits count (a lower bound of every metric)."""
    if judge is not None and (
        judgments is None
        or judgments.model != judge.model
        or judgments.prompt_version != judge.prompt_version
    ):
        raise ValueError("a judge needs the labels of the same model and prompt version")
    paths = {q.path for question in questions for fact in question.facts for q in fact.quotes}
    async with sessionmaker() as session:
        stale = await stale_documents(session, docs, paths)
        lengths = {
            r.strategy: float(r.mean)
            for r in await session.execute(
                select(RagChunk.strategy, func.avg(func.length(RagChunk.text)).label("mean")).group_by(
                    RagChunk.strategy
                )
            )
        }
    if stale:
        raise StaleIndex(
            f"{len(stale)} documents of the eval set are not current in the index: run `rag index`"
        )
    for strategy in RAG_STRATEGIES:
        await Retriever(sessionmaker, embedder, embedder.model, strategy, "vector").check_complete()

    def spent() -> float:
        return (
            embedder.cost_usd + (reranker.cost_usd if reranker else 0.0) + (judge.cost_usd if judge else 0.0)
        )

    report = EvalReport(rows=[], choice=None, cost_usd=0.0)
    facts = [fact_wordings(q, docs) for q in questions]
    qkeys = [question_key(q, f) for q, f in zip(questions, facts, strict=True)]
    # Free methods first, for both strategies: a budget or cap stop then only ever cuts rerank rows, never a
    # whole strategy.
    free = [(s, m) for s in RAG_STRATEGIES for m in methods if m != PAID_METHOD]
    paid = [(s, PAID_METHOD) for s in RAG_STRATEGIES] if reranker and PAID_METHOD in methods else []
    retrieved: dict[RowKey, list[list[list[Found]]]] = {}  # row -> complete runs -> per question
    try:
        vectors = await embedder.embed([q.text for q in questions])
    except STOPS as exc:
        report.stopped = f"{type(exc).__name__}: {exc}"
        report.cost_usd = spent()
        return report
    per_call = rerank_call_usd(reranker.model, reranker.max_output_tokens) if reranker else 0.0

    async def retrieve(strategy: str, method: str) -> None:
        rerank = method == PAID_METHOD
        retriever = Retriever(
            sessionmaker, embedder, embedder.model, strategy, method, reranker if rerank else None
        )
        retrieved[(strategy, method)] = []
        for _ in range(runs if rerank else 1):
            found_lists = []
            for question, vector in zip(questions, vectors, strict=True):
                # A rerank call may take MAX_ATTEMPTS attempts (one retry on an invalid answer).
                if rerank and spent() + per_call * MAX_ATTEMPTS > budget_usd:
                    report.stopped = f"budget ${budget_usd:.2f} reached during {strategy} + {method}"
                    return
                try:
                    found_lists.append(await retriever.search(question.text, K, vector=vector))
                except STOPS as exc:
                    report.stopped = f"{type(exc).__name__} during {strategy} + {method}: {exc}"
                    return
            retrieved[(strategy, method)].append(found_lists)

    async def judge_rows(rows: list[RowKey]) -> None:
        """Label every passage the rows returned that the label file does not hold yet."""
        assert judge is not None and judgments is not None
        for i, question in enumerate(questions):
            pending: dict[str, Found] = {}
            for row in rows:
                for found_lists in retrieved.get(row, []):
                    for f in found_lists[i]:
                        key = passage_key(f.embed_text)
                        if key not in pending and judgments.get(qkeys[i], key) is None:
                            pending[key] = f
            items = list(pending.items())
            for start in range(0, len(items), BATCH):
                batch = items[start : start + BATCH]
                passages = [f.embed_text for _, f in batch]
                if spent() + judge.call_usd(question.text, facts[i], passages) * MAX_ATTEMPTS > budget_usd:
                    report.stopped = f"budget ${budget_usd:.2f} reached while judging"
                    return
                try:
                    labels = await judge.judge(question.text, facts[i], passages)
                except STOPS as exc:
                    report.stopped = f"{type(exc).__name__} while judging {question.id}: {exc}"
                    return
                for (key, f), label in zip(batch, labels, strict=True):
                    judgments.put(qkeys[i], key, label, question_id=question.id, chunk_id=f.chunk_id)
                report.judged_now += len(batch)

    for stage in (free, paid):
        for strategy, method in stage:
            if report.stopped:
                break
            await retrieve(strategy, method)
        if judge is not None and not report.stopped:
            await judge_rows(stage)
        if report.stopped:
            break

    def label(i: int, f: Found) -> frozenset[int] | None:
        """What the chunk states; None when the judge has not read it."""
        gold = quote_facts(questions[i], Span(f.path, f.char_start, f.char_end))
        if judgments is None:
            return gold
        judged = judgments.get(qkeys[i], passage_key(f.embed_text))
        return None if judged is None else gold | judged

    n = len(questions)
    pool: dict[tuple[int, str], Found] = {}
    for strategy, method in free + paid:
        n_runs = runs if method == PAID_METHOD else 1
        per_run: list[list[tuple[float, float, float, float, int]]] = []
        for run, found_lists in enumerate(retrieved.get((strategy, method), []), 1):
            results = []
            for i, (question, found) in enumerate(zip(questions, found_lists, strict=True)):
                for f in found:
                    pool.setdefault((i, passage_key(f.embed_text)), f)
                labels = [label(i, f) for f in found]
                detail: dict[str, Any] = {
                    "question": question.id,
                    "strategy": strategy,
                    "method": method,
                    "run": run,
                    "chunk_ids": [f.chunk_id for f in found],
                    "labels": [None if x is None else sorted(x) for x in labels],
                }
                report.details.append(detail)
                if any(x is None for x in labels):
                    continue
                known = [x for x in labels if x is not None]
                nf = len(question.facts)
                r5, r10 = recall_at(known, nf, 5), recall_at(known, nf, K)
                p5, rr = precision_at(known, 5), reciprocal_rank(known)
                tokens = sum(estimate_tokens(f.text) for f in found[:5])
                results.append((r5, r10, p5, rr, tokens))
                detail.update(recall5=r5, recall10=r10, precision5=p5, rr=rr)
            if len(results) == n:
                per_run.append(results)
        if not per_run:  # stopped or unjudged before one full run: listed, marked, never chosen
            report.rows.append(
                Row(strategy, method, [], [], [], [], lengths.get(strategy, 0.0), 0.0, partial=True)
            )
            continue
        report.rows.append(
            Row(
                strategy=strategy,
                method=method,
                recall5=[statistics.fmean(r[i][0] for r in per_run) for i in range(n)],
                recall10=[statistics.fmean(r[i][1] for r in per_run) for i in range(n)],
                precision5=[statistics.fmean(r[i][2] for r in per_run) for i in range(n)],
                rr=[statistics.fmean(r[i][3] for r in per_run) for i in range(n)],
                mean_chunk_chars=lengths.get(strategy, 0.0),
                mean_top5_tokens=statistics.fmean(x[4] for r in per_run for x in r),
                run_recall5=[statistics.fmean(x[0] for x in r) for r in per_run],
                partial=len(per_run) < n_runs,
            )
        )
    report.pool = len(pool)
    if judgments is not None:
        for (i, key), f in pool.items():
            judged = judgments.get(qkeys[i], key)
            if judged is None:
                continue
            gold = quote_facts(questions[i], Span(f.path, f.char_start, f.char_end))
            report.gold_facts += len(gold)
            report.gold_agreed += len(gold & judged)
    report.cost_usd = spent()
    # A default is chosen only from a finished table: every planned row complete, both strategies present. A
    # stopped eval still prints what it measured, but the missing row might have won.
    complete = not report.stopped and not any(r.partial for r in report.rows)
    free_strategies = {r.strategy for r in report.rows if r.method != PAID_METHOD}
    if complete and free_strategies == set(RAG_STRATEGIES):
        report.choice = choose(report.rows)
    return report


def report_lines(report: EvalReport, questions: int) -> list[str]:
    """The table: aggregates only, never question or chunk text."""
    lines = [
        f"{questions} questions; recall@5, recall@10, precision@5 and MRR are means over questions; a chunk"
        " states a fact when it hits a gold quote or the judge says so",
        f"hybrid fuses the top {CANDIDATES} of each method, rerank scores the top {RERANK_TOP}",
        f"{'strategy + method':28} {'recall@5':>16} {'recall@10':>9} {'P@5':>6} {'MRR':>6}"
        f" {'chunk chars':>11} {'top-5 tokens':>12}",
    ]
    for r in report.rows:
        if not r.recall5:
            lines.append(f"{r.name:28} {'not run':>16}  partial")
            continue
        r5 = f"{r.r5:.3f}"
        if len(r.run_recall5) > 1:
            r5 += f" ({min(r.run_recall5):.2f}-{max(r.run_recall5):.2f})"
        flag = " partial" if r.partial else ""
        lines.append(
            f"{r.name:28} {r5:>16} {r.r10:>9.3f} {r.p5:>6.3f} {r.mrr:>6.3f} {r.mean_chunk_chars:>11.0f}"
            f" {r.mean_top5_tokens:>12.0f}{flag}"
        )
    if report.pool:
        lines.append(
            f"judged pairs: {report.pool} (question, passage), {report.judged_now} judged by this run,"
            f" {report.pool - report.judged_now} from the label file or not judged"
        )
    if report.gold_facts:
        lines.append(f"judge on gold-quote hits: marked {report.gold_agreed} of {report.gold_facts} facts")
    if report.choice:
        c = report.choice
        lines.append(f"best free row by recall@5: {c.free.name}")
        if c.paid is not None and c.interval is not None:
            lo, hi = c.interval
            verdict = "shown better" if lo > 0 else "not shown better"
            lines.append(
                f"best rerank row: {c.paid.name}; it minus the free row, 95% interval [{lo:+.3f}, {hi:+.3f}],"
                f" {verdict}"
            )
        lines.append(f"chosen (rerank only when shown better): {c.chosen.name}")
    elif report.stopped or any(r.partial for r in report.rows):
        lines.append("no default chosen: the eval stopped or a row is partial; rerun to finish it")
    else:
        lines.append("no default chosen: a strategy has no free row")
    if report.stopped:
        lines.append(f"stopped: {report.stopped}")
    lines.append(f"cost ${report.cost_usd:.4f}")
    return lines
