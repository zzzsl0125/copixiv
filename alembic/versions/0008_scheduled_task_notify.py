"""Per-scheduled-task notification override on scheduled_task and task_history.

Revision ID: 0008_scheduled_task_notify
Revises: 0007_multi_source_foundation
Create Date: 2026-12-02 00:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_scheduled_task_notify"
down_revision: str | Sequence[str] | None = "0007_multi_source_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE scheduled_task ADD COLUMN notify BOOLEAN NOT NULL DEFAULT true")
    op.execute("UPDATE scheduled_task SET notify = false WHERE task = 'fix_series_index'")
    op.execute("ALTER TABLE task_history ADD COLUMN notify BOOLEAN")


def downgrade() -> None:
    op.execute("ALTER TABLE task_history DROP COLUMN IF EXISTS notify")
    op.execute("ALTER TABLE scheduled_task DROP COLUMN IF EXISTS notify")
