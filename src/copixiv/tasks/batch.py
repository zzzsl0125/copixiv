"""Background task: batch export (ZIP building).

Registered under ``batch_export``.  Runs inside the task system
(the user can close the page — the export continues).
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.models import TaskResult
from copixiv.db.tx import read_transaction
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.features.novels.use_cases.batch_operations import BATCH_ID_CHUNK_SIZE
from copixiv.features.system.service import (
    resolve_effective_export_format,
    resolve_export_retention_hours,
)
from copixiv.log import logger
from copixiv.storage.epub.builder import SeriesBookSpec, SeriesChapterSource
from copixiv.storage.orphan_cleanup import EXPORT_FILE_PREFIX
from copixiv.storage.zip import ExportCancelledError, SeriesExportEntry, build_batch_zip_to_file
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register

EXPORT_TASK_NAME = "batch_export"


class BatchExportArgs(BaseModel):
    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    format_mode: str | None = None
    zip_name: str | None = None
    naming_template: str | None = None
    merge_series: bool = True


_EXPORT_MAX_AGE_SECONDS = 24 * 3600


@register(
    EXPORT_TASK_NAME,
    description="把选中小说打包成 ZIP 导出",
    args=BatchExportArgs,
    lane="general",
)
async def batch_export(args: BatchExportArgs, ctx: TaskContext) -> TaskResult:
    """Build the export ZIP as a background task from typed ``{novel_ids, series_ids}``."""
    novel_ids = sorted({int(i) for i in args.novel_ids})
    series_ids = sorted({int(i) for i in args.series_ids})
    if not novel_ids and not series_ids:
        raise ValidationError("没有可导出的小说")

    if ctx.task_id is None:
        raise ValidationError("导出任务缺少 task_id，无法生成可下载的文件")

    if ctx.uow is not None:
        retention_hours, default_fmt = await read_transaction(
            ctx.uow,
            lambda uw: (
                resolve_export_retention_hours(uw.session),
                resolve_effective_export_format(uw.session),
            ),
        )
    else:
        retention_hours, default_fmt = 24, "txt"
    effective_format_mode = args.format_mode or default_fmt

    export_dir = Path(ctx.exports_dir)
    download_root = Path(ctx.require_file_storage().download_dir)
    await asyncio.to_thread(_prepare_export_dir, export_dir, max_age_seconds=retention_hours * 3600)

    await ctx.report_progress("批量导出进行中：收集小说信息…")

    export_items: list[StoredNovel | SeriesExportEntry] = []
    explicit_series_set: set[int] = set(series_ids)

    if args.merge_series:
        # 1. Explicit series_ids always export as merged series books
        for i in range(0, len(series_ids), BATCH_ID_CHUNK_SIZE):
            if ctx.cancel_event.is_set():
                raise asyncio.CancelledError
            sid_chunk = series_ids[i : i + BATCH_ID_CHUNK_SIZE]

            def _read_explicit_series(uw, chunk: list[int] = sid_chunk):
                return SQLAlchemyNovelRepository(uw.session).get_series_book_bundles(chunk)

            bundles = await read_transaction(ctx.uow, _read_explicit_series)
            for sid in sid_chunk:
                series_meta, chapters = bundles.get(sid, (None, []))
                if chapters:
                    export_items.append(_build_series_export_entry(sid, series_meta, chapters))

        # 2. Explicit novel_ids export as individual novels (excluding chapters already in series_ids)
        novels: list[StoredNovel] = []
        for i in range(0, len(novel_ids), BATCH_ID_CHUNK_SIZE):
            chunk = novel_ids[i : i + BATCH_ID_CHUNK_SIZE]

            def _read_chunk(uw, chunk: list[int] = chunk) -> list[StoredNovel]:
                return SQLAlchemyNovelRepository(uw.session).get_novels_by_ids(chunk)

            novels.extend(await read_transaction(ctx.uow, _read_chunk))

        for novel in novels:
            if novel.series_id is None or novel.series_id not in explicit_series_set:
                export_items.append(novel)

        total = len(series_ids) + len(novel_ids)
    else:
        # Unmerged export: expand explicit series_ids to individual chapters
        all_nids = set(novel_ids)
        if series_ids:
            expanded = await read_transaction(
                ctx.uow,
                lambda uw: SQLAlchemyNovelRepository(uw.session).list_novel_ids_by_series(series_ids),
            )
            all_nids.update(expanded)
        ordered_nids = sorted(all_nids)
        total = len(ordered_nids)
        for i in range(0, len(ordered_nids), BATCH_ID_CHUNK_SIZE):
            chunk = ordered_nids[i : i + BATCH_ID_CHUNK_SIZE]

            def _read_unmerged_chunk(uw, chunk: list[int] = chunk) -> list[StoredNovel]:
                return SQLAlchemyNovelRepository(uw.session).get_novels_by_ids(chunk)

            export_items.extend(await read_transaction(ctx.uow, _read_unmerged_chunk))

    if not export_items:
        raise ValidationError("所选小说均不存在")

    await ctx.report_progress(f"批量导出进行中：打包中（共 {total} 篇）…")

    loop = asyncio.get_running_loop()
    last_progress_at = 0.0
    pending_progress: Future[None] | None = None

    def on_progress(processed: int, _total: int) -> None:
        nonlocal last_progress_at, pending_progress
        now = time.monotonic()
        if now - last_progress_at < 3 or ctx.task_id is None:
            return
        if pending_progress is not None and not pending_progress.done():
            return
        last_progress_at = now
        pending_progress = asyncio.run_coroutine_threadsafe(
            ctx.report_progress(f"批量导出进行中：打包中 {processed}/{total} 篇"),
            loop,
        )

    out_path = export_dir / f"{EXPORT_FILE_PREFIX}{ctx.task_id}.zip"
    try:
        try:
            size_bytes, added_count, missing = await asyncio.to_thread(
                build_batch_zip_to_file,
                export_items,
                out_path,
                effective_format_mode,
                args.naming_template,
                on_progress,
                download_root=download_root,
                cancel_event=ctx.cancel_event,
            )
        except ExportCancelledError as exc:
            raise asyncio.CancelledError from exc
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
    finally:
        if pending_progress is not None:
            with suppress(Exception):
                await asyncio.wrap_future(pending_progress)

    if not added_count:
        raise NotFoundError("未找到可下载的有效文件")

    size_mb = size_bytes / 1024 / 1024
    count_label = f"{added_count}/{total}" if added_count < total else str(total)
    summary = f"批量导出完成：共 {count_label} 篇（{size_mb:.1f} MB），可在任务管理点击下载"
    if missing:
        summary += f"，缺失文件 {len(missing)} 篇"
    return TaskResult(summary=summary)


def _build_series_export_entry(
    series_id: int,
    series_meta: dict[str, Any] | None,
    chapters: list[StoredNovel],
) -> SeriesExportEntry:
    rep = max(chapters, key=lambda ch: ch.id)
    book_title = (
        ((series_meta or {}).get("series_name") or "").strip()
        or next((ch.series_name for ch in chapters if ch.series_name), None)
        or rep.title
        or f"系列 #{series_id}"
    )
    author_id = (
        (series_meta or {}).get("author_id")
        if (series_meta or {}).get("author_id") is not None
        else (
            rep.author_id
            if rep.author_id is not None
            else next((ch.author_id for ch in chapters if ch.author_id is not None), None)
        )
    )
    author_name = (
        ((series_meta or {}).get("author_name") or "").strip()
        or rep.author_name
        or next((ch.author_name for ch in chapters if ch.author_name), None)
    )
    source = str((series_meta or {}).get("source") or rep.source or "").strip()
    if not source:
        raise ValueError(f"Series {series_id} is missing source")
    total_text = sum(max(0, ch.char_count) for ch in chapters)
    max_like = max(ch.likes for ch in chapters)
    max_view = max(ch.views for ch in chapters)
    agg_has_epub = any(bool(ch.has_epub) for ch in chapters)
    create_times = [ch.create_time for ch in chapters if ch.create_time is not None]
    max_ct = max(create_times) if create_times else None
    chapter_sources = [
        SeriesChapterSource(
            novel_id=ch.id,
            title=ch.title,
            series_index=ch.series_index,
            text_path=Path(ch.path),
        )
        for ch in chapters
        if ch.path
    ]
    spec = SeriesBookSpec(
        series_id=series_id,
        title=book_title,
        author_name=author_name,
        source=source,
        chapters=chapter_sources,
    )
    return SeriesExportEntry(
        spec=spec,
        id=rep.id,
        title=book_title,
        author_id=author_id,
        author_name=author_name,
        like=max_like,
        view=max_view,
        text=total_text,
        create_time=max_ct,
        has_epub=agg_has_epub,
        source=source,
    )


def _prepare_export_dir(
    export_dir: Path,
    *,
    max_age_seconds: int = _EXPORT_MAX_AGE_SECONDS,
) -> None:
    export_dir.mkdir(parents=True, exist_ok=True)
    _sweep_old_exports(export_dir, max_age_seconds=max_age_seconds)


def _sweep_old_exports(
    export_dir: Path,
    *,
    max_age_seconds: int = _EXPORT_MAX_AGE_SECONDS,
) -> None:
    """Delete export files older than *max_age_seconds* so the download dir never fills up."""
    now = time.time()
    for p in export_dir.glob(f"{EXPORT_FILE_PREFIX}*.zip"):
        try:
            if now - p.stat().st_mtime > max_age_seconds:
                p.unlink(missing_ok=True)
        except OSError:
            logger.exception("清理旧导出文件失败: {}", p)
