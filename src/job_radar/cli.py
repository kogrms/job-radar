"""Operator CLI: `job-radar steps ...`, `backfill`, `notifications ...`, `bot run | test-message`,
`report recall | fit`, `rag index | search | eval | judge-check`,
`letter write | pool | eval | judge-check`."""

import argparse
import asyncio
import json
import logging
import math
import signal
import sys
from collections.abc import Coroutine
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from job_radar.config import get_settings
from job_radar.db import make_engine, make_sessionmaker
from job_radar.fit.prompt import profile_sha
from job_radar.fit.report import FitReportError, build_fit_report, fit_lines
from job_radar.letters import prompt as letter_prompt
from job_radar.letters.agent import LetterAgent, LetterRefused, retrieval_config, run_cost, sweep
from job_radar.letters.evaluate import (
    FROZEN_FILE,
    LABELS_FILE,
    LIST_SIZE,
    SLOTS_FILE,
    EvalConfig,
    FrozenListError,
    SlotLog,
    WriteError,
    build_report,
    freeze,
    letter_details,
    load_frozen,
    pool,
    run_letter_eval,
    select_list,
)
from job_radar.letters.evaluate import report_lines as letter_report_lines
from job_radar.letters.judge import PROMPT_VERSION as LETTER_JUDGE_PROMPT_VERSION
from job_radar.letters.judge import LetterJudgmentsError, LineJudge, LineJudgments
from job_radar.letters.judgecheck import LetterSheetError
from job_radar.letters.judgecheck import load_key as load_letter_key
from job_radar.letters.judgecheck import pick as pick_letters
from job_radar.letters.judgecheck import render_sheet as render_letter_sheet
from job_radar.letters.judgecheck import score_lines as letter_score_lines
from job_radar.letters.judgecheck import sheet_key as letter_sheet_key
from job_radar.letters.judgecheck import sheet_lines as letter_sheet_lines
from job_radar.llm.ledger import DailyCapReached, Ledger
from job_radar.llm.openai_provider import OpenAIProvider
from job_radar.models import NOTIFICATION_STATUSES, RAG_STRATEGIES
from job_radar.notify import ops as notify_ops
from job_radar.notify import recall
from job_radar.notify.bot import Bot, BotStopped
from job_radar.notify.enqueue import BELGRADE
from job_radar.notify.render import Card, render_vacancy
from job_radar.notify.telegram import TelegramClient
from job_radar.rag.embed import Embedder
from job_radar.rag.evalset import EvalSetError, Question, load_eval_set
from job_radar.rag.evaluate import StaleIndex, preview_usd, report_lines, run_eval
from job_radar.rag.index import IndexLocked, index_lines, run_index
from job_radar.rag.judge import PROMPT_VERSION as JUDGE_PROMPT_VERSION
from job_radar.rag.judge import FactJudge, Judgments, JudgmentsError
from job_radar.rag.judgecheck import (
    SheetError,
    candidate_pairs,
    judge_sample,
    load_key,
    render_sheet,
    sample,
    score_lines,
    sheet_key,
)
from job_radar.rag.rerank import LLMReranker
from job_radar.rag.search import METHODS, IndexIncomplete, Retriever
from job_radar.rag.sources import SourcesError, collect, load_config
from job_radar.rag.text import mask, normalize
from job_radar.spend import EVAL_CAP_SHARE, eval_cap_usd
from job_radar.steps import ops
from job_radar.steps.chain import STEP_NAMES, llm_worst_case_per_vacancy_usd, make_llm, read_profile


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _budget(value: str) -> float:
    usd = float(value)
    if not math.isfinite(usd) or usd <= 0:
        raise argparse.ArgumentTypeError("must be a positive amount of dollars")
    return usd


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="job-radar")
    sub = parser.add_subparsers(dest="command", required=True)

    steps = sub.add_parser("steps", help="inspect and nudge the step pipeline")
    steps_sub = steps.add_subparsers(dest="steps_command", required=True)
    steps_sub.add_parser("status", help="counts by step and status, stuck runs, oldest waiting_human")
    retry = steps_sub.add_parser("retry-failed", help="put failed runs of one step back to pending")
    retry.add_argument("--step", required=True, choices=STEP_NAMES)
    retry.add_argument("--limit", type=int, default=None)

    backfill = sub.add_parser(
        "backfill", help="release skipped/baseline rows of open vacancies into the pipeline"
    )
    backfill.add_argument("--step", required=True, choices=STEP_NAMES)
    backfill.add_argument("--limit", type=int, required=True)
    backfill.add_argument("--source", default=None)
    backfill.add_argument("--dry-run", action="store_true")

    notes = sub.add_parser("notifications", help="the Telegram outbox")
    notes_sub = notes.add_subparsers(dest="notifications_command", required=True)
    notes_sub.add_parser("status", help="counts by status, the pause, vacancies without a decision")
    listing = notes_sub.add_parser("list", help="newest notifications with their last send")
    listing.add_argument("--status", action="append", choices=NOTIFICATION_STATUSES)
    listing.add_argument("--limit", type=int, default=30)
    resend = notes_sub.add_parser(
        "resend", help="queue unknown/failed notifications again (an unknown one may have arrived)"
    )
    which = resend.add_mutually_exclusive_group(required=True)
    which.add_argument("ids", nargs="*", type=int, default=[])
    which.add_argument("--unknown", action="store_true", help="every unknown notification")
    which.add_argument("--failed", action="store_true", help="every failed notification")
    resend.add_argument("--force", action="store_true", help="by ids: also resend sent ones")

    bot = sub.add_parser("bot", help="the Telegram bot")
    bot_sub = bot.add_subparsers(dest="bot_command", required=True)
    bot_sub.add_parser(
        "run", help="the bot process: long polling, owner-only commands (compose service `bot`)"
    )
    bot_sub.add_parser("test-message", help="send one sample message to the owner, bypassing the outbox")

    report = sub.add_parser("report", help="reports over the owner's labels")
    report_sub = report.add_subparsers(dest="report_command", required=True)
    recall_parser = report_sub.add_parser("recall", help="the filter's recall, from the unfiltered sample")
    recall_parser.add_argument(
        "--since", type=date.fromisoformat, required=True, help="window start (YYYY-MM-DD, Belgrade midnight)"
    )
    recall_parser.add_argument(
        "--until", type=date.fromisoformat, help="window end, exclusive (YYYY-MM-DD, Belgrade midnight)"
    )
    letter = sub.add_parser("letter", help="cover letter drafts, every fact line cited, and their eval")
    letter_sub = letter.add_subparsers(dest="letter_command", required=True)
    letter_write = letter_sub.add_parser("write", help="draft a cover letter for a vacancy")
    letter_write.add_argument("vacancy_id", type=_positive)
    letter_pool = letter_sub.add_parser(
        "pool", help="the letter eval's proposed list of vacancies; --freeze writes it (LETTER_EVAL_DIR)"
    )
    letter_pool.add_argument("--freeze", action="store_true", help="write the list; a frozen list stays")
    letter_pool.add_argument(
        "--exclude", type=_positive, action="append", default=[], help="leave a vacancy out"
    )
    letter_pool.add_argument("--size", type=_positive, default=LIST_SIZE)
    letter_eval = letter_sub.add_parser(
        "eval", help="both letter models on the frozen list, every line judged"
    )
    letter_eval.add_argument("--budget-usd", type=_budget, required=True, help="stop the eval at this spend")
    letter_check = letter_sub.add_parser(
        "judge-check", help="a blind sheet of 5 letters to check the judge, or --score a filled one"
    )
    letter_check.add_argument("--score", type=Path, default=None, help="a filled sheet: print the agreement")

    rag = sub.add_parser("rag", help="the retrieval index over the owner's private sources")
    rag_sub = rag.add_subparsers(dest="rag_command", required=True)
    rag_index = rag_sub.add_parser("index", help="chunk, embed and store the sources (RAG_SOURCES_FILE)")
    rag_index.add_argument("--dry-run", action="store_true", help="count only; no writes, no calls")
    rag_index.add_argument("--force", action="store_true", help="delete even when the guard refuses")
    rag_search = rag_sub.add_parser("search", help="search the index and print the top chunks (local use)")
    rag_search.add_argument("question")
    rag_search.add_argument("--k", type=_positive, default=5)
    rag_search.add_argument("--strategy", choices=RAG_STRATEGIES, default=None)
    rag_search.add_argument("--method", choices=METHODS, default=None)
    rag_search.add_argument("--path", action="append", default=None, help="only documents under this prefix")
    rag_eval = rag_sub.add_parser("eval", help="recall of both strategies x four methods (RAG_EVAL_FILE)")
    rag_eval.add_argument("--budget-usd", type=_budget, required=True, help="stop the eval at this spend")
    rag_eval.add_argument("--runs", type=_positive, default=3, help="runs of the rerank rows (default 3)")
    rag_check = rag_sub.add_parser(
        "judge-check", help="a blind sheet to check the eval's judge, or --score a filled one"
    )
    rag_check.add_argument("--size", type=_positive, default=40, help="pairs on the sheet (default 40)")
    rag_check.add_argument("--budget-usd", type=_budget, default=0.30, help="the check judge's spend limit")
    rag_check.add_argument("--score", type=Path, default=None, help="a filled sheet: print the agreement")

    fit_parser = report_sub.add_parser("fit", help="the fit gate's sample and the shadow fit")
    fit_parser.add_argument(
        "--since", type=date.fromisoformat, required=True, help="window start (YYYY-MM-DD, Belgrade midnight)"
    )
    return parser


# Strings Telegram would link if the renderer let it: the test message shows they come out inert.
TEST_CARD = Card(
    title="Test: Senior Engineer (example.com, @someone, /start, #hashtag, $USD, +1 555 0100)",
    company="Example Corp, jobs@example.com",
    location="Remote; https://evil.example/x; Belgrade",
    source="ashby",
    first_seen_at=datetime(2026, 12, 7, tzinfo=UTC),
    url="https://jobs.example.com/job/123",
)


async def _run_bot() -> int:
    """The `bot` service. Exits 0 on SIGTERM/SIGINT, 2 without a token, 3 when Telegram refuses the bot."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    if settings.telegram_bot_token is None:
        print("TELEGRAM_BOT_TOKEN must be set", file=sys.stderr)
        return 2
    engine = make_engine(settings.database_url)
    client = TelegramClient(
        settings.telegram_bot_token.get_secret_value(), base_url=settings.telegram_api_base
    )
    bot = Bot(
        client,
        make_sessionmaker(engine),
        owner_id=settings.telegram_owner_id,
        daily_cap_usd=settings.llm_daily_cap_usd,
    )
    task = asyncio.create_task(bot.run())
    loop = asyncio.get_running_loop()
    # As PID 1 in a container, SIGTERM has no default action. Both signals cancel only the bot's task, so a
    # stop by signal ends here with exit 0.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except BotStopped as exc:
        logging.getLogger("job_radar.bot").error("bot stopped: %s", exc)
        return 3
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if not task.cancelled() or (current is not None and current.cancelling()):
            raise  # cancelled from outside, not by the handlers above
        logging.getLogger("job_radar.bot").info("bot stopped by a signal")
    finally:
        await client.close()
        await engine.dispose()
    return 0


async def _test_message() -> int:
    settings = get_settings()
    if settings.telegram_bot_token is None or settings.telegram_owner_id is None:
        print("TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_ID must be set", file=sys.stderr)
        return 2
    client = TelegramClient(
        settings.telegram_bot_token.get_secret_value(), base_url=settings.telegram_api_base
    )
    try:
        message = await client.send_message(settings.telegram_owner_id, render_vacancy(TEST_CARD, 0))
    finally:
        await client.close()
    entities = [
        (e.get("type"), message["text"][e["offset"] : e["offset"] + e["length"]])
        for e in message.get("entities", [])
    ]
    print(f"sent, message_id {message['message_id']}")
    print(f"entities Telegram found: {entities} (expected: only the vacancy URL)")
    return 0


async def _rag_index(
    args: argparse.Namespace, engine: AsyncEngine, sessionmaker: async_sessionmaker[AsyncSession]
) -> int:
    settings = get_settings()
    if settings.rag_sources_file is None:
        print("RAG_SOURCES_FILE is not set: nothing to index", file=sys.stderr)
        return 2
    try:
        cfg = load_config(settings.rag_sources_file)
    except SourcesError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    collected = collect(cfg)
    embedder = None
    provider = None
    if not args.dry_run:
        if settings.openai_api_key is None:
            print("OPENAI_API_KEY is not set: embeddings need it (use --dry-run to count)", file=sys.stderr)
            return 2
        provider = OpenAIProvider(
            settings.openai_api_key.get_secret_value(), timeout_seconds=settings.llm_timeout_seconds
        )
        embedder = Embedder(
            provider, Ledger(sessionmaker), model=settings.rag_embed_model, cap_usd=settings.llm_daily_cap_usd
        )
    try:
        report = await run_index(
            engine, sessionmaker, collected, cfg, embedder, dry_run=args.dry_run, force=args.force
        )
    except IndexLocked as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        if provider is not None:
            await provider.close()
    print("\n".join(index_lines(report)))
    return 1 if report.stopped or report.deletion_refused else 0


def _rag_sources_docs() -> tuple[dict[str, str], str | None]:
    """Current masked texts of the sources, or why they cannot be read."""
    settings = get_settings()
    if settings.rag_sources_file is None:
        return {}, "RAG_SOURCES_FILE is not set"
    try:
        cfg = load_config(settings.rag_sources_file)
    except SourcesError as exc:
        return {}, str(exc)
    return {f.key: mask(normalize(f.text), cfg.owner_handles).text for f in collect(cfg).files}, None


async def _rag_search(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    llm = make_llm(settings, sessionmaker)
    if llm is None:
        print("OPENAI_API_KEY is not set: the query needs an embedding", file=sys.stderr)
        return 2
    method = args.method or settings.rag_method
    try:
        embedder = Embedder(
            llm.provider, llm.ledger, model=settings.rag_embed_model, cap_usd=settings.llm_daily_cap_usd
        )
        reranker = LLMReranker(llm, model=settings.rag_rerank_model, cap_usd=settings.llm_daily_cap_usd)
        retriever = Retriever(
            sessionmaker,
            embedder,
            settings.rag_embed_model,
            args.strategy or settings.rag_strategy,
            method,
            reranker if method == "hybrid+rerank" else None,
        )
        found = await retriever.search(args.question, args.k, paths=args.path)
    except (IndexIncomplete, DailyCapReached) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        await llm.close()
    for rank, f in enumerate(found, 1):
        snippet = " ".join(f.text.split())[:200]
        print(f"{rank}. [{f.chunk_id}] {f.heading_path}\n   {snippet}")
    return 0


def _eval_inputs() -> tuple[Path, list[Question], dict[str, str]] | str:
    """The eval set file, its questions and the current masked sources, or why they cannot be had."""
    settings = get_settings()
    if settings.rag_eval_file is None:
        return "RAG_EVAL_FILE is not set"
    docs, problem = _rag_sources_docs()
    if problem:
        return problem
    try:
        return settings.rag_eval_file, load_eval_set(settings.rag_eval_file, docs), docs
    except EvalSetError as exc:
        return str(exc)


def _label_file(eval_file: Path) -> Path:
    """The judges' labels: kept between runs, next to the eval set."""
    return eval_file.parent / "judgments.jsonl"


def _results_dir(eval_file: Path) -> Path:
    out = eval_file.parent / "results"
    out.mkdir(exist_ok=True)
    return out


async def _rag_eval(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    inputs = _eval_inputs()
    if isinstance(inputs, str):
        print(inputs, file=sys.stderr)
        return 2
    eval_file, questions, docs = inputs
    try:
        judgments = Judgments.load(_label_file(eval_file), settings.rag_judge_model, JUDGE_PROMPT_VERSION)
    except JudgmentsError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if judgments.skipped:
        print(f"{judgments.skipped} lines of the label file do not parse: skipped, their pairs judged again")
    llm = make_llm(settings, sessionmaker)
    if llm is None:
        print("OPENAI_API_KEY is not set", file=sys.stderr)
        return 2
    cap = eval_cap_usd(settings.llm_daily_cap_usd)
    embedder = Embedder(
        llm.provider, llm.ledger, model=settings.rag_embed_model, cap_usd=cap, purpose="eval:rag:embed"
    )
    reranker = LLMReranker(llm, model=settings.rag_rerank_model, cap_usd=cap, purpose="eval:rag:rerank")
    judge = FactJudge(llm, model=settings.rag_judge_model, cap_usd=cap)
    search_usd, judge_usd = preview_usd(
        questions,
        embed_model=settings.rag_embed_model,
        rerank_model=settings.rag_rerank_model,
        rerank_max_output=reranker.max_output_tokens,
        runs=args.runs,
        judge_model=judge.model,
        judge_max_output=judge.max_output_tokens,
    )
    print(
        f"{len(questions)} questions; upper bounds: search and rerank ${search_usd:.2f}, judging"
        f" ${judge_usd:.2f} with no saved labels ({len(judgments.labels)} saved); budget"
        f" ${args.budget_usd:.2f}\n"
        f"The eval stops once today's spend, pipeline included, reaches ${cap:.2f}"
        f" ({EVAL_CAP_SHARE:.0%} of the daily cap): the rest is the pipeline's."
    )
    try:
        report = await run_eval(
            sessionmaker,
            questions,
            docs,
            embedder=embedder,
            reranker=reranker,
            judge=judge,
            judgments=judgments,
            budget_usd=args.budget_usd,
            runs=args.runs,
        )
    except (StaleIndex, IndexIncomplete, DailyCapReached) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        await llm.close()
    lines = report_lines(report, len(questions))
    print("\n".join(lines))
    out_dir = _results_dir(eval_file)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (out_dir / f"rag-eval-{stamp}.txt").write_text("\n".join(lines) + "\n")
    with (out_dir / f"rag-eval-{stamp}.jsonl").open("w") as fh:
        for item in report.details:
            fh.write(json.dumps(item) + "\n")
    print(f"per-question results: {out_dir}/rag-eval-{stamp}.jsonl")
    return 1 if report.stopped else 0


async def _rag_judge_check(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    inputs = _eval_inputs()
    if isinstance(inputs, str):
        print(inputs, file=sys.stderr)
        return 2
    eval_file, questions, docs = inputs
    labels = _label_file(eval_file)
    try:
        if args.score is not None:
            key = load_key(args.score.with_suffix(".json"))
            judge = Judgments.load(labels, key["judge"]["model"], key["judge"]["prompt"])
            check = Judgments.load(labels, key["check"]["model"], key["check"]["prompt"])
            print("\n".join(score_lines(args.score.read_text(encoding="utf-8"), key, judge, check)))
            return 0
        judge = Judgments.load(labels, settings.rag_judge_model, JUDGE_PROMPT_VERSION)
        check = Judgments.load(labels, settings.rag_judge_check_model, JUDGE_PROMPT_VERSION)
    except (JudgmentsError, SheetError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        pairs = await candidate_pairs(sessionmaker, questions, docs, judge)
    except StaleIndex as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not pairs:
        print(f"no {judge.model} labels of the current eval set: run `rag eval` first", file=sys.stderr)
        return 2
    picked = sample(pairs, args.size)
    llm = make_llm(settings, sessionmaker)
    if llm is None:
        print("OPENAI_API_KEY is not set", file=sys.stderr)
        return 2
    cap = eval_cap_usd(settings.llm_daily_cap_usd)
    check_judge = FactJudge(llm, model=check.model, cap_usd=cap)
    try:
        stopped = await judge_sample(picked, docs, check_judge, check, args.budget_usd)
    finally:
        await llm.close()
    out_dir = _results_dir(eval_file)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    sheet = out_dir / f"judge-check-{stamp}.md"
    sheet.write_text(render_sheet(picked, docs) + "\n", encoding="utf-8")
    sheet.with_suffix(".json").write_text(json.dumps(sheet_key(picked, judge, check), indent=1) + "\n")
    positive = sum(1 for p in picked if p.label)
    print(
        f"{len(picked)} pairs ({positive} the judge called stating a fact) from {len(pairs)} candidates;"
        f" {check.model} cost ${check_judge.cost_usd:.4f}"
    )
    print(f"sheet: {sheet}\nfill in the answers, then: job-radar rag judge-check --score {sheet}")
    if stopped:
        print(f"stopped: {stopped}; the score will skip pairs without a {check.model} label", file=sys.stderr)
        return 1
    return 0


class _CtrlC(Exception):
    """The first Ctrl-C cancelled the command's task (which marked its run cancelled)."""


async def _until_ctrl_c[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run the coroutine as a task that the first Ctrl-C cancels; a second Ctrl-C stops the process."""
    task = asyncio.create_task(coro)
    loop = asyncio.get_running_loop()

    def on_ctrl_c() -> None:
        task.cancel()
        loop.remove_signal_handler(signal.SIGINT)

    loop.add_signal_handler(signal.SIGINT, on_ctrl_c)
    try:
        return await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if not task.cancelled() or (current is not None and current.cancelling()):
            raise  # cancelled from outside, not by Ctrl-C
        raise _CtrlC from None
    finally:
        loop.remove_signal_handler(signal.SIGINT)


def _letter_rules() -> str | None:
    """The owner's letter rules ("" without a file), or None when the file cannot be read."""
    settings = get_settings()
    if settings.letter_rules_file is None:
        return ""
    try:
        return settings.letter_rules_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"LETTER_RULES_FILE cannot be read ({type(exc).__name__})", file=sys.stderr)
        return None


def _letter_agent(sessionmaker: async_sessionmaker[AsyncSession], llm: Any, **kw: Any) -> LetterAgent:
    settings = get_settings()
    return LetterAgent(
        sessionmaker,
        llm,
        embed_model=settings.rag_embed_model,
        strategy=settings.rag_strategy,
        method=settings.rag_method,
        rerank_model=settings.rag_rerank_model,
        timeout_seconds=settings.letter_timeout_seconds,
        reasoning_effort=settings.letter_reasoning_effort,
        max_output_tokens=settings.letter_max_output_tokens,
        **kw,
    )


async def _letter_write(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    rules = _letter_rules()
    if rules is None:
        return 2
    swept = await sweep(sessionmaker)
    if swept:
        print(f"{swept} letter runs had no heartbeat for 10 minutes: marked failed (interrupted)")
    llm = make_llm(settings, sessionmaker)
    if llm is None:
        print("OPENAI_API_KEY is not set", file=sys.stderr)
        return 2
    agent = _letter_agent(
        sessionmaker, llm, model=settings.letter_model, cap_usd=settings.llm_daily_cap_usd, rules=rules
    )
    try:
        result = await _until_ctrl_c(agent.run(args.vacancy_id))
    except LetterRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except _CtrlC:
        cost = await run_cost(sessionmaker, agent.run_id) if agent.run_id else 0.0
        print(f"letter run {agent.run_id} cancelled; it spent ${cost:.4f}", file=sys.stderr)
        return 130
    finally:
        await llm.close()
    print(
        f"letter run {result.run_id}: {result.status}; {result.searches} searches; ${result.cost_usd:.4f}"
        + (f"; {result.error_class}: {result.error}" if result.error_class else "")
    )
    if result.text:
        print("\n" + result.text)
    for error in result.errors:
        print(f"check: {error}")
    return 0 if result.status == "done" else 1


def _letter_eval_dir() -> Path | None:
    settings = get_settings()
    if settings.letter_eval_dir is None:
        print("LETTER_EVAL_DIR is not set", file=sys.stderr)
        return None
    settings.letter_eval_dir.mkdir(parents=True, exist_ok=True)
    return settings.letter_eval_dir


async def _letter_pool(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    eval_dir = _letter_eval_dir()
    if eval_dir is None:
        return 2
    profile = read_profile(settings)
    if profile is None:
        print(
            "PROFILE_FILE is not set or empty: the pool is fit `high` under the current profile",
            file=sys.stderr,
        )
        return 2
    apps = settings.letter_applications_dir
    if apps is None or not apps.is_dir():
        print(
            "LETTER_APPLICATIONS_DIR is not a directory: it keeps companies with a folder out",
            file=sys.stderr,
        )
        return 2
    sha = profile_sha(profile)
    folders = sorted(p.name for p in apps.iterdir() if p.is_dir())
    selection = select_list(
        await pool(sessionmaker, sha), folders, size=args.size, exclude=frozenset(args.exclude)
    )
    print(
        f"pool: {selection.pool} vacancies (eligible yes/unclear, fit high under profile {sha});"
        f" {len(selection.with_folder)} have an application folder; {len(selection.excluded)} excluded"
    )
    for n, v in enumerate(selection.picked, 1):
        closed = " (closed)" if v.closed else ""
        print(f"{n:2}. {v.id:6} {v.first_seen_at:%Y-%m-%d} {v.title} — {v.company}{closed}")
    if len(selection.picked) < args.size:
        print(f"only {len(selection.picked)} qualify: the eval will run on them and say so")
    if not args.freeze:
        print("check the list, then: job-radar letter pool --freeze (add --exclude ID to leave one out)")
        return 0
    try:
        freeze(eval_dir / FROZEN_FILE, selection, profile_sha=sha)
    except FrozenListError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"frozen: {eval_dir / FROZEN_FILE}")
    return 0


async def _letter_eval(args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    settings = get_settings()
    eval_dir = _letter_eval_dir()
    if eval_dir is None:
        return 2
    rules = _letter_rules()
    if rules is None:
        return 2
    try:
        vacancy_ids = load_frozen(eval_dir / FROZEN_FILE)
        judgments = LineJudgments.load(
            eval_dir / LABELS_FILE, settings.letter_judge_model, LETTER_JUDGE_PROMPT_VERSION
        )
    except (FrozenListError, LetterJudgmentsError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    slots = SlotLog.load(eval_dir / SLOTS_FILE)
    swept = await sweep(sessionmaker)
    if swept:
        print(f"{swept} letter runs had no heartbeat for 10 minutes: marked failed (interrupted)")
    llm = make_llm(settings, sessionmaker)
    if llm is None:
        print("OPENAI_API_KEY is not set", file=sys.stderr)
        return 2
    cap = eval_cap_usd(settings.llm_daily_cap_usd)

    def agent_for(model: str) -> LetterAgent:
        return _letter_agent(
            sessionmaker,
            llm,
            model=model,
            cap_usd=cap,
            rules=rules,
            purpose="eval:letter",
            embed_purpose="eval:rag:embed",
            rerank_purpose="eval:rag:rerank",
        )

    async def write(vacancy_id: int, model: str) -> int:
        agent = agent_for(model)
        try:
            return (await agent.run(vacancy_id)).run_id
        except LetterRefused:
            raise
        except Exception as exc:
            if not agent.run_id:
                raise
            # The agent marked the run `internal`; the eval records it in its slot and stops.
            logging.getLogger("job_radar.letters").exception("letter run %s failed", agent.run_id)
            raise WriteError(agent.run_id, exc) from exc

    models = settings.letter_eval_models
    config = EvalConfig(
        vacancy_ids, models, letter_prompt.prompt_version(rules), agent_for(models[0]).retrieval
    )
    judge = LineJudge(llm, model=settings.letter_judge_model, cap_usd=cap)
    print(
        f"{len(vacancy_ids)} vacancies x {', '.join(models)}; judge {judge.model};"
        f" budget ${args.budget_usd:.2f}\n"
        f"The eval stops once today's spend, pipeline included, reaches ${cap:.2f}"
        f" ({EVAL_CAP_SHARE:.0%} of the daily cap): the rest is the pipeline's."
    )
    try:
        await agent_for(models[0]).check_index()
        outcome = await _until_ctrl_c(
            run_letter_eval(
                sessionmaker,
                config,
                write=write,
                judge=judge,
                judgments=judgments,
                slots=slots,
                budget_usd=args.budget_usd,
            )
        )
    except LetterRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except _CtrlC:
        print(
            "letter eval cancelled; the letters and labels so far are kept, rerun to continue",
            file=sys.stderr,
        )
        return 130
    finally:
        await llm.close()
    report = await build_report(
        sessionmaker, config, slots=slots, judgments=judgments, refused=outcome.refused
    )
    report.outcome = outcome
    lines = letter_report_lines(report)
    print("\n".join(lines))
    out_dir = eval_dir / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (out_dir / f"letter-eval-{stamp}.txt").write_text("\n".join(lines) + "\n")
    with (out_dir / f"letter-eval-{stamp}.jsonl").open("w", encoding="utf-8") as fh:
        for item in letter_details(report):
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    print(f"per-letter results: {out_dir}/letter-eval-{stamp}.jsonl")
    return 1 if outcome.stopped else 0


async def _letter_judge_check(
    args: argparse.Namespace, sessionmaker: async_sessionmaker[AsyncSession]
) -> int:
    settings = get_settings()
    eval_dir = _letter_eval_dir()
    if eval_dir is None:
        return 2
    labels = eval_dir / LABELS_FILE
    try:
        if args.score is not None:
            key = load_letter_key(args.score.with_suffix(".json"))
            judgments = LineJudgments.load(labels, key["judge"]["model"], key["judge"]["prompt"])
            print("\n".join(letter_score_lines(args.score.read_text(encoding="utf-8"), key, judgments)))
            return 0
        vacancy_ids = load_frozen(eval_dir / FROZEN_FILE)
        judgments = LineJudgments.load(labels, settings.letter_judge_model, LETTER_JUDGE_PROMPT_VERSION)
    except (FrozenListError, LetterJudgmentsError, LetterSheetError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    rules = _letter_rules()
    if rules is None:
        return 2
    config = EvalConfig(
        vacancy_ids,
        settings.letter_eval_models,
        letter_prompt.prompt_version(rules),
        retrieval_config(settings.rag_strategy, settings.rag_method),
    )
    report = await build_report(
        sessionmaker, config, slots=SlotLog.load(eval_dir / SLOTS_FILE), judgments=judgments
    )
    picked = pick_letters(report.letters, report.pairs)
    if not picked:
        print("no judged letters of complete pairs yet: run `letter eval` first", file=sys.stderr)
        return 2
    lines = letter_sheet_lines(picked)
    out_dir = eval_dir / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    sheet = out_dir / f"letter-check-{stamp}.md"
    sheet.write_text(render_letter_sheet(lines) + "\n", encoding="utf-8")
    sheet.with_suffix(".json").write_text(json.dumps(letter_sheet_key(lines, judgments), indent=1) + "\n")
    print(f"{len(picked)} letters, {len(lines)} lines to label")
    print(f"sheet: {sheet}\nfill in the answers, then: job-radar letter judge-check --score {sheet}")
    return 0


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    sessionmaker = make_sessionmaker(engine)
    try:
        if args.command == "steps" and args.steps_command == "status":
            async with sessionmaker() as session:
                status = await ops.steps_status(session, lease_seconds=settings.step_lease_seconds)
            for step, state, n in status.counts:
                print(f"{step:24} {state:14} {n}")
            if not status.counts:
                print("no step runs")
            if status.stuck_running:
                print(f"ATTENTION: {status.stuck_running} runs 'running' for over 3 leases")
            if status.oldest_waiting_human_s is not None:
                print(f"oldest waiting_human: {status.oldest_waiting_human_s / 3600:.1f} h")
            spent = await Ledger(sessionmaker).spent_today()
            print(f"LLM spend today (UTC): ${spent:.4f} of the ${settings.llm_daily_cap_usd:.2f} daily cap")
        elif args.command == "steps" and args.steps_command == "retry-failed":
            async with sessionmaker() as session, session.begin():
                n = await ops.retry_failed(session, args.step, limit=args.limit)
            print(f"requeued {n} failed runs of {args.step}")
        elif args.command == "backfill":
            async with sessionmaker() as session, session.begin():
                n = await ops.backfill(
                    session, args.step, limit=args.limit, source=args.source, dry_run=args.dry_run
                )
            verb = "would release" if args.dry_run else "released"
            print(f"{verb} {n} baseline rows of {args.step}")
            # Every released row flows on into the LLM steps (eligibility_llm, then extract).
            per_run = llm_worst_case_per_vacancy_usd(settings)
            print(
                f"downstream LLM cost: worst case ${n * per_run:.2f} (real runs cost a small fraction);"
                f" spend is held to ${settings.llm_daily_cap_usd:.2f} a day by the budget gate"
            )
        elif args.command == "notifications" and args.notifications_command == "status":
            async with sessionmaker() as session:
                outbox = await notify_ops.outbox_status(session)
            spent = await Ledger(sessionmaker).spent_today()
            lines = notify_ops.status_lines(
                outbox, spent_usd=spent, cap_usd=settings.llm_daily_cap_usd, now=datetime.now(UTC)
            )
            print("\n".join(lines))
        elif args.command == "notifications" and args.notifications_command == "list":
            async with sessionmaker() as session:
                rows = await notify_ops.list_notifications(session, statuses=args.status, limit=args.limit)
            for r in rows:
                title = repr(r.title) if r.title is not None else "(summary)"
                send = f"send {r.send_id} {r.send_status}" if r.send_id is not None else "no send"
                print(f"{r.id:6} {r.kind:10} {r.status:16} {r.decision or '-':8} {send:24} {title}")
                if r.error:
                    print(f"       last error: {r.error}")
        elif args.command == "notifications" and args.notifications_command == "resend":
            if args.force and not args.ids:
                print("--force works with ids only", file=sys.stderr)
                return 2
            which = "unknown" if args.unknown else "failed" if args.failed else None
            async with sessionmaker() as session, session.begin():
                ids = await notify_ops.resend(session, ids=args.ids or None, status=which, force=args.force)
            print(f"queued again: {ids or 'none'}")
        elif args.command == "report" and args.report_command == "recall":
            since = datetime.combine(args.since, datetime.min.time(), tzinfo=BELGRADE)
            until = datetime.combine(args.until, datetime.min.time(), tzinfo=BELGRADE) if args.until else None
            async with sessionmaker() as session:
                try:
                    built = await recall.build_report(session, since=since, until=until)
                except recall.RecallError as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
            print("\n".join(recall.report_lines(built)))
        elif args.command == "report" and args.report_command == "fit":
            since = datetime.combine(args.since, datetime.min.time(), tzinfo=BELGRADE)
            async with sessionmaker() as session:
                try:
                    built_fit = await build_fit_report(session, since=since)
                except FitReportError as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
            print("\n".join(fit_lines(built_fit)))
        elif args.command == "letter" and args.letter_command == "write":
            return await _letter_write(args, sessionmaker)
        elif args.command == "letter" and args.letter_command == "pool":
            return await _letter_pool(args, sessionmaker)
        elif args.command == "letter" and args.letter_command == "eval":
            return await _letter_eval(args, sessionmaker)
        elif args.command == "letter" and args.letter_command == "judge-check":
            return await _letter_judge_check(args, sessionmaker)
        elif args.command == "rag" and args.rag_command == "index":
            return await _rag_index(args, engine, sessionmaker)
        elif args.command == "rag" and args.rag_command == "search":
            return await _rag_search(args, sessionmaker)
        elif args.command == "rag" and args.rag_command == "eval":
            return await _rag_eval(args, sessionmaker)
        elif args.command == "rag" and args.rag_command == "judge-check":
            return await _rag_judge_check(args, sessionmaker)
        elif args.command == "bot" and args.bot_command == "run":
            return await _run_bot()
        elif args.command == "bot" and args.bot_command == "test-message":
            return await _test_message()
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    sys.exit(asyncio.run(_run(_parser().parse_args())))


if __name__ == "__main__":
    main()
