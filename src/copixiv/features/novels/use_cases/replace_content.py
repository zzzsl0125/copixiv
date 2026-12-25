"""Use case: replace a novel's body file in-place with an uploaded TXT/EPUB and lock it."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from copixiv.core import naming as formats
from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.sources.local import (
    EMPTY_ERROR,
    UploadUnreadable,
    normalize_text,
    parse_upload,
)
from copixiv.storage import atomic
from copixiv.storage.file_storage import FileStorage


async def replace_novel_content(
    novel_id: int,
    filename: str,
    data: bytes,
    *,
    uow: SqlUnitOfWork,
    file_storage: FileStorage,
) -> StoredNovel:
    """Replace *novel_id*'s on-disk text/EPUB with an uploaded full book and lock its body.

    - Uploaded ``.txt``: atomically overwrites the target ``.txt``, removes any stale
      sibling ``.epub``, and sets ``has_epub=False``.
    - Uploaded ``.epub``: atomically writes both the sibling ``.epub`` and extracted
      ``.txt``, and sets ``has_epub=True``.
    - Sets ``char_count=len(body)``, ``file_missing=False``, ``body_locked=True``,
      and clears any recorded failure for *novel_id*.
    """
    try:
        parsed = await asyncio.to_thread(parse_upload, filename, data)
    except UploadUnreadable as exc:
        raise ValidationError(str(exc)) from exc

    body = normalize_text(parsed.body)
    if not body:
        raise ValidationError(EMPTY_ERROR)

    novel = await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).get_by_id(novel_id),
    )
    if novel is None:
        raise NotFoundError(f"Novel {novel_id} not found")

    anchor = file_storage.adopt_anchor(novel.path)
    txt_path = (
        Path(anchor)
        if anchor is not None
        else file_storage.novel_text_path(
            novel.id,
            novel.title,
            source=novel.source,
            series_id=novel.series_id,
            series_name=novel.series_name,
            series_index=novel.series_index,
        )
    )
    epub_path = formats.sibling_path(txt_path, formats.EPUB)
    root = file_storage._root
    next_has_epub = parsed.original is not None

    def _write_disk() -> None:
        atomic.write_text_atomic(txt_path, body, root=root)
        if parsed.original is not None:
            atomic.write_atomic(epub_path, parsed.original, root=root)
        else:
            with contextlib.suppress(OSError):
                epub_path.unlink(missing_ok=True)

    await asyncio.to_thread(_write_disk)

    def _commit(tx: SqlUnitOfWork) -> StoredNovel:
        repo = SQLAlchemyNovelRepository(tx.session)
        current = repo.get_by_id(novel_id)
        if current is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        repo.update_metadata(
            novel_id,
            {
                "path": str(txt_path),
                "char_count": len(body),
                "has_epub": next_has_epub,
                "file_missing": False,
                "body_locked": True,
            },
        )
        pairs = (
            [(current.source, current.source_key)]
            if current.source and current.source_key
            else None
        )
        FailedNovelRepository(tx.session).forget_for_novels([novel_id], source_key_pairs=pairs)
        updated = repo.get_by_id(novel_id)
        if updated is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        return updated

    return await run_write_transaction(uow, _commit)


async def unlock_novel_body(
    novel_id: int,
    *,
    uow: SqlUnitOfWork,
) -> StoredNovel:
    """Clear ``body_locked`` on *novel_id* so subsequent syncs/ingests may update its body."""

    def _commit(tx: SqlUnitOfWork) -> StoredNovel:
        repo = SQLAlchemyNovelRepository(tx.session)
        current = repo.get_by_id(novel_id)
        if current is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        repo.update_metadata(novel_id, {"body_locked": False})
        updated = repo.get_by_id(novel_id)
        if updated is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        return updated

    return await run_write_transaction(uow, _commit)


__all__ = [
    "replace_novel_content",
    "unlock_novel_body",
]
