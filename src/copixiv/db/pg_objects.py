"""PostgreSQL-only custom DDL objects (table analyze tuning).

Single source of truth imported by Alembic migrations and test fixtures so
``alembic check`` and PostgreSQL runtime behavior stay identical.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

TABLE_ANALYZE_TUNING_STATEMENTS = (
    "ALTER TABLE novel SET (autovacuum_analyze_scale_factor = 0.02, autovacuum_analyze_threshold = 500)",
)


def install_pg_objects(conn: Connection) -> None:
    """Install table tuning idempotently."""
    for stmt in TABLE_ANALYZE_TUNING_STATEMENTS:
        conn.execute(text(stmt))


def uninstall_pg_objects(conn: Connection) -> None:
    """No-op hook retained for symmetry (legacy ID sequences removed in v3)."""


__all__ = [
    "TABLE_ANALYZE_TUNING_STATEMENTS",
    "install_pg_objects",
    "uninstall_pg_objects",
]
