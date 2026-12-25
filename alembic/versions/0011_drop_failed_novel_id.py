"""Drop redundant failed_novel.novel_id column (keyed strictly by (source, source_key)).

Revision ID: 0011_drop_failed_novel_id
Revises: 0010_novel_body_locked
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_drop_failed_novel_id"
down_revision = "0010_novel_body_locked"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_failed_novel_novel_id", table_name="failed_novel", if_exists=True)
    op.drop_column("failed_novel", "novel_id")


def downgrade() -> None:
    op.add_column("failed_novel", sa.Column("novel_id", sa.BigInteger(), nullable=True))
    op.create_index(
        "ix_failed_novel_novel_id",
        "failed_novel",
        ["novel_id"],
        unique=False,
        postgresql_where=sa.text("novel_id IS NOT NULL"),
    )
