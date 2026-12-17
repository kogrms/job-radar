"""rag index: documents, chunks and embeddings

Revision ID: 7a647f67cba5
Revises: 2c5bdc068afa
Create Date: 2026-12-17 13:40:13.669552

"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


class _Vector(sa.types.UserDefinedType[Any]):
    """pgvector's untyped `vector`, local to this migration so it does not import application code."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "vector"


# revision identifiers, used by Alembic.
revision: str = "7a647f67cba5"
down_revision: str | Sequence[str] | None = "2c5bdc068afa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema (docs/specs/week-4.md, PR 19a). New tables only; nothing existing changes."""
    op.create_table(
        "rag_documents",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("path", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("index_version", sa.String(length=32), nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("path"),
    )
    op.create_table(
        "rag_embeddings",
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("embed_sha", sa.String(length=64), nullable=False),
        sa.Column("embedding", _Vector(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("model", "embed_sha"),
    )
    op.create_table(
        "rag_chunks",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("document_id", sa.BigInteger(), nullable=False),
        sa.Column("strategy", sa.String(length=16), nullable=False),
        sa.Column("ord", sa.Integer(), nullable=False),
        sa.Column("heading_path", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("embed_text", sa.Text(), nullable=False),
        sa.Column("embed_sha", sa.String(length=64), nullable=False),
        sa.Column(
            "tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple'::regconfig, heading_path || ' ' || text)", persisted=True),
            nullable=False,
        ),
        sa.CheckConstraint("strategy IN ('fixed', 'structure')", name="strategy_known"),
        sa.CheckConstraint("char_start >= 0 AND char_end > char_start", name="offsets_valid"),
        sa.ForeignKeyConstraint(["document_id"], ["rag_documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "strategy", "ord"),
    )
    op.create_index("ix_rag_chunks_embed_sha", "rag_chunks", ["embed_sha"], unique=False)
    op.create_index("ix_rag_chunks_tsv", "rag_chunks", ["tsv"], unique=False, postgresql_using="gin")


def downgrade() -> None:
    """Downgrade schema. Drops the index; it is rebuilt from the private sources by `job-radar rag index`."""
    op.drop_index("ix_rag_chunks_tsv", table_name="rag_chunks", postgresql_using="gin")
    op.drop_index("ix_rag_chunks_embed_sha", table_name="rag_chunks")
    op.drop_table("rag_chunks")
    op.drop_table("rag_embeddings")
    op.drop_table("rag_documents")
