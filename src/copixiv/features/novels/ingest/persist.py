"""Convenience helper for persisting :class:`NovelDraft` rows inside a unit of work."""

from __future__ import annotations

from collections.abc import Sequence

from copixiv.core.draft import NovelDraft
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository


def persist_novels(
    uow: SqlUnitOfWork,
    novels: Sequence[NovelDraft],
) -> int:
    """Insert or update *novels* (returns the number of newly-inserted rows)."""
    cleaned = [n for n in novels if n]
    if not cleaned:
        return 0
    return SQLAlchemyNovelRepository(uow.session).persist_downloaded_novels(cleaned)
