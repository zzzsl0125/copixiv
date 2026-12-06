"""ESJZone discovery, author-catalogue expansion, and book-update orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy import select

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, TaskResult
from copixiv.core.sources import SourceCredentialRecord, SourceRuntimeConfig
from copixiv.db.models import Novel, Series
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.novels.ingest import BookChapterIngestor, BookIngestOutcome
from copixiv.features.system.service import resolve_author_cooldown_hours
from copixiv.log import logger
from copixiv.sources.esj.client import ESJ_CATEGORIES, ESJ_SORTS, EsjChallengeError, EsjError
from copixiv.sources.esj.parser import ESJ_PLACEHOLDER_AUTHORS, EsjBookCard, EsjBookListPage
from copixiv.sources.esj.plugin import EsjSourcePlugin
from copixiv.sources.registry import SourceRegistry

_CATEGORY_LABELS = {0: "全部", 1: "日轻", 2: "原创", 3: "韩轻"}
_SORT_LABELS = {
    1: "最新更新",
    2: "最新上架",
    3: "最高评分",
    4: "最多观看",
    5: "最多文章",
    6: "最多讨论",
    7: "最多收藏",
    8: "最多字数",
}


def _resolve_esj_plugin(
    source_registry: Any | None,
    source_service: Any | None,
) -> tuple[SourceRegistry | None, EsjSourcePlugin]:
    registry: SourceRegistry | None = (
        getattr(source_service, "registry", None) if source_service is not None else None
    ) or source_registry

    plugin: Any | None = None
    if source_service is not None:
        plugin = source_service.require_enabled(SOURCE_ESJ)
    elif registry is not None:
        plugin = registry.get(SOURCE_ESJ)

    if isinstance(plugin, EsjSourcePlugin):
        return registry, plugin
    if registry is not None:
        fallback = registry.get(SOURCE_ESJ)
        if isinstance(fallback, EsjSourcePlugin):
            return registry, fallback
    raise ValidationError("ESJ 书源未注册或类型不匹配")


async def _load_esj_runtime_and_creds(
    session_factory: Any,
    source_service: Any | None,
) -> tuple[SourceRuntimeConfig, Sequence[SourceCredentialRecord]]:
    if source_service is None:
        return SourceRuntimeConfig(source=SOURCE_ESJ, enabled=True), ()

    uow = SqlUnitOfWork(session_factory)

    def _load(uw: SqlUnitOfWork) -> tuple[SourceRuntimeConfig, Sequence[SourceCredentialRecord]]:
        return (
            source_service.get_runtime_config(SOURCE_ESJ, session=uw.session),
            source_service.get_credentials(SOURCE_ESJ, session=uw.session),
        )

    return await read_transaction(uow, _load)


def _format_discovery_summary(
    prefix: str,
    *,
    new_count: int,
    refreshed_count: int,
    skipped_existing: int,
    skipped_external: int,
    failed_count: int,
) -> str:
    parts = [f"新增 {new_count} 本小说"]
    if refreshed_count:
        parts.append(f"更新 {refreshed_count} 本")
    if skipped_existing:
        parts.append(f"跳过已有 {skipped_existing} 章")
    if skipped_external:
        parts.append(f"跳过外链 {skipped_external} 条")
    if failed_count:
        parts.append(f"失败 {failed_count} 本")
    return f"{prefix}: " + "，".join(parts)


async def _ingest_esj_book_ids(
    book_ids: Sequence[str],
    *,
    prefix: str,
    force: bool,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: SourceRegistry | None,
    source_service: Any | None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[list[str], int, int, int, int, list[int], int]:
    """Ingest a sequence of ESJ ``book_id`` values sequentially with progress reporting."""
    unique_ids = list(dict.fromkeys(str(bid).strip() for bid in book_ids if str(bid).strip()))
    if not unique_ids:
        return [], 0, 0, 0, 0, [], 0

    ingestor = BookChapterIngestor(
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=source_registry,
        source_service=source_service,
    )
    new_titles: list[str] = []
    failed_ids: list[int] = []
    new_count = 0
    refreshed_count = 0
    skipped_existing = 0
    skipped_external = 0
    failed_count = 0

    for idx, book_id in enumerate(unique_ids, start=1):
        if on_progress is not None:
            await on_progress(f"{prefix}：正在抓取第 {idx}/{len(unique_ids)} 本（esj:{book_id}）…")
        try:
            out = await ingestor.ingest_book(
                SOURCE_ESJ,
                book_id,
                force=force,
                on_progress=on_progress,
            )
        except (asyncio.CancelledError, EsjChallengeError):
            raise
        except Exception as exc:
            logger.warning(f"{prefix} 抓取 esj:{book_id} 失败: {exc}")
            failed_count += 1
            continue

        new_titles.extend(out.new_titles)
        failed_ids.extend(out.failed_ids)
        new_count += out.new_count
        refreshed_count += max(len(out.titles) - out.new_count, 0)
        if isinstance(out, BookIngestOutcome):
            skipped_existing += out.skipped_existing
            skipped_external += out.skipped_external
            failed_count += out.failure_count
        else:
            failed_count += len(out.failed_ids)

    return (
        new_titles,
        new_count,
        refreshed_count,
        skipped_existing,
        skipped_external,
        list(dict.fromkeys(failed_ids)),
        failed_count,
    )


def _should_early_stop(
    page_items: Sequence[EsjBookCard], *, sort: int, min_like: int, min_words: int
) -> bool:
    if not page_items:
        return True
    if sort == 7 and min_like > 0 and all(card.likes < min_like for card in page_items):
        return True
    return bool(sort == 8 and min_words > 0 and all(card.word_count < min_words for card in page_items))


async def _discover_esj_books(
    *,
    prefix: str,
    fetch_page_fn: Callable[[int], Awaitable[EsjBookListPage]],
    sort: int,
    pages: int,
    min_like: int,
    min_words: int,
    r18_only: bool,
    expand_authors: bool,
    max_books: int,
    force: bool,
    plugin: EsjSourcePlugin,
    runtime: SourceRuntimeConfig,
    creds: Sequence[SourceCredentialRecord],
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: SourceRegistry | None,
    source_service: Any | None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Shared pipeline: list/tag pages → quality filter → optional author expansion → book ingest."""
    matched_cards: list[EsjBookCard] = []
    seen_card_ids: set[str] = set()
    page_limit = max(1, int(pages))

    for page in range(1, page_limit + 1):
        if on_progress is not None:
            await on_progress(f"{prefix}：正在读取第 {page}/{page_limit} 页…")
        page_res = await fetch_page_fn(page)
        for card in page_res.items:
            if card.book_id in seen_card_ids:
                continue
            if card.likes < min_like or card.word_count < min_words:
                continue
            if r18_only and not card.is_r18:
                continue
            seen_card_ids.add(card.book_id)
            matched_cards.append(card)

        if page >= page_res.total_pages or _should_early_stop(
            page_res.items, sort=sort, min_like=min_like, min_words=min_words
        ):
            break

    if not matched_cards:
        return TaskResult(summary=f"{prefix}: 未发现符合条件的书籍")

    target_book_ids: list[str] = []
    seen_book_ids: set[str] = set()
    author_book_groups: list[tuple[str, list[str]]] = []

    if not expand_authors:
        for card in matched_cards:
            if card.book_id not in seen_book_ids:
                seen_book_ids.add(card.book_id)
                target_book_ids.append(card.book_id)
    else:
        ordered_authors: list[str] = []
        seen_authors_cf: set[str] = set()
        anon_book_ids: list[str] = []
        for card in matched_cards:
            cleaned_author = card.author_name.strip()
            if cleaned_author in ESJ_PLACEHOLDER_AUTHORS:
                anon_book_ids.append(card.book_id)
                continue
            cf = cleaned_author.casefold()
            if cf not in seen_authors_cf:
                seen_authors_cf.add(cf)
                ordered_authors.append(cleaned_author)

        uow = SqlUnitOfWork(session_factory)
        if not force and ordered_authors:

            def _filter_cooldown(uw: SqlUnitOfWork) -> set[str]:
                cooldown = resolve_author_cooldown_hours(uw.session)
                repo = SQLAlchemyAuthorRepository(uw.session)
                return repo.find_updated_names_within(SOURCE_ESJ, ordered_authors, cooldown)

            cooled_lower = await read_transaction(uow, _filter_cooldown)
        else:
            cooled_lower = set()

        active_authors = [name for name in ordered_authors if name.strip().lower() not in cooled_lower]
        for idx, author_name in enumerate(active_authors, start=1):
            if max_books > 0 and len(target_book_ids) >= max_books:
                break
            if on_progress is not None:
                await on_progress(
                    f"{prefix}：正在展开作者 {author_name} 的全部作品（{idx}/{len(active_authors)}）…"
                )
            try:
                author_cards = await plugin.fetch_author_books(
                    author_name,
                    category=0,
                    sort=1,
                    max_pages=5,
                    runtime=runtime,
                    credentials=creds,
                )
            except (asyncio.CancelledError, EsjChallengeError):
                raise
            except EsjError as exc:
                logger.warning(f"{prefix} 展开作者 {author_name!r} 失败: {exc}")
                continue

            author_ids = [c.book_id for c in author_cards]
            # Preserve the seed book from the discovery page even if tag search omitted it.
            for card in matched_cards:
                if (
                    card.author_name.strip().casefold() == author_name.casefold()
                    and card.book_id not in author_ids
                ):
                    author_ids.append(card.book_id)
            author_book_groups.append((author_name, author_ids))
            for bid in author_ids:
                if bid not in seen_book_ids:
                    seen_book_ids.add(bid)
                    target_book_ids.append(bid)

        for bid in anon_book_ids:
            if bid not in seen_book_ids:
                seen_book_ids.add(bid)
                target_book_ids.append(bid)

    if max_books > 0 and len(target_book_ids) > max_books:
        target_book_ids = target_book_ids[:max_books]
    selected_set = set(target_book_ids)

    (
        new_titles,
        new_count,
        refreshed_count,
        skipped_existing,
        skipped_external,
        failed_ids,
        failed_count,
    ) = await _ingest_esj_book_ids(
        target_book_ids,
        prefix=prefix,
        force=force,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=source_registry,
        source_service=source_service,
        on_progress=on_progress,
    )

    # Only mark authors whose full discovered book list was attempted in this batch.
    completed_authors = [
        name for name, ids in author_book_groups if ids and all(bid in selected_set for bid in ids)
    ]
    if completed_authors:
        uow = SqlUnitOfWork(session_factory)

        def _touch_authors(uw: SqlUnitOfWork) -> None:
            repo = SQLAlchemyAuthorRepository(uw.session)
            for name in completed_authors:
                repo.touch_last_update_by_source_name(SOURCE_ESJ, name)

        await run_write_transaction(uow, _touch_authors)

    return TaskResult(
        summary=_format_discovery_summary(
            prefix,
            new_count=new_count,
            refreshed_count=refreshed_count,
            skipped_existing=skipped_existing,
            skipped_external=skipped_external,
            failed_count=failed_count,
        ),
        new_novel_titles=new_titles,
        failed_ids=failed_ids,
    )


async def fetch_esj_ranking(
    *,
    category: int = 2,
    sort: int = 7,
    pages: int = 2,
    min_like: int = 0,
    min_words: int = 0,
    r18_only: bool = False,
    expand_authors: bool = True,
    max_books: int = 30,
    force: bool = False,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Discover high-signal books on ESJZone list rankings and optionally expand their authors."""
    if category not in ESJ_CATEGORIES:
        raise ValidationError("ESJ 分类仅支持 0（全部）/ 1（日轻）/ 2（原创）/ 3（韩轻）")
    if sort not in ESJ_SORTS:
        raise ValidationError("ESJ 排序仅支持 1 ~ 8（推荐 7=最多收藏、1=最新更新）")

    registry, plugin = _resolve_esj_plugin(source_registry, source_service)
    runtime, creds = await _load_esj_runtime_and_creds(session_factory, source_service)
    prefix = f"ESJ 排行 ({_CATEGORY_LABELS.get(category, category)}/{_SORT_LABELS.get(sort, sort)})"

    return await _discover_esj_books(
        prefix=prefix,
        fetch_page_fn=lambda page: plugin.fetch_book_list(
            category=category, sort=sort, page=page, runtime=runtime, credentials=creds
        ),
        sort=sort,
        pages=pages,
        min_like=max(0, min_like),
        min_words=max(0, min_words),
        r18_only=r18_only,
        expand_authors=expand_authors,
        max_books=max(0, max_books),
        force=force,
        plugin=plugin,
        runtime=runtime,
        creds=creds,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=registry,
        source_service=source_service,
        on_progress=on_progress,
    )


async def fetch_esj_search(
    *,
    query: str,
    category: int = 0,
    sort: int = 7,
    pages: int = 2,
    min_like: int = 0,
    min_words: int = 0,
    r18_only: bool = False,
    expand_authors: bool = True,
    max_books: int = 30,
    force: bool = False,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Search ESJZone by tag/keyword and optionally crawl full catalogues of qualifying authors."""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        raise ValidationError("搜索关键词/标签不能为空")
    if category not in ESJ_CATEGORIES:
        raise ValidationError("ESJ 分类仅支持 0（全部）/ 1（日轻）/ 2（原创）/ 3（韩轻）")
    if sort not in ESJ_SORTS:
        raise ValidationError("ESJ 排序仅支持 1 ~ 8（推荐 7=最多收藏、1=最新更新）")

    registry, plugin = _resolve_esj_plugin(source_registry, source_service)
    runtime, creds = await _load_esj_runtime_and_creds(session_factory, source_service)
    prefix = f"ESJ 搜索 ({cleaned_query})"

    return await _discover_esj_books(
        prefix=prefix,
        fetch_page_fn=lambda page: plugin.fetch_tag_books(
            cleaned_query, category=category, sort=sort, page=page, runtime=runtime, credentials=creds
        ),
        sort=sort,
        pages=pages,
        min_like=max(0, min_like),
        min_words=max(0, min_words),
        r18_only=r18_only,
        expand_authors=expand_authors,
        max_books=max(0, max_books),
        force=force,
        plugin=plugin,
        runtime=runtime,
        creds=creds,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=registry,
        source_service=source_service,
        on_progress=on_progress,
    )


async def fetch_esj_author_books(
    *,
    author: str,
    max_pages: int = 5,
    force: bool = False,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Fetch all ESJZone books written by an author (identified by author name or DB author_id)."""
    raw_author = (author or "").strip()
    if not raw_author:
        raise ValidationError("作者名称或 ID 不能为空")

    registry, plugin = _resolve_esj_plugin(source_registry, source_service)
    uow = SqlUnitOfWork(session_factory)

    is_numeric_id = raw_author.startswith("-") and raw_author[1:].isdigit()
    if not is_numeric_id and raw_author.isdigit():
        is_numeric_id = True

    author_name = raw_author.removeprefix("name:").strip()
    if is_numeric_id:
        parsed_id = int(raw_author)
        row = await read_transaction(
            uow, lambda uw: SQLAlchemyAuthorRepository(uw.session).get_by_id(parsed_id)
        )
        if row is not None:
            if row.get("source") != SOURCE_ESJ:
                raise ValidationError(f"作者 #{parsed_id} 不属于 ESJ 书源")
            resolved_name = (row.get("author_name") or "").strip()
            if not resolved_name:
                source_key = (row.get("source_key") or "").strip()
                resolved_name = (
                    source_key.removeprefix("name:").strip() if source_key.startswith("name:") else ""
                )
            if not resolved_name:
                raise ValidationError(f"ESJ 作者 #{parsed_id} 缺少作者名称，无法按作者页检索")
            author_name = resolved_name
        elif raw_author.startswith("-"):
            raise ValidationError(f"未找到作者 #{parsed_id}")

    if author_name in ESJ_PLACEHOLDER_AUTHORS:
        raise ValidationError(f"不支持按占位作者名 {author_name!r} 检索")

    if not force:
        skipped = await read_transaction(
            uow,
            lambda uw: SQLAlchemyAuthorRepository(uw.session).was_any_updated_within(
                SOURCE_ESJ,
                author_name,
                resolve_author_cooldown_hours(uw.session),
            ),
        )
        if skipped:
            return TaskResult(summary=f"ESJ 作者 {author_name} 冷却期内已更新，跳过")

    runtime, creds = await _load_esj_runtime_and_creds(session_factory, source_service)
    if on_progress is not None:
        await on_progress(f"ESJ 作者 {author_name}：正在检索全部作品…")
    cards = await plugin.fetch_author_books(
        author_name,
        category=0,
        sort=1,
        max_pages=max(1, int(max_pages)),
        runtime=runtime,
        credentials=creds,
    )
    if not cards:
        return TaskResult(summary=f"ESJ 作者 {author_name}: 未找到作品")

    (
        new_titles,
        new_count,
        refreshed_count,
        skipped_existing,
        skipped_external,
        failed_ids,
        failed_count,
    ) = await _ingest_esj_book_ids(
        [c.book_id for c in cards],
        prefix=f"ESJ 作者 {author_name}",
        force=force,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=registry,
        source_service=source_service,
        on_progress=on_progress,
    )

    await run_write_transaction(
        uow,
        lambda uw: SQLAlchemyAuthorRepository(uw.session).touch_last_update_by_source_name(
            SOURCE_ESJ, author_name
        ),
    )

    return TaskResult(
        summary=_format_discovery_summary(
            f"ESJ 作者 {author_name}",
            new_count=new_count,
            refreshed_count=refreshed_count,
            skipped_existing=skipped_existing,
            skipped_external=skipped_external,
            failed_count=failed_count,
        ),
        new_novel_titles=new_titles,
        failed_ids=failed_ids,
    )


async def update_esj_library_books(
    *,
    only_favourites: bool = False,
    limit: int | None = None,
    force: bool = False,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Incrementally check ESJZone books already in the library for new chapters."""
    registry, _plugin = _resolve_esj_plugin(source_registry, source_service)
    uow = SqlUnitOfWork(session_factory)

    def _load_book_keys(uw: SqlUnitOfWork) -> list[str]:
        if only_favourites:
            stmt = (
                select(Series.source_key)
                .join(Novel, Novel.series_id == Series.series_id)
                .where(
                    Series.source == SOURCE_ESJ,
                    Novel.source == SOURCE_ESJ,
                    Novel.is_favourite.is_(True),
                )
                .distinct()
                .order_by(Series.source_key)
            )
        else:
            stmt = (
                select(Series.source_key).where(Series.source == SOURCE_ESJ).order_by(Series.series_id.desc())
            )
        if limit is not None and limit > 0:
            stmt = stmt.limit(limit)
        return [str(k).strip() for k in uw.session.execute(stmt).scalars().all() if str(k).strip()]

    book_keys = await read_transaction(uow, _load_book_keys)
    if not book_keys:
        empty_msg = (
            "ESJ 追更: 书库中暂无收藏的 ESJ 书籍" if only_favourites else "ESJ 追更: 书库中暂无 ESJ 书籍"
        )
        return TaskResult(summary=empty_msg)

    (
        new_titles,
        new_count,
        refreshed_count,
        skipped_existing,
        skipped_external,
        failed_ids,
        failed_count,
    ) = await _ingest_esj_book_ids(
        book_keys,
        prefix="ESJ 追更",
        force=force,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=registry,
        source_service=source_service,
        on_progress=on_progress,
    )

    return TaskResult(
        summary=_format_discovery_summary(
            "ESJ 追更",
            new_count=new_count,
            refreshed_count=refreshed_count,
            skipped_existing=skipped_existing,
            skipped_external=skipped_external,
            failed_count=failed_count,
        ),
        new_novel_titles=new_titles,
        failed_ids=failed_ids,
    )


__all__ = [
    "fetch_esj_author_books",
    "fetch_esj_ranking",
    "fetch_esj_search",
    "update_esj_library_books",
]
