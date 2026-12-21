"""EPUB flag reconciliation against actual files on disk.

Pure file I/O runs in a worker thread (:func:`asyncio.to_thread`); no DB access
inside :func:`_sweep`.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from copixiv.core import naming as formats
from copixiv.core.models import TaskResult
from copixiv.core.text import has_image_placeholders_bytes
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.log import logger
from copixiv.storage.epub import state

# Rows classified per worker-thread hop.
_SWEEP_CHUNK = 4000

# How many rows one keyset page reads (~20 k tuples ≈ 6 MB peak).
_SWEEP_READ_PAGE = 20_000


async def reconcile_epub_status(
    uow: SqlUnitOfWork,
    *,
    source_registry=None,
) -> TaskResult:
    """Synchronise ``(has_epub, file_missing)`` booleans with actual files on disk."""
    del source_registry
    started = time.monotonic()

    async def _page(after_id: int | None) -> list[tuple[int, str | None, bool, bool]]:
        return await read_transaction(
            uow,
            lambda uw: SQLAlchemyNovelRepository(uw.session).iter_epub_sweep_page(after_id, _SWEEP_READ_PAGE),
        )

    totals = {
        "epub_set": 0,
        "epub_cleared": 0,
        "missing_set": 0,
        "missing_cleared": 0,
    }

    async def _apply(
        ids: list[int],
        *,
        has_epub: bool | None = None,
        file_missing: bool | None = None,
        clear_failures: bool = False,
    ) -> None:
        def _write(uw: SqlUnitOfWork) -> None:
            SQLAlchemyNovelRepository(uw.session).update_epub_flags(
                ids,
                has_epub=has_epub,
                file_missing=file_missing,
            )
            if clear_failures:
                FailedNovelRepository(uw.session).forget_many(set(ids))

        await run_write_transaction(uow, _write)

    examined = 0
    seen = 0
    after_id: int | None = None
    while True:
        rows = await _page(after_id)
        if not rows:
            break
        after_id = rows[-1][0]
        seen += len(rows)

        for start in range(0, len(rows), _SWEEP_CHUNK):
            chunk = rows[start : start + _SWEEP_CHUNK]
            epub_set, epub_cleared, missing_set, missing_cleared = await asyncio.to_thread(
                _sweep,
                chunk,
                examined,
            )
            examined += len(chunk)
            if epub_set:
                await _apply(epub_set, has_epub=True, file_missing=False, clear_failures=True)
                totals["epub_set"] += len(epub_set)
            if epub_cleared:
                await _apply(epub_cleared, has_epub=False)
                totals["epub_cleared"] += len(epub_cleared)
            if missing_set:
                await _apply(missing_set, has_epub=False, file_missing=True)
                totals["missing_set"] += len(missing_set)
            if missing_cleared:
                await _apply(missing_cleared, file_missing=False)
                totals["missing_cleared"] += len(missing_cleared)
            await asyncio.sleep(0)

    if not seen:
        return TaskResult(summary="EPUB 状态检查: 无需修复（空库）")

    logger.info(
        f"check_epub: 本轮 {seen} 行（{time.monotonic() - started:.0f}s），"
        f"epub_set={totals['epub_set']}, epub_cleared={totals['epub_cleared']}, "
        f"missing_set={totals['missing_set']}, missing_cleared={totals['missing_cleared']}"
    )

    parts: list[str] = []
    if totals["epub_set"]:
        parts.append(f"{totals['epub_set']} 本标记为有 EPUB")
    if totals["epub_cleared"]:
        parts.append(f"{totals['epub_cleared']} 本清除 EPUB 标记")
    if totals["missing_set"]:
        parts.append(f"{totals['missing_set']} 本源文件丢失（需重新下载）")
    if totals["missing_cleared"]:
        parts.append(f"{totals['missing_cleared']} 本源文件恢复")
    return TaskResult(
        summary=("EPUB 状态检查: " + (" ".join(parts) if parts else "本轮无变化") + f"（全表 {seen} 行）")
    )


def _sweep(
    rows: list[tuple[int, str | None, bool, bool]],
    offset: int = 0,
) -> tuple[list[int], list[int], list[int], list[int]]:
    """Classify *rows* against the files on disk (runs in a worker thread)."""
    epub_set: list[int] = []
    epub_cleared: list[int] = []
    missing_set: list[int] = []
    missing_cleared: list[int] = []

    for row_no, (novel_id, path_str, has_epub, file_missing) in enumerate(rows, 1):
        if (offset + row_no) % 50000 == 0:
            logger.info(f"check_epub: 已检查 {offset + row_no} 行")

        if not path_str:
            if has_epub or not file_missing:
                missing_set.append(novel_id)
            continue

        txt_path = Path(path_str)
        if not txt_path.is_file():
            if has_epub or not file_missing:
                missing_set.append(novel_id)
            continue

        epub_path = formats.sibling_path(txt_path, formats.EPUB)
        epub_ok, epub_complete = state.inspect_epub(epub_path)
        epub_valid = epub_ok
        if epub_ok and not epub_complete:
            try:
                txt_needs_images = has_image_placeholders_bytes(txt_path.read_bytes())
            except OSError:
                txt_needs_images = False
            epub_valid = not txt_needs_images

        if epub_valid:
            if not has_epub or file_missing:
                epub_set.append(novel_id)
        else:
            if has_epub:
                epub_cleared.append(novel_id)
            if file_missing:
                missing_cleared.append(novel_id)

    return epub_set, epub_cleared, missing_set, missing_cleared


__all__ = [
    "reconcile_epub_status",
]
