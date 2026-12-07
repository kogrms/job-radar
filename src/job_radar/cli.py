"""Operator CLI: `job-radar steps ...`, `backfill`, `notifications ...`, `bot test-message`."""

import argparse
import asyncio
import sys
from datetime import UTC, datetime

from job_radar.config import get_settings
from job_radar.db import make_engine, make_sessionmaker
from job_radar.llm.ledger import Ledger
from job_radar.models import NOTIFICATION_STATUSES
from job_radar.notify import ops as notify_ops
from job_radar.notify.render import Card, render_vacancy
from job_radar.notify.telegram import TelegramClient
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
    bot_sub.add_parser("test-message", help="send one sample message to the owner, bypassing the outbox")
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


def _print_outbox_status(st: notify_ops.OutboxStatus) -> None:
    print("  ".join(f"{k} {v}" for k, v in st.counts.items()))
    if st.paused_until is not None and st.paused_until > datetime.now(UTC):
        print(f"PAUSED until {st.paused_until:%Y-%m-%d %H:%M:%S %Z}: {st.pause_reason}")
    if st.oldest_queued_at is not None:
        print(f"oldest queued: {(datetime.now(UTC) - st.oldest_queued_at).total_seconds() / 3600:.1f} h")
    if st.undecided is not None and st.undecided_at is not None:
        print(f"without a decision (as of {st.undecided_at:%H:%M:%S %Z}): {st.undecided}")
    if st.counts["unknown"] or st.counts["failed"]:
        print(
            "unknown/failed: `job-radar notifications list --status unknown --status failed`, then `resend`"
        )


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
                _print_outbox_status(await notify_ops.outbox_status(session))
        elif args.command == "notifications" and args.notifications_command == "list":
            async with sessionmaker() as session:
                rows = await notify_ops.list_notifications(session, statuses=args.status, limit=args.limit)
            for r in rows:
                title = repr(r.title) if r.title is not None else "(summary)"
                send = f"send {r.send_id} {r.send_status}" if r.send_id is not None else "no send"
                print(f"{r.id:6} {r.kind:8} {r.status:16} {r.decision or '-':8} {send:24} {title}")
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
        elif args.command == "bot" and args.bot_command == "test-message":
            return await _test_message()
        return 0
    finally:
        await engine.dispose()


def main() -> None:
    sys.exit(asyncio.run(_run(_parser().parse_args())))


if __name__ == "__main__":
    main()
