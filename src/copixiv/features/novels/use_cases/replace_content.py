"""Use case: replace a novel's body file in-place with an uploaded TXT/EPUB and lock it."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
from pathlib import Path

from sqlalchemy import select

from copixiv.core import naming as formats
from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.models import SOURCE_LOCAL
from copixiv.db import models
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.log import logger
from copixiv.sources.local import (
    EMPTY_ERROR,
    UploadUnreadable,
    body_fingerprint,
    normalize_text,
    parse_upload,
)
from copixiv.storage import atomic
from copixiv.storage.file_storage import FileStorage


def _stage_file(target: Path, data: bytes, *, root: Path) -> Path:
    """Write *data* to a sibling temp file verified inside *root*."""
    if atomic.resolve_within_root(target, root) is None:
        raise OSError(f"路径落在 download 根之外：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.parent / f".copixiv-{secrets.token_hex(8)}.tmp"
    try:
        staged.write_bytes(data)
    except BaseException:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
        raise
    return staged


def _cleanup_paths(*paths: Path | None) -> None:
    for path in paths:
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def _restore_backups(
    *,
    txt_path: Path,
    epub_path: Path,
    txt_backup: Path | None,
    epub_backup: Path | None,
    created_txt: bool,
    created_epub: bool,
) -> None:
    """Best-effort restore of backed-up files if DB commit fails after swap."""
    if txt_backup is not None and txt_backup.exists():
        with contextlib.suppress(OSError):
            os.replace(txt_backup, txt_path)
    elif created_txt:
        with contextlib.suppress(OSError):
            txt_path.unlink(missing_ok=True)

    if epub_backup is not None and epub_backup.exists():
        with contextlib.suppress(OSError):
            os.replace(epub_backup, epub_path)
    elif created_epub:
        with contextlib.suppress(OSError):
            epub_path.unlink(missing_ok=True)


async def replace_novel_content(
    novel_id: int,
    filename: str,
    data: bytes,
    *,
    uow: SqlUnitOfWork,
    file_storage: FileStorage,
) -> StoredNovel:
    """Replace *novel_id*'s on-disk text/EPUB with an uploaded full book and lock its body.

    Stages new files first, re-checks row existence/path and local fingerprint
    conflicts inside the write transaction, backs up existing files before
    swapping, restores backups on DB failure, and removes stale backups only
    after commit.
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

    old_anchor = file_storage.adopt_anchor(novel.path)
    txt_path = (
        Path(old_anchor)
        if old_anchor is not None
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
    root = Path(file_storage.download_dir)
    next_has_epub = parsed.original is not None
    next_source_key = body_fingerprint(body) if novel.source == SOURCE_LOCAL else None

    staged_txt: Path | None = None
    staged_epub: Path | None = None

    def _stage_all() -> tuple[Path, Path | None]:
        t = _stage_file(txt_path, body.encode("utf-8"), root=root)
        e: Path | None = None
        if parsed.original is not None:
            try:
                e = _stage_file(epub_path, parsed.original, root=root)
            except BaseException:
                _cleanup_paths(t)
                raise
        return t, e

    staged_txt, staged_epub = await asyncio.to_thread(_stage_all)

    swap_state: dict[str, Path | bool | None] = {
        "txt_backup": None,
        "epub_backup": None,
        "swapped": False,
        "created_txt": False,
        "created_epub": False,
    }

    def _commit(tx: SqlUnitOfWork) -> StoredNovel:
        repo = SQLAlchemyNovelRepository(tx.session)
        current = repo.get_by_id(novel_id)
        if current is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        if current.path != novel.path or current.title != novel.title:
            raise ValidationError("作品路径或标题已变更，请重试")

        updates: dict[str, object] = {
            "path": str(txt_path),
            "char_count": len(body),
            "has_epub": next_has_epub,
            "file_missing": False,
            "body_locked": True,
        }
        if current.source == SOURCE_LOCAL and next_source_key is not None:
            dup_id = tx.session.execute(
                select(models.Novel.id)
                .where(
                    models.Novel.source == SOURCE_LOCAL,
                    models.Novel.source_key == next_source_key,
                    models.Novel.id != novel_id,
                )
                .limit(1)
            ).scalar_one_or_none()
            if dup_id is not None:
                raise ValidationError("库中已存在相同正文的本地作品")
            updates["source_key"] = next_source_key

        repo.update_metadata(novel_id, updates)
        pairs = [(current.source, current.source_key)] if current.source and current.source_key else None
        FailedNovelRepository(tx.session).forget_for_novels([novel_id], source_key_pairs=pairs)

        # Back up existing files and swap staged files into place right before commit.
        txt_backup: Path | None = None
        epub_backup: Path | None = None
        created_txt = not txt_path.exists()
        created_epub = staged_epub is not None and not epub_path.exists()
        try:
            if txt_path.exists():
                txt_backup = txt_path.parent / f".copixiv-bak-{secrets.token_hex(8)}.tmp"
                os.replace(txt_path, txt_backup)
            if epub_path.exists():
                epub_backup = epub_path.parent / f".copixiv-bak-{secrets.token_hex(8)}.tmp"
                os.replace(epub_path, epub_backup)
            assert staged_txt is not None
            os.replace(staged_txt, txt_path)
            if staged_epub is not None:
                os.replace(staged_epub, epub_path)
        except BaseException:
            _restore_backups(
                txt_path=txt_path,
                epub_path=epub_path,
                txt_backup=txt_backup,
                epub_backup=epub_backup,
                created_txt=created_txt,
                created_epub=created_epub,
            )
            raise

        swap_state["txt_backup"] = txt_backup
        swap_state["epub_backup"] = epub_backup
        swap_state["swapped"] = True
        swap_state["created_txt"] = created_txt
        swap_state["created_epub"] = created_epub

        updated = repo.get_by_id(novel_id)
        if updated is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        return updated

    try:
        updated = await run_write_transaction(uow, _commit)
    except BaseException:
        if swap_state["swapped"]:
            _restore_backups(
                txt_path=txt_path,
                epub_path=epub_path,
                txt_backup=swap_state["txt_backup"] if isinstance(swap_state["txt_backup"], Path) else None,
                epub_backup=swap_state["epub_backup"]
                if isinstance(swap_state["epub_backup"], Path)
                else None,
                created_txt=bool(swap_state["created_txt"]),
                created_epub=bool(swap_state["created_epub"]),
            )
        _cleanup_paths(staged_txt, staged_epub)
        raise

    # Committed cleanly: remove backup files and any superseded old file path.
    txt_bak = swap_state["txt_backup"] if isinstance(swap_state["txt_backup"], Path) else None
    epub_bak = swap_state["epub_backup"] if isinstance(swap_state["epub_backup"], Path) else None
    await asyncio.to_thread(_cleanup_paths, txt_bak, epub_bak)
    if novel.path and old_anchor is None and novel.path != str(txt_path):
        with contextlib.suppress(OSError):
            await asyncio.to_thread(file_storage.delete_novel_files, novel.path)
            logger.debug("Cleaned orphaned path after replace_content: {}", novel.path)
    return updated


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
