"""Cross-source entity resolution using v3 positive IDENTITY primary keys."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session

from copixiv.core.models import SOURCE_PIXIV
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

    def ensure_author_id(
        self,
        author_id: int,
        *,
        source: str = SOURCE_PIXIV,
        source_key: str | None = None,
        name: str | None = None,
    ) -> int:
        """Ensure an explicit positive ``author_id`` row exists without overwriting other sources."""
        aid = int(author_id)
        if aid <= 0:
            raise ValueError(f"author_id must be positive, got {aid}")
        existing = self.session.get(models.Author, aid)
        if existing is not None:
            if (
                name
                and (
                    not existing.author_name
                    or (
                        existing.source == source
                        and (source_key is None or existing.source_key == source_key)
                    )
                )
                and existing.author_name != name
            ):
                existing.author_name = name
                self.session.flush()
                self._mark_author_novels_dirty(aid)
            return aid

        key = source_key if source_key is not None else str(aid)
        inserted = self.session.execute(
            postgresql_insert(models.Author)
            .values(
                author_id=aid,
                author_name=name,
                source=source,
                source_key=key,
            )
            .on_conflict_do_nothing()
            .returning(models.Author.author_id)
        ).scalar_one_or_none()
        if inserted is not None:
            self.sync_sequence("author", "author_id", aid + 1)
            return aid

        # Another row already holds (source, source_key) — return that PK if present.
        by_key = self.session.execute(
            select(models.Author.author_id).where(
                models.Author.source == source,
                models.Author.source_key == key,
            )
        ).scalar_one_or_none()
        return int(by_key) if by_key is not None else aid

    def ensure_series_id(
        self,
        series_id: int,
        *,
        source: str = SOURCE_PIXIV,
        source_key: str | None = None,
        name: str | None = None,
        author_id: int | None = None,
        overwrite_author: bool = True,
    ) -> int:
        """Ensure an explicit positive ``series_id`` row exists without overwriting other sources."""
        sid = int(series_id)
        if sid <= 0:
            raise ValueError(f"series_id must be positive, got {sid}")
        existing = self.session.get(models.Series, sid)
        if existing is not None:
            changed = False
            same_entity = existing.source == source and (
                source_key is None or existing.source_key == source_key
            )
            if name and (not existing.series_name or same_entity) and existing.series_name != name:
                existing.series_name = name
                changed = True
            if (
                author_id is not None
                and same_entity
                and existing.author_id != author_id
                and (overwrite_author or existing.author_id is None)
            ):
                existing.author_id = author_id
                changed = True
            if changed:
                self.session.flush()
                self._mark_series_novels_dirty(sid)
            return sid

        key = source_key if source_key is not None else str(sid)
        inserted = self.session.execute(
            postgresql_insert(models.Series)
            .values(
                series_id=sid,
                series_name=name,
                author_id=author_id,
                source=source,
                source_key=key,
            )
            .on_conflict_do_nothing()
            .returning(models.Series.series_id)
        ).scalar_one_or_none()
        if inserted is not None:
            self.sync_sequence("series", "series_id", sid + 1)
            return sid

        by_key = self.session.execute(
            select(models.Series.series_id).where(
                models.Series.source == source,
                models.Series.source_key == key,
            )
        ).scalar_one_or_none()
        return int(by_key) if by_key is not None else sid

    def resolve_author(
        self,
        source: str,
        source_key: str,
        *,
        name: str | None = None,
        preferred_id: int | None = None,
    ) -> int:
        """Resolve ``(source, source_key)`` into a positive ``author_id`` safely."""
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

        if preferred_id is None and source == SOURCE_PIXIV and source_key.isdigit() and int(source_key) > 0:
            preferred_id = int(source_key)
        if preferred_id is not None and int(preferred_id) > 0:
            pid = int(preferred_id)
            inserted = self.session.execute(
                postgresql_insert(models.Author)
                .values(
                    author_id=pid,
                    source=source,
                    source_key=source_key,
                    author_name=name,
                )
                .on_conflict_do_nothing()
                .returning(models.Author.author_id)
            ).scalar_one_or_none()
            if inserted is not None:
                self.sync_sequence("author", "author_id", pid + 1)
                return pid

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
        preferred_id: int | None = None,
        overwrite_author: bool = True,
    ) -> int:
        """Resolve ``(source, source_key)`` into a positive ``series_id`` safely."""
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

        if preferred_id is None and source == SOURCE_PIXIV and source_key.isdigit() and int(source_key) > 0:
            preferred_id = int(source_key)
        if preferred_id is not None and int(preferred_id) > 0:
            pid = int(preferred_id)
            inserted = self.session.execute(
                postgresql_insert(models.Series)
                .values(
                    series_id=pid,
                    source=source,
                    source_key=source_key,
                    series_name=name,
                    author_id=author_id,
                )
                .on_conflict_do_nothing()
                .returning(models.Series.series_id)
            ).scalar_one_or_none()
            if inserted is not None:
                self.sync_sequence("series", "series_id", pid + 1)
                return pid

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
