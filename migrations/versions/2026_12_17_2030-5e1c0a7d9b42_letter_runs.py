"""letter runs, the ledger's link to them, and two new call outcomes

Revision ID: 5e1c0a7d9b42
Revises: 7a647f67cba5
Create Date: 2026-12-17 20:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "5e1c0a7d9b42"
down_revision: str | Sequence[str] | None = "7a647f67cba5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = "'started', 'ok', 'invalid', 'refusal', 'transient_error', 'permanent_error', 'out_of_credits'"
OUTCOMES_BEFORE = f"outcome IN ({_OLD})"
OUTCOMES_AFTER = f"outcome IN ({_OLD}, 'incomplete', 'cancelled')"
STATUSES = "status IN ('running', 'done', 'invalid', 'failed', 'cancelled')"
ERROR_CLASSES = (
    "error_class IS NULL OR error_class IN ('provider_error', 'refusal', 'out_of_credits', 'daily_cap',"
    " 'retries_exhausted', 'truncated', 'ledger', 'interrupted', 'internal')"
)


def upgrade() -> None:
    """Upgrade schema (docs/specs/week-4.md, PR 19c). A new table, a nullable column and a wider outcome list:
    every existing row satisfies the new constraints as it is."""
    op.create_table(
        "letter_runs",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("vacancy_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("retrieval", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "searches",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("first_text", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("stripped_text", sa.Text(), nullable=True),
        sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_class", sa.String(length=32), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column(
            "heartbeat_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(STATUSES, name="status_known"),
        sa.CheckConstraint(ERROR_CLASSES, name="error_class_known"),
        sa.CheckConstraint("status != 'failed' OR error_class IS NOT NULL", name="failed_has_class"),
        sa.CheckConstraint("status != 'done' OR text IS NOT NULL", name="done_has_text"),
        sa.ForeignKeyConstraint(["vacancy_id"], ["vacancies.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_letter_runs_vacancy", "letter_runs", ["vacancy_id"], unique=False)
    op.create_index(
        "ix_letter_runs_running",
        "letter_runs",
        ["heartbeat_at"],
        unique=False,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.add_column("llm_calls", sa.Column("letter_run_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(None, "llm_calls", "letter_runs", ["letter_run_id"], ["id"])
    op.create_index("ix_llm_calls_letter_run", "llm_calls", ["letter_run_id"], unique=False)
    op.drop_constraint("outcome_known", "llm_calls", type_="check")
    op.create_check_constraint("outcome_known", "llm_calls", OUTCOMES_AFTER)


def downgrade() -> None:
    """Downgrade schema. Refused while letter runs or rows with the new outcomes exist: the old schema has no
    place for them."""
    bind = op.get_bind()
    runs = bind.execute(sa.text("SELECT count(*) FROM letter_runs")).scalar()
    calls = bind.execute(
        sa.text("SELECT count(*) FROM llm_calls WHERE outcome IN ('incomplete', 'cancelled')")
    ).scalar()
    if runs or calls:
        raise RuntimeError(
            f"{runs} letter runs and {calls} calls with new outcomes exist: the downgrade would lose them"
        )
    op.drop_constraint("outcome_known", "llm_calls", type_="check")
    op.create_check_constraint("outcome_known", "llm_calls", OUTCOMES_BEFORE)
    op.drop_index("ix_llm_calls_letter_run", table_name="llm_calls")
    op.drop_constraint("llm_calls_letter_run_id_fkey", "llm_calls", type_="foreignkey")
    op.drop_column("llm_calls", "letter_run_id")
    op.drop_index(
        "ix_letter_runs_running", table_name="letter_runs", postgresql_where=sa.text("status = 'running'")
    )
    op.drop_index("ix_letter_runs_vacancy", table_name="letter_runs")
    op.drop_table("letter_runs")
