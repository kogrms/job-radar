"""What every spender shares: the lock that serializes budget decisions, the start of today's UTC day, and
the eval's share of the daily cap.

The step engine takes the lock while it claims costly runs; on-demand callers (the RAG index, later the
letter agent) take it while they check the cap and write their ledger row, so the two cannot both spend the
same remaining budget.
"""

# pg_advisory_xact_lock key; any constant unique to this app.
BUDGET_LOCK_KEY = 0x6A72_6275
TODAY_UTC_SQL = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"

# An eval (rag eval, the judge check, later the letter eval) spends only while the day's total, pipeline
# included, stays under this share of the daily cap: the rest is the pipeline's. The busiest pipeline day
# so far (a backfill) spent 45% of the $2 cap.
EVAL_CAP_SHARE = 0.5


def eval_cap_usd(daily_cap_usd: float) -> float:
    return daily_cap_usd * EVAL_CAP_SHARE
