"""Local library repository for locally uploaded books."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from copixiv.core.models import SOURCE_LOCAL
from copixiv.db import models
from copixiv.features.sources.entity_resolver import (
    LOCAL_UPLOAD_LOCK_KEY,
    EntityResolver,
    lock_local_uploads,
)


class LocalLibraryRepository:
    """Repository for local library dedup, positive ID allocation, and inserts."""

    def __init__(self, session: Session):
        self.session = session

    def lock_local_uploads(self) -> None:
        """Acquire the transaction-level advisory lock serializing dedup+insert."""
        lock_local_uploads(self.session)

    def next_novel_id(self) -> int:
        """Allocate the next positive surrogate novel ID via ``EntityResolver``."""
        return EntityResolver(self.session).next_novel_id()

    def find_local_duplicate(self, source_key: str) -> tuple[int, str] | None:
        """Return ``(id, title)`` if a local book with *source_key* already exists."""
        row = self.session.execute(
            select(models.Novel.id, models.Novel.title).where(
                models.Novel.source == SOURCE_LOCAL,
                models.Novel.source_key == source_key,
            )
        ).first()
        if row is None:
            return None
        return int(row[0]), str(row[1])

    def get_novel(self, novel_id: int) -> models.Novel | None:
        """Load an existing novel row by primary key."""
        return self.session.get(models.Novel, novel_id)

    def apply_preset_author(
        self,
        novel: models.Novel | None,
        preset_author_id: int,
    ) -> bool:
        """Attach *preset_author_id* onto an existing duplicate."""
        if novel is None:
            return False
        if novel.author_id == preset_author_id:
            return False
        novel.author_id = preset_author_id
        self.session.flush()
        return True

    def mark_epub_done(self, novel: models.Novel) -> None:
        """Record ``has_epub=True, file_missing=False`` after attaching an EPUB original."""
        novel.has_epub = True
        novel.file_missing = False
        self.session.flush()

    def insert_local_novel(
        self,
        *,
        novel_id: int,
        title: str,
        author_id: int | None,
        path: str,
        char_count: int,
        has_epub: bool,
        source_key: str,
        tags: list[str] | None = None,
    ) -> models.Novel:
        """Insert a new local book and flush within the enclosing write transaction."""
        novel = models.Novel(
            id=novel_id,
            title=title,
            author_id=author_id,
            path=path,
            likes=0,
            views=0,
            char_count=char_count,
            series_id=None,
            series_index=None,
            create_time=datetime.now(UTC),
            has_epub=bool(has_epub),
            file_missing=False,
            tags=list(tags) if tags else [],
            is_favourite=False,
            source=SOURCE_LOCAL,
            source_key=source_key,
        )
        self.session.add(novel)
        self.session.flush()
        return novel


__all__ = [
    "LOCAL_UPLOAD_LOCK_KEY",
    "LocalLibraryRepository",
    "lock_local_uploads",
]
