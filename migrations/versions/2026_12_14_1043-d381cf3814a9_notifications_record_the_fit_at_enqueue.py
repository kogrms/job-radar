"""notifications record the fit at enqueue

Revision ID: d381cf3814a9
Revises: 32ffe0579f65
Create Date: 2026-12-14 10:43:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d381cf3814a9"
down_revision: str | Sequence[str] | None = "32ffe0579f65"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema (docs/specs/week-3.md, PR 18a). Existing rows get NULL: their fit was not recorded."""
    op.add_column("notifications", sa.Column("fit_run_id", sa.BigInteger(), nullable=True))
    op.add_column("notifications", sa.Column("fit_label", sa.String(length=16), nullable=True))
    op.create_foreign_key(
        "notifications_fit_run_id_fkey", "notifications", "step_runs", ["fit_run_id"], ["id"]
    )
    op.create_check_constraint("fit_label_known", "notifications", "fit_label IN ('high', 'low', 'unclear')")
    op.create_check_constraint("fit_fields", "notifications", "(fit_label IS NULL) = (fit_run_id IS NULL)")


def downgrade() -> None:
    """Downgrade schema. Nothing depends on the columns yet."""
    op.drop_constraint("fit_fields", "notifications", type_="check")
    op.drop_constraint("fit_label_known", "notifications", type_="check")
    op.drop_constraint("notifications_fit_run_id_fkey", "notifications", type_="foreignkey")
    op.drop_column("notifications", "fit_label")
    op.drop_column("notifications", "fit_run_id")
