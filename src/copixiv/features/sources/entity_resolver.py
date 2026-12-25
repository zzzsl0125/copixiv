"""Cross-source entity resolution using positive IDENTITY primary keys."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session

from copixiv.db import delta as engine_delta
from copixiv.db import models

LOCAL_UPLOAD_LOCK_KEY = "copixiv.library.local_upload"


def lock_local_uploads(session: Session) -> None:
    """Acquire a transaction-scoped advisory lock serializing local upload dedup and inserts."""
    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": LOCAL_UPLOAD_LOCK_KEY},
    )


class EntityResolver:
    """Resolve ``(source, source_key)`` pairs into internal positive numeric entity IDs."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def next_novel_id(self) -> int:
        """Allocate the next positive IDENTITY id from ``novel.id``'s sequence."""
        return int(
            self.session.execute(
                sa_text("SELECT nextval(pg_get_serial_sequence('novel', 'id'))")
            ).scalar_one()
        )

    def allocate_novel_ids(self, count: int) -> list[int]:
        """Allocate *count* positive IDENTITY ids from ``novel.id``'s sequence."""
        if count <= 0:
            return []
        rows = (
            self.session.execute(
                sa_text(
                    "SELECT nextval(pg_get_serial_sequence('novel', 'id')) FROM generate_series(1, :count)"
                ),
                {"count": int(count)},
            )
            .scalars()
            .all()
        )
        return [int(r) for r in rows]

    def sync_sequence(self, table: str, pk_col: str, min_next_val: int | None = None) -> None:
        """Advance an identity column's sequence past any explicitly inserted PK."""
        if min_next_val is not None:
            self.session.execute(
                sa_text(
                    f"""
                    SELECT setval(
                        pg_get_serial_sequence('{table}', '{pk_col}'),
                        GREATEST(
                            COALESCE((SELECT MAX({pk_col}) FROM {table}), 0) + 1,
                            :min_next_val
                        ),
                        false
                    )
                    """
                ),
                {"min_next_val": int(min_next_val)},
            )
            return
        self.session.execute(
            sa_text(
                f"""
                SELECT setval(
                    pg_get_serial_sequence('{table}', '{pk_col}'),
                    GREATEST(COALESCE((SELECT MAX({pk_col}) FROM {table}), 0), 0) + 1,
                    false
                )
                """
            )
        )

    def resolve_author(
        self,
        source: str,
        source_key: str,
        *,
        name: str | None = None,
    ) -> int:
        """Resolve ``(source, source_key)`` into a positive ``author_id``."""
        row = self.session.execute(
            select(models.Author.author_id, models.Author.author_name).where(
                models.Author.source == source,
                models.Author.source_key == source_key,
            )
        ).one_or_none()
        if row is not None:
            aid = int(row[0])
            if name and row[1] != name:
                self.session.execute(
                    update(models.Author).where(models.Author.author_id == aid).values(author_name=name)
                )
                self._mark_author_novels_dirty(aid)
            return aid

        if source_key.startswith("name:"):
            ci_row = self.session.execute(
                select(models.Author.author_id, models.Author.author_name)
                .where(
                    models.Author.source == source,
                    func.lower(models.Author.source_key) == source_key.lower(),
                )
                .order_by(models.Author.author_id.asc())
            ).first()
            if ci_row is not None:
                aid = int(ci_row[0])
                if name and not ci_row[1]:
                    self.session.execute(
                        update(models.Author).where(models.Author.author_id == aid).values(author_name=name)
                    )
                    self._mark_author_novels_dirty(aid)
                return aid

        self.session.execute(
            postgresql_insert(models.Author)
            .values(
                source=source,
                source_key=source_key,
                author_name=name,
            )
            .on_conflict_do_nothing(index_elements=["source", "source_key"])
        )
        existing_id, existing_name = self.session.execute(
            select(models.Author.author_id, models.Author.author_name).where(
                models.Author.source == source,
                models.Author.source_key == source_key,
            )
        ).one()
        aid = int(existing_id)
        if name and existing_name != name:
            self.session.execute(
                update(models.Author).where(models.Author.author_id == aid).values(author_name=name)
            )
            self._mark_author_novels_dirty(aid)
        return aid

    def resolve_series(
        self,
        source: str,
        source_key: str,
        *,
        name: str | None = None,
        author_id: int | None = None,
        overwrite_author: bool = True,
    ) -> int:
        """Resolve ``(source, source_key)`` into a positive ``series_id``."""
        row = self.session.execute(
            select(
                models.Series.series_id,
                models.Series.series_name,
                models.Series.author_id,
            ).where(
                models.Series.source == source,
                models.Series.source_key == source_key,
            )
        ).one_or_none()
        if row is not None:
            sid = int(row[0])
            updates: dict[str, Any] = {}
            if name and row[1] != name:
                updates["series_name"] = name
            if author_id is not None and row[2] != author_id and (overwrite_author or row[2] is None):
                updates["author_id"] = author_id
            if updates:
                self.session.execute(
                    update(models.Series).where(models.Series.series_id == sid).values(**updates)
                )
                self._mark_series_novels_dirty(sid)
            return sid

        self.session.execute(
            postgresql_insert(models.Series)
            .values(
                source=source,
                source_key=source_key,
                series_name=name,
                author_id=author_id,
            )
            .on_conflict_do_nothing(index_elements=["source", "source_key"])
        )
        existing_id, existing_name, existing_author_id = self.session.execute(
            select(
                models.Series.series_id,
                models.Series.series_name,
                models.Series.author_id,
            ).where(
                models.Series.source == source,
                models.Series.source_key == source_key,
            )
        ).one()
        sid = int(existing_id)
        updates = {}
        if name and existing_name != name:
            updates["series_name"] = name
        if (
            author_id is not None
            and existing_author_id != author_id
            and (overwrite_author or existing_author_id is None)
        ):
            updates["author_id"] = author_id
        if updates:
            self.session.execute(
                update(models.Series).where(models.Series.series_id == sid).values(**updates)
            )
            self._mark_series_novels_dirty(sid)
        return sid

    def _mark_author_novels_dirty(self, author_id: int) -> None:
        nids = (
            self.session.execute(select(models.Novel.id).where(models.Novel.author_id == author_id))
            .scalars()
            .all()
        )
        if nids:
            engine_delta.record_novel_upserts(self.session, [int(nid) for nid in nids])
        sids = (
            self.session.execute(select(models.Series.series_id).where(models.Series.author_id == author_id))
            .scalars()
            .all()
        )
        if sids:
            engine_delta.record_series_dirty(self.session, [int(sid) for sid in sids])

    def _mark_series_novels_dirty(self, series_id: int) -> None:
        nids = (
            self.session.execute(select(models.Novel.id).where(models.Novel.series_id == series_id))
            .scalars()
            .all()
        )
        if nids:
            engine_delta.record_novel_upserts(self.session, [int(nid) for nid in nids])
        engine_delta.record_series_dirty(self.session, [series_id])


__all__ = [
    "EntityResolver",
    "LOCAL_UPLOAD_LOCK_KEY",
    "lock_local_uploads",
]
