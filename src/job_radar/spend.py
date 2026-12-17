"""What every spender shares: the lock that serializes budget decisions and the start of today's UTC day.

The step engine takes the lock while it claims costly runs; on-demand callers (the RAG index, later the
letter agent) take it while they check the cap and write their ledger row, so the two cannot both spend the
same remaining budget.
"""

# pg_advisory_xact_lock key; any constant unique to this app.
BUDGET_LOCK_KEY = 0x6A72_6275
TODAY_UTC_SQL = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
