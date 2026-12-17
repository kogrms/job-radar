"""the fit gate

Revision ID: 2c5bdc068afa
Revises: d381cf3814a9
Create Date: 2026-12-15 21:25:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2c5bdc068afa"
down_revision: str | Sequence[str] | None = "d381cf3814a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_BEFORE = "kind IN ('filtered', 'sample', 'summary')"
KINDS_AFTER = "kind IN ('filtered', 'sample', 'fit_sample', 'summary')"


def upgrade() -> None:
    """Upgrade schema (docs/specs/week-3.md, PR 18b). Every existing row gets gated = false and NULL
    fit_sample_*, so each new constraint holds for it by construction, whatever its kind and fit label."""
    op.add_column("notifications", sa.Column("gated", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("notifications", sa.Column("fit_sample_p", sa.Float(), nullable=True))
    op.add_column("notifications", sa.Column("fit_sample_salt", sa.String(length=32), nullable=True))
    op.add_column("notifications", sa.Column("fit_sample_draw", sa.Float(), nullable=True))
    op.drop_constraint("kind_known", "notifications", type_="check")
    op.create_check_constraint("kind_known", "notifications", KINDS_AFTER)
    op.create_check_constraint(
        "gated_fields",
        "notifications",
        "(gated AND fit_run_id IS NOT NULL AND fit_sample_p IS NOT NULL AND fit_sample_salt IS NOT NULL"
        " AND fit_sample_draw IS NOT NULL)"
        " OR (NOT gated AND fit_sample_p IS NULL AND fit_sample_salt IS NULL AND fit_sample_draw IS NULL)",
    )
    op.create_check_constraint(
        "fit_sample_is_gated_low",
        "notifications",
        "kind != 'fit_sample' OR (gated AND decision IN ('yes', 'unclear') AND fit_label = 'low'"
        " AND fit_sample_draw < fit_sample_p)",
    )
    op.create_check_constraint(
        "gated_shown_is_not_low",
        "notifications",
        "NOT gated OR kind NOT IN ('filtered', 'sample') OR fit_label != 'low'",
    )


def downgrade() -> None:
    """Downgrade schema. Refused while `fit_sample` rows exist: the old schema has no place for them."""
    query = sa.text("SELECT count(*) FROM notifications WHERE kind = 'fit_sample'")
    n = op.get_bind().execute(query).scalar()
    if n:
        raise RuntimeError(f"{n} fit_sample notifications exist: the downgrade would lose their kind")
    op.drop_constraint("gated_shown_is_not_low", "notifications", type_="check")
    op.drop_constraint("fit_sample_is_gated_low", "notifications", type_="check")
    op.drop_constraint("gated_fields", "notifications", type_="check")
    op.drop_constraint("kind_known", "notifications", type_="check")
    op.create_check_constraint("kind_known", "notifications", KINDS_BEFORE)
    op.drop_column("notifications", "fit_sample_draw")
    op.drop_column("notifications", "fit_sample_salt")
    op.drop_column("notifications", "fit_sample_p")
    op.drop_column("notifications", "gated")
