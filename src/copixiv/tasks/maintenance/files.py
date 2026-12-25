"""``prune_orphan_files`` — reclaim unmanaged files on disk (general lane)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

from pydantic import BaseModel, Field

from copixiv.core import naming as formats
from copixiv.core.models import TaskResult
from copixiv.db.tx import read_transaction
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.system.service import resolve_export_retention_hours
from copixiv.log import logger
from copixiv.sources import build_default_source_registry
from copixiv.storage.orphan_cleanup import (
    EXPORT_FILE_PREFIX,
    CleanupCancelledError,
    collect_empty_dirs,
    collect_orphan_files,
    remove_empty_dirs,
    unlink_files,
)
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register


class PruneOrphanFilesArgs(BaseModel):
    """Parameters for ``prune_orphan_files``."""

    apply: bool = Field(
        default=False,
        description="真正删除。默认 false = 只统计不删（试运行）",
    )
    min_age_days: int = Field(
        default=7,
        ge=0,
        description=(
            "只处理超过这么多天没改动的文件。默认 7：正在下载的书先写文件、后写行，太小会误删在途作品"
        ),
    )


def _collect_expired_exports(
    exports_path: Path,
    min_age_seconds: float,
    now: float,
    *,
    cancel_event: threading.Event | None = None,
) -> list[tuple[Path, int]]:
    """Collect expired ``batch_export_*.zip`` files off the event loop."""
    if not exports_path.is_dir():
        return []
    expired: list[tuple[Path, int]] = []
    for entry in exports_path.glob(f"{EXPORT_FILE_PREFIX}*.zip"):
        if cancel_event is not None and cancel_event.is_set():
            raise CleanupCancelledError
        try:
            st = entry.stat()
        except OSError:
            continue
        if entry.is_file() and (now - st.st_mtime) >= min_age_seconds:
            expired.append((entry, st.st_size))
    return expired


@register(
    "prune_orphan_files",
    description="清理磁盘上没有任何小说行指向的遗留文件（默认只统计不删）",
    args=PruneOrphanFilesArgs,
    lane="general",
)
async def prune_orphan_files(
    args: PruneOrphanFilesArgs,
    ctx: TaskContext,
) -> TaskResult:
    """Reclaim files left behind by deletions that did not finish."""
    if ctx.file_storage is None:
        return TaskResult(summary="孤儿文件清理: 未配置文件存储，跳过")

    root = Path(ctx.file_storage.download_dir).resolve()
    if not root.is_dir():
        return TaskResult(summary=f"孤儿文件清理: 下载目录不存在 {root}")

    id_paths, export_retention_hours = await read_transaction(
        ctx.require_uow(),
        lambda uw: (
            SQLAlchemyNovelRepository(uw.session).list_all_id_paths(),
            resolve_export_retention_hours(uw.session),
        ),
    )
    known_paths: set[Path] = set()
    for _nid, raw_path in id_paths:
        if raw_path:
            resolved = Path(raw_path).resolve()
            known_paths.add(resolved)
            known_paths.add(formats.sibling_path(resolved, formats.EPUB))

    now = time.time()
    try:
        orphans = await asyncio.to_thread(
            collect_orphan_files,
            root,
            known_paths,
            args.min_age_days,
            now,
            cancel_event=ctx.cancel_event,
        )
    except CleanupCancelledError as exc:
        raise asyncio.CancelledError from exc
    if ctx.exports_dir:
        min_age_seconds = max(
            args.min_age_days * 86400,
            export_retention_hours * 3600,
        )
        try:
            expired_exports = await asyncio.to_thread(
                _collect_expired_exports,
                Path(ctx.exports_dir),
                min_age_seconds,
                now,
                cancel_event=ctx.cancel_event,
            )
        except CleanupCancelledError as exc:
            raise asyncio.CancelledError from exc
        orphans.extend(expired_exports)
    registry = ctx.source_registry or build_default_source_registry()
    protected_top_dirs = {formats.source_subdir(s) for s in registry.sources()}

    try:
        empty_dirs = await asyncio.to_thread(
            collect_empty_dirs,
            root,
            protected_top_dirs=protected_top_dirs,
            min_age_days=args.min_age_days,
            now=now,
            assumed_deleted=[path for path, _size in orphans],
            cancel_event=ctx.cancel_event,
        )
    except CleanupCancelledError as exc:
        raise asyncio.CancelledError from exc
    total_bytes = sum(size for _path, size in orphans)
    size_mb = total_bytes / (1024 * 1024)

    if not orphans and not empty_dirs:
        return TaskResult(summary=(f"孤儿文件清理: 没有可回收的文件（{len(id_paths)} 本书全部有主）"))

    if not args.apply:
        if empty_dirs:
            logger.info(
                f"prune_orphan_files: 试运行，可回收 {len(orphans)} 个文件 "
                f"{size_mb:.1f} MB，可清理 {len(empty_dirs)} 个空目录（加 apply=true 才真正删除）"
            )
            return TaskResult(
                summary=(
                    f"孤儿文件清理（试运行）: 可回收 {len(orphans)} 个文件、"
                    f"{size_mb:.1f} MB，可清理 {len(empty_dirs)} 个空目录；未删除任何文件或目录"
                    "（设 apply=true 执行）"
                )
            )
        logger.info(
            f"prune_orphan_files: 试运行，可回收 {len(orphans)} 个文件 "
            f"{size_mb:.1f} MB（加 apply=true 才真正删除）"
        )
        return TaskResult(
            summary=(
                f"孤儿文件清理（试运行）: 可回收 {len(orphans)} 个文件、"
                f"{size_mb:.1f} MB；未删除任何文件"
                "（设 apply=true 执行）"
            )
        )

    try:
        deleted, freed = await asyncio.to_thread(
            unlink_files,
            orphans,
            cancel_event=ctx.cancel_event,
        )
        removed_dirs = await asyncio.to_thread(
            remove_empty_dirs,
            empty_dirs,
            root=root,
            protected_top_dirs=protected_top_dirs,
            cancel_event=ctx.cancel_event,
        )
    except CleanupCancelledError as exc:
        raise asyncio.CancelledError from exc
    logger.info(
        f"prune_orphan_files: 删除 {deleted}/{len(orphans)} 个孤儿文件，"
        f"释放 {freed / (1024 * 1024):.1f} MB，清理 {removed_dirs}/{len(empty_dirs)} 个空目录"
    )
    summary = f"孤儿文件清理: 删除 {deleted} 个文件、释放 {freed / (1024 * 1024):.1f} MB"
    if removed_dirs:
        summary += f"，清理 {removed_dirs} 个空目录"
    if deleted < len(orphans):
        summary += f"（{len(orphans) - deleted} 个删除失败，见日志）"
    return TaskResult(summary=summary)


__all__ = [
    "PruneOrphanFilesArgs",
    "prune_orphan_files",
]
