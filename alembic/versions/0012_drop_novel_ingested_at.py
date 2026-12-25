"""Drop unused novel.ingested_at column.

Revision ID: 0012_drop_novel_ingested_at
Revises: 0011_drop_failed_novel_id
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_drop_novel_ingested_at"
down_revision = "0011_drop_failed_novel_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("novel", "ingested_at")


def downgrade() -> None:
    op.add_column(
        "novel",
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
