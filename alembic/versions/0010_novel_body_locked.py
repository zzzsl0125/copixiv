"""Add novel.body_locked boolean column for in-place local body replacement.

Revision ID: 0010_novel_body_locked
Revises: 0009_v3_schema
Create Date: 2026-12-22 12:15:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_novel_body_locked"
down_revision: str | Sequence[str] | None = "0009_v3_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "novel",
        sa.Column(
            "body_locked",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("novel", "body_locked")
