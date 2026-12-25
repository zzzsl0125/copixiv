"""Unified upper-layer ingest/sync dispatch adapters across registered sources.

Keeps Pixiv's single-work pipeline (``pipeline.py``) and multi-chapter sources
(``BookChapterIngestor``) separate underneath while exposing one uniform action
surface to ``sync_novel``, ``series_actions``, ``tasks/sources``, and
``discovery``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any, Protocol, cast

from copixiv.core.draft import NovelDraft, NovelInfoLike, build_from_webview, safe_get
from copixiv.core.exceptions import (
    NotFoundError,
    NovelNotFoundError,
    SourceChallengeError,
    ValidationError,
)
from copixiv.core.models import SOURCE_PIXIV
from copixiv.core.sources import AuthorFeedSource, BookChapterSource, ParsedSourceRef, SourceCapability
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.authors.service import (
    collect_pixiv_author_names,
    writeback_pixiv_author_names,
)
from copixiv.features.novels.ingest.book_chapter import BookChapterIngestor
from copixiv.features.novels.ingest.book_types import (
    BookIngestOutcome,
    BookOutcomeAccumulator,
    load_source_runtime_and_creds,
)
from copixiv.features.novels.ingest.pipeline import IngestOutcome, ingest
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.series.service import resolve_series_indices
from copixiv.log import logger
from copixiv.pixiv.client import PixivClient
from copixiv.sources.pixiv import PixivSourcePlugin
from copixiv.sources.registry import SourceRegistry
from copixiv.storage.file_storage import FileStorage

_RETRY_BATCH_SIZE = 50
ProgressCallback = Callable[[str], Awaitable[None]] | None


class SourceIngestAdapter(Protocol):
    """Unified high-level ingest/sync actions exposed per source."""

    async def sync_novel(
        self,
        novel: StoredNovel,
        old_series_source_key: str | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> StoredNovel: ...

    async def sync_series(
        self,
        series_id: int,
        series_meta: dict[str, Any] | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> None: ...

    async def fetch_refs(
        self,
        refs: Sequence[ParsedSourceRef],
        *,
        book_force: bool,
        single_force: bool,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome: ...

    async def retry_failures(
        self,
        rows: Sequence[tuple[int, str, dict[str, Any] | None]],
        *,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome: ...

    async def fetch_special_follow(
        self,
        keys: Sequence[str],
        *,
        uow: SqlUnitOfWork,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome: ...


def _resolve_active_registry(
    source_registry: SourceRegistry | None,
    source_service: Any | None,
) -> SourceRegistry | None:
    if source_service is not None and getattr(source_service, "registry", None) is not None:
        return source_service.registry
    return source_registry


async def ingest_pixiv_series(
    series_source_key: str,
    *,
    force: bool = False,
    session_factory: Any,
    client: PixivClient | None,
    file_storage: Any,
    image_downloader: Any,
) -> tuple[IngestOutcome, int] | None:
    """Fetch a Pixiv series roster by external ``source_key``, ingest chapters, and update series title."""
    if client is None:
        raise ValidationError("Pixiv 客户端未配置，无法同步")
    cleaned_key = str(series_source_key or "").strip()
    if not cleaned_key or not cleaned_key.isdigit() or int(cleaned_key) <= 0:
        raise ValidationError(f"无效的 Pixiv 系列来源标识: {series_source_key!r}")
    remote_sid = int(cleaned_key)

    resp = await client.novel_series(remote_sid, fetch_all=True)
    raw_novels = safe_get(resp, "novels", []) or []
    if not raw_novels:
        return None

    out = await ingest(
        cast(list[NovelInfoLike], raw_novels),
        force=force,
        session_factory=session_factory,
        client=client,
        file_storage=file_storage,
        image_downloader=image_downloader,
    )
    series_title = safe_get(resp, "series.title", None) or safe_get(raw_novels[0], "series.title", None)
    if isinstance(series_title, str) and series_title.strip() and session_factory is not None:
        cleaned_title = series_title.strip()

        def _update_series_title(tx: SqlUnitOfWork) -> None:
            srepo = SQLAlchemySeriesRepository(tx.session)
            srow = srepo.get_by_source_key(SOURCE_PIXIV, cleaned_key)
            if srow is not None:
                srepo.update_series_name(int(srow["series_id"]), cleaned_title)

        await run_write_transaction(SqlUnitOfWork(session_factory), _update_series_title)
    return out, len(raw_novels)


async def _fetch_pixiv_draft(
    client: PixivClient,
    remote_id: int,
    download_dir: str,
    *,
    db_novel_id: int,
) -> NovelDraft | None:
    try:
        response = await client.webview_novel(remote_id)
    except NovelNotFoundError:
        logger.warning(f"同步: #{remote_id} 在 pixiv 上不存在或不可访问")
        return None
    if not response:
        return None
    draft = build_from_webview(response, download_dir)
    return replace(draft, id=db_novel_id, has_epub=None, file_missing=None)


class PixivIngestAdapter:
    """Adapter routing unified ingest/sync actions to Pixiv's pipeline."""

    def __init__(
        self,
        plugin: PixivSourcePlugin,
        *,
        source_registry: SourceRegistry | None = None,
        source_service: Any | None = None,
    ) -> None:
        self._plugin = plugin
        self._source_registry = source_registry
        self._source_service = source_service

    def _require_client(self) -> PixivClient:
        if self._plugin.client is None:
            raise ValidationError("Pixiv 客户端未配置，无法同步")
        return self._plugin.client

    async def sync_novel(
        self,
        novel: StoredNovel,
        old_series_source_key: str | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> StoredNovel:
        del file_storage, image_downloader
        client = self._require_client()
        raw_key = str(novel.source_key or "").strip()
        if not raw_key or not raw_key.isdigit() or int(raw_key) <= 0:
            raise ValidationError(f"小说 #{novel.id} 缺少有效的 Pixiv 来源标识，无法同步")

        draft = await _fetch_pixiv_draft(client, int(raw_key), download_dir, db_novel_id=novel.id)
        if draft is None:
            raise NotFoundError(f"小说 #{novel.id} 在 pixiv 上不存在或不可访问")

        series_changed = old_series_source_key != draft.series_source_key
        if (
            draft.series_source_key is not None
            and draft.series_index is None
            and (novel.series_index is None or series_changed)
        ):
            draft = (await resolve_series_indices([draft], client))[0]

        if draft.author_source_key:
            names = await collect_pixiv_author_names(
                {draft.author_source_key},
                uow=uow,
                client=client,
            )
            draft = replace(draft, author_name=names.get(draft.author_source_key))

        def _persist(tx: SqlUnitOfWork) -> None:
            update_series_index = draft.series_source_key is None or series_changed
            effective_draft = replace(draft, series_index=None) if draft.series_source_key is None else draft
            SQLAlchemyNovelRepository(tx.session).apply_source_sync(
                effective_draft,
                update_series_index=update_series_index,
            )
            if effective_draft.author_source_key and effective_draft.author_name:
                writeback_pixiv_author_names(
                    {effective_draft.author_source_key: effective_draft.author_name},
                    tx,
                )

        await run_write_transaction(uow, _persist)
        updated = await read_transaction(
            uow,
            lambda tx: SQLAlchemyNovelRepository(tx.session).get_by_id(novel.id),
        )
        if updated is None:
            raise NotFoundError(f"Novel {novel.id} not found")
        return updated

    async def sync_series(
        self,
        series_id: int,
        series_meta: dict[str, Any] | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> None:
        client = self._require_client()
        raw_key = str((series_meta or {}).get("source_key") or "").strip()
        if not raw_key or not raw_key.isdigit() or int(raw_key) <= 0:
            raise ValidationError(f"系列 #{series_id} 缺少有效的 Pixiv 来源标识，无法同步")

        storage = file_storage or FileStorage(download_dir)
        result = await ingest_pixiv_series(
            raw_key,
            session_factory=uow.session_factory,
            client=client,
            file_storage=storage,
            image_downloader=image_downloader,
        )
        if result is None:
            raise NotFoundError(f"系列 #{series_id} 在 pixiv 上不存在或没有章节")

    async def fetch_refs(
        self,
        refs: Sequence[ParsedSourceRef],
        *,
        book_force: bool,
        single_force: bool,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        client = self._plugin.client
        acc = BookOutcomeAccumulator()
        novel_keys: list[str] = []
        series_keys: list[str] = []

        for parsed in refs:
            is_series = parsed.kind == "book"
            raw_id = str(
                parsed.series_key if is_series else (parsed.chapter_key or parsed.series_key)
            ).strip()
            if not raw_id.isdigit() or int(raw_id) <= 0:
                acc.record_failure(parsed.normalized_ref or raw_id, "invalid_ref")
                continue
            if is_series:
                series_keys.append(raw_id)
            else:
                novel_keys.append(raw_id)

        if novel_keys:
            out = await ingest(
                source_keys=list(dict.fromkeys(novel_keys)),
                force=single_force,
                session_factory=session_factory,
                client=client,
                file_storage=file_storage,
                image_downloader=image_downloader,
            )
            acc.titles.extend(out.titles)
            acc.new_titles.extend(out.new_titles)
            acc.new_count += out.new_count
            acc.refreshed_count += max(len(out.titles) - out.new_count, 0)
            for fid in out.failed_ids:
                acc.record_failure(str(fid), "", novel_id=fid)

        for skey in list(dict.fromkeys(series_keys)):
            if on_progress is not None:
                await on_progress(f"抓取 Pixiv 系列 #{skey}…")
            try:
                series_res = await ingest_pixiv_series(
                    skey,
                    force=book_force,
                    session_factory=session_factory,
                    client=client,
                    file_storage=file_storage,
                    image_downloader=image_downloader,
                )
            except (asyncio.CancelledError, ValidationError):
                raise
            except Exception as exc:
                logger.warning(f"source_fetch: 抓取 Pixiv 系列 #{skey} 失败: {exc}")
                acc.record_failure(skey, str(exc))
                continue

            if series_res is None:
                logger.warning(f"source_fetch: Pixiv 系列 #{skey} 不存在或没有章节")
                acc.record_failure(skey, "empty_series")
                continue

            series_out, total_in_series = series_res
            acc.titles.extend(series_out.titles)
            acc.new_titles.extend(series_out.new_titles)
            acc.new_count += series_out.new_count
            acc.refreshed_count += max(len(series_out.titles) - series_out.new_count, 0)
            for fid in series_out.failed_ids:
                acc.record_failure(str(fid), "", novel_id=fid)
            if not book_force:
                acc.skipped_existing += max(
                    total_in_series - len(series_out.titles) - len(series_out.failed_ids),
                    0,
                )

        return acc.to_outcome()

    async def retry_failures(
        self,
        rows: Sequence[tuple[int, str, dict[str, Any] | None]],
        *,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        client = self._plugin.client
        keys = list(
            dict.fromkeys(str(sk or "").strip() for _rid, sk, _extra in rows if str(sk or "").strip())
        )
        acc = BookOutcomeAccumulator()
        for i in range(0, len(keys), _RETRY_BATCH_SIZE):
            chunk = keys[i : i + _RETRY_BATCH_SIZE]
            if on_progress is not None:
                done = min(i + _RETRY_BATCH_SIZE, len(keys))
                await on_progress(f"重试 Pixiv 失败记录 {done}/{len(keys)}…")
            out = await ingest(
                source_keys=chunk,
                force=True,
                session_factory=session_factory,
                client=client,
                file_storage=file_storage,
                image_downloader=image_downloader,
            )
            acc.titles.extend(out.titles)
            acc.new_titles.extend(out.new_titles)
            acc.new_count += out.new_count
            acc.refreshed_count += max(len(out.titles) - out.new_count, 0)
            for fid in out.failed_ids:
                acc.record_failure(str(fid), "", novel_id=fid)
        return acc.to_outcome()

    async def fetch_special_follow(
        self,
        keys: Sequence[str],
        *,
        uow: SqlUnitOfWork,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        if on_progress is not None:
            await on_progress(f"特别关注 (Pixiv)：正在检查 {len(keys)} 位作者…")
        runtime, creds = await load_source_runtime_and_creds(
            uow,
            self._plugin.manifest.source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )
        feed_items = await self._plugin.fetch_author_feed(keys, runtime, creds)
        if not feed_items:
            return BookIngestOutcome()
        if on_progress is not None:
            await on_progress(f"特别关注 (Pixiv)：正在入库 {len(feed_items)} 篇作品…")
        out = await ingest(
            feed_items,
            session_factory=uow.session_factory,
            client=self._plugin.client,
            file_storage=file_storage,
            image_downloader=image_downloader,
        )
        return BookIngestOutcome(
            titles=out.titles,
            new_titles=out.new_titles,
            new_count=out.new_count,
            failed=out.failed,
        )


class BookChapterIngestAdapter:
    """Adapter routing unified ingest/sync actions to ``BookChapterIngestor``."""

    def __init__(
        self,
        source: str,
        *,
        source_registry: SourceRegistry | None = None,
        source_service: Any | None = None,
    ) -> None:
        self._source = source
        self._source_registry = _resolve_active_registry(source_registry, source_service)
        self._source_service = source_service

    def _make_ingestor(
        self,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
    ) -> BookChapterIngestor:
        return BookChapterIngestor(
            session_factory=session_factory,
            file_storage=file_storage,
            image_downloader=image_downloader,
            source_registry=self._source_registry,
            source_service=self._source_service,
        )

    async def sync_novel(
        self,
        novel: StoredNovel,
        old_series_source_key: str | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> StoredNovel:
        del old_series_source_key
        ingestor = self._make_ingestor(
            uow.session_factory,
            file_storage or FileStorage(download_dir),
            image_downloader,
        )
        return await ingestor.sync_chapter(novel.id, uow=uow)

    async def sync_series(
        self,
        series_id: int,
        series_meta: dict[str, Any] | None,
        *,
        uow: SqlUnitOfWork,
        download_dir: str,
        file_storage: Any | None = None,
        image_downloader: Any | None = None,
    ) -> None:
        source_key = (series_meta or {}).get("source_key")
        if not source_key:
            raise ValidationError(f"系列 #{series_id} 缺少来源标识，无法同步")
        ingestor = self._make_ingestor(
            uow.session_factory,
            file_storage or FileStorage(download_dir),
            image_downloader,
        )
        await ingestor.ingest_book(self._source, str(source_key))

    async def fetch_refs(
        self,
        refs: Sequence[ParsedSourceRef],
        *,
        book_force: bool,
        single_force: bool,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        ingestor = self._make_ingestor(session_factory, file_storage, image_downloader)
        acc = BookOutcomeAccumulator()
        for parsed in refs:
            try:
                if parsed.kind == "book":
                    ext_out = await ingestor.ingest_book(
                        parsed.source,
                        parsed.series_key,
                        force=book_force,
                        on_progress=on_progress,
                    )
                else:
                    ext_out = await ingestor.ingest_chapter(
                        parsed.source,
                        parsed.series_key,
                        parsed.chapter_key or "",
                        force=single_force,
                    )
            except asyncio.CancelledError:
                raise
            except (SourceChallengeError, ValidationError):
                raise
            except Exception as exc:
                logger.warning(f"source_fetch: 抓取 {parsed.normalized_ref or parsed.series_key} 失败: {exc}")
                acc.record_failure(parsed.normalized_ref or parsed.series_key, str(exc))
                continue
            acc.merge_outcome(ext_out)
        return acc.to_outcome()

    async def retry_failures(
        self,
        rows: Sequence[tuple[int, str, dict[str, Any] | None]],
        *,
        session_factory: Any,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        ingestor = self._make_ingestor(session_factory, file_storage, image_downloader)
        return await ingestor.retry_failures(self._source, list(rows), on_progress=on_progress)

    async def fetch_special_follow(
        self,
        keys: Sequence[str],
        *,
        uow: SqlUnitOfWork,
        file_storage: Any,
        image_downloader: Any,
        on_progress: ProgressCallback = None,
    ) -> BookIngestOutcome:
        del keys
        plugin = self._source_registry.get(self._source) if self._source_registry is not None else None
        if (
            plugin is None
            or not plugin.manifest.has_capability(SourceCapability.AUTHOR_FEED)
            or not isinstance(plugin, AuthorFeedSource)
        ):
            return BookIngestOutcome()

        runtime, creds = await load_source_runtime_and_creds(
            uow,
            self._source,
            source_service=self._source_service,
            source_registry=self._source_registry,
        )
        author_names, existing_book_keys = await read_transaction(
            uow,
            lambda uw: SQLAlchemyAuthorRepository(uw.session).get_special_follow_targets(self._source),
        )
        discovered_book_ids: list[str] = []
        if author_names:
            feed_keys = [f"name:{name}" for name in author_names]
            raw_feed = await plugin.fetch_author_feed(feed_keys, runtime, creds)
            discovered_book_ids = [str(bid).strip() for bid in raw_feed if str(bid).strip()]
        target_books = list(dict.fromkeys([*discovered_book_ids, *existing_book_keys]))
        if not target_books:
            return BookIngestOutcome()

        ingestor = self._make_ingestor(uow.session_factory, file_storage, image_downloader)
        acc = BookOutcomeAccumulator()
        display = plugin.manifest.display_name
        for idx, book_id in enumerate(target_books, start=1):
            if on_progress is not None:
                await on_progress(
                    f"特别关注 ({display})：正在检查第 {idx}/{len(target_books)} 本（{book_id}）…"
                )
            try:
                book_out = await ingestor.ingest_book(
                    self._source,
                    book_id,
                    force=False,
                    on_progress=on_progress,
                )
            except asyncio.CancelledError:
                raise
            except SourceChallengeError:
                raise
            except Exception as exc:
                logger.warning(f"特别关注 {display} 书本 {book_id} 抓取失败: {exc}")
                acc.record_failure(book_id, str(exc))
                continue
            acc.merge_outcome(book_out)
        return acc.to_outcome()


def get_source_ingest_adapter(
    source: str,
    *,
    source_registry: SourceRegistry | None = None,
    source_service: Any | None = None,
) -> SourceIngestAdapter:
    """Return the uniform :class:`SourceIngestAdapter` for *source*."""
    registry = _resolve_active_registry(source_registry, source_service)
    plugin = registry.get(source) if registry is not None else None
    if isinstance(plugin, PixivSourcePlugin):
        return PixivIngestAdapter(
            plugin,
            source_registry=registry,
            source_service=source_service,
        )
    if isinstance(plugin, BookChapterSource):
        return BookChapterIngestAdapter(
            source,
            source_registry=registry,
            source_service=source_service,
        )
    raise ValidationError(f"书源 {source} 不支持抓取或同步操作")


__all__ = [
    "BookChapterIngestAdapter",
    "PixivIngestAdapter",
    "SourceIngestAdapter",
    "get_source_ingest_adapter",
    "ingest_pixiv_series",
]
