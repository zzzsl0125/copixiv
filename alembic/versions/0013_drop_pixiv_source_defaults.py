"""Drop pixiv-specific defaults on entity/failure source columns.

Revision ID: 0013_drop_pixiv_source_defaults
Revises: 0012_drop_novel_ingested_at
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_drop_pixiv_source_defaults"
down_revision = "0012_drop_novel_ingested_at"
branch_labels = None
depends_on = None

_TABLES: tuple[str, ...] = ("author", "series", "novel", "failed_novel")


def upgrade() -> None:
    for table in _TABLES:
        op.alter_column(table, "source", server_default=None)


def downgrade() -> None:
    for table in _TABLES:
        op.alter_column(table, "source", server_default=sa.text("'pixiv'::text"))
