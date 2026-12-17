"""Operator CLI: `job-radar steps ...`, `backfill`, `notifications ...`, `bot run | test-message`,
`report recall | fit`, `rag index`."""

import argparse
import asyncio
import logging
import signal
import sys
from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from job_radar.config import get_settings
from job_radar.db import make_engine, make_sessionmaker
from job_radar.fit.report import FitReportError, build_fit_report, fit_lines
from job_radar.llm.ledger import Ledger
from job_radar.llm.openai_provider import OpenAIProvider
from job_radar.models import NOTIFICATION_STATUSES
from job_radar.notify import ops as notify_ops
from job_radar.notify import recall
from job_radar.notify.bot import Bot, BotStopped
from job_radar.notify.enqueue import BELGRADE
from job_radar.notify.render import Card, render_vacancy
from job_radar.notify.telegram import TelegramClient
from job_radar.rag.embed import Embedder
from job_radar.rag.index import IndexLocked, index_lines, run_index
from job_radar.rag.sources import SourcesError, collect, load_config
from job_radar.steps import ops
from job_radar.steps.chain import STEP_NAMES, llm_worst_case_per_vacancy_usd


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
    rag = sub.add_parser("rag", help="the retrieval index over the owner's private sources")
    rag_sub = rag.add_subparsers(dest="rag_command", required=True)
    rag_index = rag_sub.add_parser("index", help="chunk, embed and store the sources (RAG_SOURCES_FILE)")
    rag_index.add_argument("--dry-run", action="store_true", help="count only; no writes, no calls")
    rag_index.add_argument("--force", action="store_true", help="delete even when the guard refuses")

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
        elif args.command == "rag" and args.rag_command == "index":
            return await _rag_index(args, engine, sessionmaker)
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
