"""Add novel.removed_tags tombstone column so manually removed tags do not resurrect on sync.

Revision ID: 0014_novel_removed_tags
Revises: 0013_drop_pixiv_source_defaults
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014_novel_removed_tags"
down_revision: str | Sequence[str] | None = "0013_drop_pixiv_source_defaults"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "novel",
        sa.Column(
            "removed_tags",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("novel", "removed_tags")
