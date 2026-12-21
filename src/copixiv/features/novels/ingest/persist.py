"""Canonical novel-persist helper — shared by the ingest pipeline and single-novel sync."""

from __future__ import annotations

from copixiv.core.draft import NovelDraft
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository


def persist_novels(
    uow: SqlUnitOfWork,
    novels: list[NovelDraft],
    force_update: list[str] | None = None,
) -> int:
    """Upsert *novels* (parent authors/series and display names synced via EntityResolver).

    Returns the number of newly-inserted novels.
    """
    novels = [n for n in novels if n]
    if not novels:
        return 0

    novel_repo = SQLAlchemyNovelRepository(uow.session)
    return novel_repo.upsert_novels(novels, force_update or [])
