"""Multi-chapter external source ingestor (books, chapters, single-chapter sync, and failure retry)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from copixiv.core.draft import build_novel
from copixiv.core.exceptions import NotFoundError, SourceChallengeError, ValidationError
from copixiv.core.sources import (
    BookChapterSource,
    ExternalBookOutline,
    ExternalChapterEntry,
    SourceCapability,
    SourceCredentialRecord,
    SourcePlugin,
    SourceRuntimeConfig,
)
from copixiv.core.text import has_image_placeholders, parse_tags
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.features.novels.repo.write_repo import merge_upstream_tags
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.system.service import resolve_failed_max_retries
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.log import logger
from copixiv.sources.registry import SourceRegistry

from .book_persist import (
    _settle_chapter_assets,
    load_existing_rows_by_key,
    load_series_sibling_paths,
    persist_and_process_chapters,
    read_existing_one,
    record_chapter_failure,
)
from .book_types import (
    DEFAULT_BOOK_BATCH_SIZE,
    BookIngestOutcome,
    BookOutcomeAccumulator,
    _ExistingChapterRow,
    _extract_retry_target,
    _FetchedChapterItem,
    _format_create_time,
    _invoke_fetch_chapter,
    _merge_sticky_book_author,
    _normalize_utc_datetime,
    _PersistBatchResult,
    _RetryTarget,
    _split_chapter_key,
    load_source_runtime_and_creds,
)

if TYPE_CHECKING:
    from copixiv.features.sources.service import SourceService


@dataclass(frozen=True)
class _ChapterFetchTarget:
    source_key: str
    book_key: str
    chapter_key: str
    series_index: int | None
    fallback_title: str
    known_novel_id: int | None = None
    use_chapter_series_index: bool = False


@dataclass
class _FetchProgressState:
    total: int
    format_message: Callable[[int, int, int], str]
    processed: int = 0
    persisted: int = 0
    last_progress_at: float = field(default_factory=time.monotonic)


class BookChapterIngestor:
    """Ingest, sync, and retry pipeline for multi-chapter book/chapter external sources."""

    DEFAULT_BATCH_SIZE = DEFAULT_BOOK_BATCH_SIZE

    def __init__(
        self,
        *,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        source_registry: SourceRegistry | None = None,
        source_service: SourceService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._file_storage = file_storage
        self._image_downloader = image_downloader
        self._source_service = source_service
        self._source_registry: SourceRegistry | None = (
            source_registry if source_registry is not None else getattr(source_service, "registry", None)
        )

    def _require_plugin(
        self,
        source: str,
        *,
        capability: SourceCapability | None = None,
    ) -> BookChapterSource:
        if self._source_service is not None:
            plugin: SourcePlugin | None = self._source_service.require_enabled(source)
        else:
            if self._source_registry is None:
                raise ValidationError(f"未配置书源注册表，无法处理 {source}")
            plugin = self._source_registry.get(source)
            if plugin is None:
                raise ValidationError(f"未知书源: {source}")
        assert plugin is not None

        if capability is not None and not plugin.manifest.has_capability(capability):
            raise ValidationError(f"书源 {plugin.manifest.display_name} 不支持该操作")
        if not isinstance(plugin, BookChapterSource):
            raise ValidationError(f"书源 {plugin.manifest.display_name} 不支持章节抓取操作")
        return plugin

    async def _record_failure(
        self,
        uow: SqlUnitOfWork,
        *,
        outcome: BookOutcomeAccumulator,
        source: str,
        source_key: str,
        title: str | None,
        reason: str,
        book_id: str,
        chapter_id: str,
        series_index: int | None,
        known_id: int | None = None,
        log_prefix: str = "抓取",
        log_label: str = "章节",
        log_target: str | None = None,
        emit_log: bool = True,
    ) -> None:
        if emit_log:
            logger.warning(f"{log_prefix} {source} {log_label} {log_target or source_key} 失败: {reason}")
        await record_chapter_failure(
            uow,
            source=source,
            source_key=source_key,
            title=title,
            reason=reason,
            book_id=book_id,
            chapter_id=chapter_id,
            series_index=series_index,
        )
        outcome.record_failure(source_key, reason, novel_id=known_id)

    async def _fetch_and_flush_chapters(
        self,
        *,
        uow: SqlUnitOfWork,
        plugin: BookChapterSource,
        runtime: SourceRuntimeConfig,
        creds: Sequence[SourceCredentialRecord],
        source: str,
        book_key: str,
        outline: ExternalBookOutline,
        targets: Sequence[_ChapterFetchTarget],
        outcome: BookOutcomeAccumulator,
        force: bool,
        batch_size: int,
        metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]] | None = None,
        log_prefix: str = "抓取",
        book_label: str | None = None,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
        progress: _FetchProgressState | None = None,
    ) -> None:
        pending_meta_all = list(metadata_updates) if metadata_updates else []
        metadata_applied = not pending_meta_all
        fetched_buffer: list[_FetchedChapterItem] = []
        sticky_book_author: tuple[str, str] | None = None
        aborted_challenge: SourceChallengeError | None = None

        async def _flush_batch(batch_items: list[_FetchedChapterItem]) -> None:
            nonlocal metadata_applied, sticky_book_author
            pending_meta = pending_meta_all if not metadata_applied else []
            if not batch_items and not pending_meta:
                return
            sticky_book_author = _merge_sticky_book_author(plugin, sticky_book_author, outline, batch_items)
            batch_res = await persist_and_process_chapters(
                uow,
                file_storage=self._file_storage,
                image_downloader=self._image_downloader,
                source=source,
                book_key=book_key,
                outline=outline,
                fetched_items=batch_items,
                metadata_updates=pending_meta,
                force=force,
                use_body_diff=False,
                book_author_override=sticky_book_author,
                plugin=plugin,
            )
            metadata_applied = True
            outcome.merge_batch(batch_res)
            if progress is not None:
                progress.persisted += len(batch_items)
            if batch_items and book_label is not None and progress is not None:
                logger.info(
                    f"抓取 {source} 书本《{book_label}》({book_key}) 分批落库: "
                    f"本批 {len(batch_items)} 章（累计 {progress.persisted}/{progress.total} 章，新增 {outcome.new_count} 本）"
                )

        for target in targets:
            try:
                chapter = await _invoke_fetch_chapter(
                    plugin,
                    target.book_key,
                    target.chapter_key,
                    runtime,
                    creds,
                )
            except asyncio.CancelledError:
                raise
            except SourceChallengeError as exc:
                if log_prefix == "抓取":
                    logger.warning(f"抓取 {source} 书本 {book_key} 时触发站点验证，中止剩余章节: {exc}")
                aborted_challenge = exc
                break
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                await self._record_failure(
                    uow,
                    outcome=outcome,
                    source=source,
                    source_key=target.source_key,
                    title=target.fallback_title or None,
                    reason=reason,
                    book_id=book_key,
                    chapter_id=target.chapter_key,
                    series_index=target.series_index,
                    known_id=target.known_novel_id,
                    log_prefix=log_prefix,
                )
            else:
                effective_index = (
                    chapter.series_index
                    if target.use_chapter_series_index and chapter.series_index is not None
                    else target.series_index
                )
                fetched_buffer.append(
                    _FetchedChapterItem(
                        source_key=target.source_key,
                        chapter_key=target.chapter_key,
                        series_index=effective_index,
                        chapter=chapter,
                        fallback_title=target.fallback_title,
                    )
                )

            if progress is not None:
                progress.processed += 1

            flushed = False
            if len(fetched_buffer) >= batch_size:
                batch = list(fetched_buffer)
                fetched_buffer.clear()
                await _flush_batch(batch)
                flushed = True

            if (
                on_progress is not None
                and progress is not None
                and (flushed or time.monotonic() - progress.last_progress_at >= 3.0)
            ):
                await on_progress(
                    progress.format_message(progress.processed, progress.total, progress.persisted)
                )
                progress.last_progress_at = time.monotonic()

        if fetched_buffer or not metadata_applied:
            remaining = list(fetched_buffer)
            fetched_buffer.clear()
            await _flush_batch(remaining)
            if (
                on_progress is not None
                and progress is not None
                and progress.total > 0
                and remaining
                and aborted_challenge is None
            ):
                await on_progress(
                    progress.format_message(progress.processed, progress.total, progress.persisted)
                )
                progress.last_progress_at = time.monotonic()

        if aborted_challenge is not None:
            raise aborted_challenge

    async def ingest_book(
        self,
        source: str,
        book_key: str,
        *,
        force: bool = False,
        batch_size: int = DEFAULT_BOOK_BATCH_SIZE,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> BookIngestOutcome:
        """Fetch an external book outline and all non-external chapters needing ingest."""
        plugin = self._require_plugin(source, capability=SourceCapability.FETCH_BY_REF)
        uow = SqlUnitOfWork(self._session_factory)
        runtime, creds = await load_source_runtime_and_creds(
            uow,
            source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )

        outline = await plugin.fetch_book_outline(book_key, runtime, creds)

        skipped_external = 0
        seen_keys: set[str] = set()
        non_external_entries: list[ExternalChapterEntry] = []
        for entry in outline.chapter_entries:
            if entry.is_external_link:
                skipped_external += 1
                continue
            if entry.source_key in seen_keys:
                continue
            seen_keys.add(entry.source_key)
            non_external_entries.append(entry)

        if not non_external_entries:
            return BookIngestOutcome(skipped_external=skipped_external)

        target_keys = {e.source_key for e in non_external_entries}

        def _plan_read(
            uw: SqlUnitOfWork,
        ) -> tuple[dict[str, _ExistingChapterRow], set[str]]:
            existing_map = load_existing_rows_by_key(uw, source, target_keys)
            skip_keys = (
                set()
                if force
                else FailedNovelRepository(
                    uw.session,
                    max_retries=resolve_failed_max_retries(uw.session),
                ).get_skip_keys(source, target_keys)
            )
            return existing_map, skip_keys

        existing_by_key, skip_keys = await read_transaction(uow, _plan_read)

        to_fetch: list[ExternalChapterEntry] = []
        metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]] = []
        for entry in non_external_entries:
            existing = existing_by_key.get(entry.source_key)
            if existing is not None and existing.body_locked:
                metadata_updates.append((entry, existing))
            elif force or (existing is None and entry.source_key not in skip_keys):
                to_fetch.append(entry)
            elif existing is not None:
                metadata_updates.append((entry, existing))

        effective_batch_size = max(1, int(batch_size))
        book_label = (outline.series.title or "").strip() or book_key
        total_to_fetch = len(to_fetch)
        logger.info(
            f"开始抓取 {source} 书本《{book_label}》({book_key}): "
            f"共 {len(non_external_entries)} 章，待抓取 {total_to_fetch} 章，"
            f"跳过已有 {len(metadata_updates)} 章，跳过外链 {skipped_external} 条"
        )

        targets = [
            _ChapterFetchTarget(
                source_key=entry.source_key,
                book_key=ch_book_key,
                chapter_key=ch_id,
                series_index=entry.series_index,
                fallback_title=entry.title,
                known_novel_id=(
                    existing_by_key[entry.source_key].id if entry.source_key in existing_by_key else None
                ),
            )
            for entry in to_fetch
            for ch_book_key, ch_id in (_split_chapter_key(entry.source_key, book_key),)
        ]
        progress = _FetchProgressState(
            total=total_to_fetch,
            format_message=lambda processed, total, persisted: (
                f"正在抓取《{book_label}》：{processed}/{total} 章（已入库 {persisted} 章）"
            ),
        )
        if on_progress is not None and total_to_fetch > 0:
            await on_progress(f"正在抓取《{book_label}》：0/{total_to_fetch} 章")
            progress.last_progress_at = time.monotonic()

        outcome = BookOutcomeAccumulator(
            skipped_external=skipped_external,
            skipped_existing=len(metadata_updates),
        )
        await self._fetch_and_flush_chapters(
            uow=uow,
            plugin=plugin,
            runtime=runtime,
            creds=creds,
            source=source,
            book_key=book_key,
            outline=outline,
            targets=targets,
            outcome=outcome,
            force=force,
            batch_size=effective_batch_size,
            metadata_updates=metadata_updates,
            log_prefix="抓取",
            book_label=book_label,
            on_progress=on_progress,
            progress=progress,
        )
        return outcome.to_outcome()

    async def ingest_chapter(
        self,
        source: str,
        book_key: str,
        chapter_key: str,
        *,
        force: bool = False,
        password: str | None = None,
    ) -> BookIngestOutcome:
        """Fetch a single chapter alongside its book outline, persist, and process assets."""
        plugin = self._require_plugin(source, capability=SourceCapability.FETCH_BY_REF)
        uow = SqlUnitOfWork(self._session_factory)
        runtime, creds = await load_source_runtime_and_creds(
            uow,
            source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )

        clean_book = book_key.strip()
        clean_chapter = chapter_key.split("/", 1)[1].strip() if "/" in chapter_key else chapter_key.strip()
        target_source_key = f"{clean_book}/{clean_chapter}"

        existing = await read_transaction(
            uow,
            lambda uw: read_existing_one(uw, source, target_source_key),
        )
        known_id = existing.id if existing is not None else None
        outcome = BookOutcomeAccumulator()

        try:
            outline = await plugin.fetch_book_outline(clean_book, runtime, creds)
        except asyncio.CancelledError:
            raise
        except SourceChallengeError:
            raise
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            await self._record_failure(
                uow,
                outcome=outcome,
                source=source,
                source_key=target_source_key,
                title=existing.title if existing else None,
                reason=reason,
                book_id=clean_book,
                chapter_id=clean_chapter,
                series_index=None,
                known_id=known_id,
                log_label="书本目录",
                log_target=clean_book,
            )
            return outcome.to_outcome()

        matched_entry = next(
            (
                e
                for e in outline.chapter_entries
                if not e.is_external_link and e.source_key == target_source_key
            ),
            None,
        )
        series_index = matched_entry.series_index if matched_entry is not None else None
        fallback_title = (
            matched_entry.title if matched_entry is not None else (existing.title if existing else "")
        )

        try:
            chapter = await _invoke_fetch_chapter(
                plugin,
                clean_book,
                clean_chapter,
                runtime,
                creds,
                password=password,
            )
        except asyncio.CancelledError:
            raise
        except SourceChallengeError:
            raise
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            await self._record_failure(
                uow,
                outcome=outcome,
                source=source,
                source_key=target_source_key,
                title=fallback_title or None,
                reason=reason,
                book_id=clean_book,
                chapter_id=clean_chapter,
                series_index=series_index,
                known_id=known_id,
            )
            return outcome.to_outcome()

        effective_index = chapter.series_index if chapter.series_index is not None else series_index
        batch_res = await persist_and_process_chapters(
            uow,
            file_storage=self._file_storage,
            image_downloader=self._image_downloader,
            source=source,
            book_key=clean_book,
            outline=outline,
            fetched_items=[
                _FetchedChapterItem(
                    source_key=target_source_key,
                    chapter_key=clean_chapter,
                    series_index=effective_index,
                    chapter=chapter,
                    fallback_title=fallback_title,
                )
            ],
            metadata_updates=[],
            force=force,
            use_body_diff=True,
            plugin=plugin,
        )
        outcome.merge_batch(batch_res)
        return outcome.to_outcome()

    async def sync_chapter(self, novel_id: int, *, uow: SqlUnitOfWork) -> StoredNovel:
        """Re-fetch authoritative chapter/book metadata and non-empty body for single-novel sync."""

        def _read_target(
            uw: SqlUnitOfWork,
        ) -> tuple[str, str | None, str | None, int | None, str | None, int | None, list[str], bool] | None:
            row = uw.session.get(models.Novel, novel_id)
            if row is None:
                return None
            series_name: str | None = None
            sibling_paths: list[str] = []
            if row.series_id is not None:
                series_name = uw.session.execute(
                    select(models.Series.series_name).where(models.Series.series_id == row.series_id)
                ).scalar_one_or_none()
                sibling_paths = load_series_sibling_paths(uw.session, row.series_id)
            return (
                str(row.source),
                row.source_key,
                row.path,
                row.series_id,
                series_name,
                row.series_index,
                sibling_paths,
                bool(row.body_locked),
            )

        target = await read_transaction(uow, _read_target)
        if target is None:
            raise NotFoundError(f"Novel {novel_id} not found")

        (
            novel_source,
            source_key,
            stored_path,
            existing_series_id,
            existing_series_name,
            existing_series_index,
            sibling_paths,
            body_locked,
        ) = target
        plugin = self._require_plugin(novel_source, capability=SourceCapability.SYNC_NOVEL)
        if not source_key:
            raise ValidationError(f"小说 #{novel_id} 缺少来源标识 source_key，无法同步")

        runtime, creds = await load_source_runtime_and_creds(
            uow,
            novel_source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )

        chapter = await plugin.fetch_novel_for_sync(source_key, stored_path, runtime, creds)
        if chapter is None:
            raise NotFoundError(f"小说 #{novel_id} 在书源 {novel_source} 上不存在或不可访问")

        anchor: str | None = None
        saved_path: Path | None = None
        if chapter.content and not body_locked:
            if self._file_storage is None:
                raise RuntimeError("FileStorage is required for sync_chapter")
            anchor = self._file_storage.adopt_anchor(stored_path)
            series_dir = (
                self._file_storage.find_existing_series_dir(sibling_paths, novel_source)
                if anchor is None and existing_series_id is not None
                else None
            )
            saved_path = await asyncio.to_thread(
                self._file_storage.save_novel_text,
                novel_id,
                chapter.title or source_key,
                chapter.content,
                anchor=anchor,
                source=novel_source,
                series_id=existing_series_id,
                series_name=existing_series_name,
                series_index=(
                    chapter.series_index if chapter.series_index is not None else existing_series_index
                ),
                series_dir=series_dir,
            )

        def _persist_sync(tx: SqlUnitOfWork) -> tuple[bool, dict[str, Any]]:
            session = tx.session
            novel_row = session.get(models.Novel, novel_id)
            if novel_row is None:
                raise NotFoundError(f"Novel {novel_id} not found")

            resolver = EntityResolver(session)
            original_author_id = novel_row.author_id
            author_id = original_author_id
            if chapter.author is not None:
                author_id = resolver.resolve_author(
                    novel_source,
                    chapter.author.source_key,
                    name=chapter.author.name,
                )
            author_changed = author_id is not None and author_id != original_author_id

            series_id = novel_row.series_id
            if novel_row.series_id is not None:
                if chapter.author is not None:
                    series_row = session.get(models.Series, novel_row.series_id)
                    if series_row is not None and (author_changed or series_row.author_id != author_id):
                        series_id = resolver.resolve_series(
                            novel_source,
                            series_row.source_key,
                            name=series_row.series_name,
                            author_id=author_id,
                        )
            elif "/" in source_key:
                book_key = source_key.split("/", 1)[0].strip()
                if book_key:
                    series_id = resolver.resolve_series(
                        novel_source,
                        book_key,
                        name=None,
                        author_id=author_id,
                    )

            locked_now = bool(novel_row.body_locked)
            if chapter.title:
                novel_row.title = chapter.title
            if author_id is not None:
                novel_row.author_id = author_id
            if series_id is not None:
                novel_row.series_id = series_id
            if chapter.series_index is not None:
                novel_row.series_index = chapter.series_index
            novel_row.likes = int(chapter.like)
            novel_row.views = int(chapter.view)
            if chapter.create_time is not None:
                normalized_ct = _normalize_utc_datetime(chapter.create_time)
                if normalized_ct is not None:
                    novel_row.create_time = normalized_ct
            if chapter.content and not locked_now:
                novel_row.char_count = len(chapter.content)
                if saved_path is not None and (not novel_row.path or anchor is None):
                    novel_row.path = str(saved_path)

            if chapter.tags:
                tag_resolver = TagAliasResolver(session)
                resolved_tags = tag_resolver.resolve_set(parse_tags(chapter.tags))
                merged_tags = merge_upstream_tags(
                    novel_row.tags,
                    resolved_tags,
                    novel_row.removed_tags,
                    tag_resolver=tag_resolver,
                )
                if merged_tags is not None:
                    novel_row.tags = merged_tags

            session.flush()
            engine_delta.record_novel_upserts(session, [novel_id])

            author_row = session.get(models.Author, novel_row.author_id) if novel_row.author_id else None
            series_obj = session.get(models.Series, novel_row.series_id) if novel_row.series_id else None
            return locked_now, {
                "title": novel_row.title,
                "author_id": novel_row.author_id,
                "author_name": author_row.author_name if author_row is not None else None,
                "author_source_key": author_row.source_key if author_row is not None else None,
                "series_id": novel_row.series_id,
                "series_name": series_obj.series_name if series_obj is not None else None,
                "series_source_key": series_obj.source_key if series_obj is not None else None,
                "series_index": novel_row.series_index,
                "create_time": novel_row.create_time,
                "has_epub": novel_row.has_epub,
                "tags": list(novel_row.tags or ()),
                "path": novel_row.path or (str(saved_path) if saved_path is not None else ""),
            }

        persisted_locked, persisted_meta = await run_write_transaction(uow, _persist_sync)

        if (
            chapter.content
            and not body_locked
            and not persisted_locked
            and saved_path is not None
            and self._image_downloader is not None
            and (chapter.images or chapter.cover_url or has_image_placeholders(chapter.content))
        ):
            book_key = source_key.split("/", 1)[0].strip() if "/" in source_key else ""
            draft = replace(
                build_novel(
                    id=novel_id,
                    title=persisted_meta["title"],
                    author_id=persisted_meta["author_id"],
                    author_name=persisted_meta["author_name"],
                    author_source_key=persisted_meta["author_source_key"],
                    path=persisted_meta["path"],
                    likes=int(chapter.like),
                    views=int(chapter.view),
                    char_count=len(chapter.content),
                    series_id=persisted_meta["series_id"],
                    series_name=persisted_meta["series_name"],
                    series_source_key=persisted_meta["series_source_key"],
                    series_index=persisted_meta["series_index"],
                    create_time=_format_create_time(persisted_meta["create_time"]),
                    has_epub=persisted_meta["has_epub"],
                    file_missing=False,
                    tags=persisted_meta["tags"],
                    content=chapter.content,
                    images=dict(chapter.images) if chapter.images else None,
                    cover_url=chapter.cover_url,
                    source=novel_source,
                    source_key=source_key,
                    download_dir=self._file_storage.download_dir,
                ),
                rewrote_body=True,
            )
            await _settle_chapter_assets(
                uow,
                image_downloader=self._image_downloader,
                source=novel_source,
                book_key=book_key,
                drafts=[draft],
                asset_drafts=[draft],
                force=False,
                result=_PersistBatchResult(),
            )

        updated = await read_transaction(
            uow,
            lambda uw: SQLAlchemyNovelRepository(uw.session).get_by_id(novel_id),
        )
        if updated is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        return updated

    async def retry_failures(
        self,
        source: str,
        items: Sequence[Any],
        *,
        batch_size: int = DEFAULT_BOOK_BATCH_SIZE,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
    ) -> BookIngestOutcome:
        """Retry failed chapters/books grouped by ``book_id`` to share outline requests."""
        if not items:
            return BookIngestOutcome()

        plugin = self._require_plugin(source, capability=SourceCapability.RETRY_FAILURE)
        uow = SqlUnitOfWork(self._session_factory)
        runtime, creds = await load_source_runtime_and_creds(
            uow,
            source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )
        effective_batch_size = max(1, int(batch_size))

        targets = [_extract_retry_target(item) for item in items]
        book_level_targets: list[_RetryTarget] = []
        grouped_chapters: dict[str, list[_RetryTarget]] = {}
        invalid_targets: list[_RetryTarget] = []

        for target in targets:
            if target.book_id and target.chapter_id:
                grouped_chapters.setdefault(target.book_id, []).append(target)
            elif target.book_id:
                book_level_targets.append(target)
            else:
                invalid_targets.append(target)

        outcome = BookOutcomeAccumulator()

        for target in invalid_targets:
            outcome.record_failure(target.source_key, f"无法解析重试目标 source_key={target.source_key!r}")

        for target in book_level_targets:
            assert target.book_id is not None
            try:
                out = await self.ingest_book(
                    source,
                    target.book_id,
                    force=True,
                    batch_size=effective_batch_size,
                    on_progress=on_progress,
                )
            except SourceChallengeError:
                raise
            except Exception as exc:
                outcome.record_failure(target.source_key, str(exc) or type(exc).__name__)
                continue
            outcome.merge_outcome(out)

        total_retry_chapters = sum(len(g) for g in grouped_chapters.values())
        progress = _FetchProgressState(
            total=total_retry_chapters,
            format_message=lambda processed, total, persisted: (
                f"正在重试 {source} 失败章节：{processed}/{total}（已恢复 {persisted} 章）"
            ),
        )

        if on_progress is not None and total_retry_chapters > 0:
            await on_progress(f"正在重试 {source} 失败章节：0/{total_retry_chapters}")
            progress.last_progress_at = time.monotonic()

        for book_id, group in grouped_chapters.items():
            try:
                outline = await plugin.fetch_book_outline(book_id, runtime, creds)
            except asyncio.CancelledError:
                raise
            except SourceChallengeError:
                raise
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                logger.warning(f"重试 {source} 书本目录 {book_id} 失败: {reason}")
                for target in group:
                    assert target.chapter_id is not None
                    s_key = target.source_key or f"{book_id}/{target.chapter_id}"
                    raw_idx = target.extra.get("series_index") if target.extra else None
                    series_index = int(raw_idx) if isinstance(raw_idx, int) else None
                    await self._record_failure(
                        uow,
                        outcome=outcome,
                        source=source,
                        source_key=s_key,
                        title=target.title,
                        reason=reason,
                        book_id=book_id,
                        chapter_id=target.chapter_id,
                        series_index=series_index,
                        emit_log=False,
                    )
                progress.processed += len(group)
                if (
                    on_progress is not None
                    and total_retry_chapters > 0
                    and time.monotonic() - progress.last_progress_at >= 3.0
                ):
                    await on_progress(
                        progress.format_message(progress.processed, progress.total, progress.persisted)
                    )
                    progress.last_progress_at = time.monotonic()
                continue

            entry_by_key = {e.source_key: e for e in outline.chapter_entries if not e.is_external_link}
            fetch_targets: list[_ChapterFetchTarget] = []
            for target in group:
                assert target.chapter_id is not None
                s_key = target.source_key or f"{book_id}/{target.chapter_id}"
                entry = entry_by_key.get(s_key)
                raw_idx = target.extra.get("series_index") if target.extra else None
                fallback_index = int(raw_idx) if isinstance(raw_idx, int) else None
                fetch_targets.append(
                    _ChapterFetchTarget(
                        source_key=s_key,
                        book_key=book_id,
                        chapter_key=target.chapter_id,
                        series_index=entry.series_index if entry is not None else fallback_index,
                        fallback_title=entry.title if entry is not None else (target.title or ""),
                        use_chapter_series_index=True,
                    )
                )

            await self._fetch_and_flush_chapters(
                uow=uow,
                plugin=plugin,
                runtime=runtime,
                creds=creds,
                source=source,
                book_key=book_id,
                outline=outline,
                targets=fetch_targets,
                outcome=outcome,
                force=True,
                batch_size=effective_batch_size,
                log_prefix="重试",
                on_progress=on_progress,
                progress=progress,
            )

        return outcome.to_outcome()


__all__ = ["BookChapterIngestor", "BookIngestOutcome"]
