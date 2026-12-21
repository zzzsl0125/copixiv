"""ESJZone discovery, author-catalogue expansion, and book-update orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy import select

from copixiv.core.exceptions import SourceChallengeError, ValidationError
from copixiv.core.models import SOURCE_ESJ, TaskResult
from copixiv.core.sources import SourceCredentialRecord, SourceRuntimeConfig
from copixiv.db.models import Novel, Series
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.novels.ingest import BookChapterIngestor, BookIngestOutcome
from copixiv.features.system.service import resolve_author_cooldown_hours
from copixiv.log import logger
from copixiv.sources.esj.client import (
    ESJ_CATEGORY_LABELS,
    ESJ_SORT_LABELS,
    EsjError,
    validate_esj_list_params,
)
from copixiv.sources.esj.parser import ESJ_PLACEHOLDER_AUTHORS, EsjBookCard, EsjBookListPage
from copixiv.sources.esj.plugin import EsjSourcePlugin
from copixiv.sources.registry import SourceRegistry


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
    skipped_existing_books: int = 0,
) -> str:
    parts = [f"新增 {new_count} 本小说"]
    if refreshed_count:
        parts.append(f"更新 {refreshed_count} 本")
    if skipped_existing_books:
        parts.append(f"跳过已入库 {skipped_existing_books} 本")
    if skipped_existing:
        parts.append(f"跳过已有 {skipped_existing} 章")
    if skipped_external:
        parts.append(f"跳过外链 {skipped_external} 条")
    if failed_count:
        parts.append(f"失败 {failed_count} 本")
    return f"{prefix}: " + "，".join(parts)


def _find_existing_esj_book_ids(uw: SqlUnitOfWork, book_ids: Sequence[str]) -> set[str]:
    """Return the subset of ESJ ``book_id`` values already persisted in ``series``."""
    cleaned = list(dict.fromkeys(str(bid).strip() for bid in book_ids if str(bid).strip()))
    if not cleaned:
        return set()
    stmt = select(Series.source_key).where(
        Series.source == SOURCE_ESJ,
        Series.source_key.in_(cleaned),
    )
    return {str(k).strip() for k in uw.session.execute(stmt).scalars().all() if str(k).strip()}


def _book_consumed_quota(out: Any) -> bool:
    """Return whether ingesting one book should count against ``max_books``."""
    if out.new_count > 0 or bool(out.titles):
        return True
    return isinstance(out, BookIngestOutcome) and out.skipped_existing > 0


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
        except (asyncio.CancelledError, SourceChallengeError):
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
    pages: int | None,
    min_like: int,
    min_words: int,
    r18_only: bool,
    expand_authors: bool,
    max_books: int,
    skip_existing: bool = False,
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
    """Shared pipeline: lazy list/tag pages → quality filter → optional skip/author expansion → ingest."""
    page_limit: int | None = max(1, int(pages)) if pages is not None else None
    effective_skip_existing = bool(skip_existing and not force)
    max_consecutive_failures = max(10, max_books) if max_books > 0 else 10
    uow = SqlUnitOfWork(session_factory)
    ingestor = BookChapterIngestor(
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=source_registry,
        source_service=source_service,
    )

    seen_card_ids: set[str] = set()
    attempted_book_ids: set[str] = set()
    skipped_existing_book_ids: set[str] = set()
    expanded_authors_cf: set[str] = set()
    matched_any_card = False
    quota_used = 0
    consecutive_failures = 0
    known_total_pages: int | None = None

    new_titles: list[str] = []
    failed_ids: list[int] = []
    new_count = 0
    refreshed_count = 0
    skipped_existing = 0
    skipped_external = 0
    failed_count = 0

    def _budget_exhausted() -> bool:
        return (max_books > 0 and quota_used >= max_books) or (
            consecutive_failures >= max_consecutive_failures
        )

    async def _try_ingest_one(book_id: str) -> None:
        nonlocal \
            consecutive_failures, \
            failed_count, \
            new_count, \
            quota_used, \
            refreshed_count, \
            skipped_existing, \
            skipped_external
        attempted_book_ids.add(book_id)
        if on_progress is not None:
            if max_books > 0:
                await on_progress(f"{prefix}：正在抓取第 {quota_used + 1}/{max_books} 本（esj:{book_id}）…")
            else:
                await on_progress(f"{prefix}：正在抓取 esj:{book_id}…")
        try:
            out = await ingestor.ingest_book(
                SOURCE_ESJ,
                book_id,
                force=force,
                on_progress=on_progress,
            )
        except (asyncio.CancelledError, SourceChallengeError):
            raise
        except Exception as exc:
            logger.warning(f"{prefix} 抓取 esj:{book_id} 失败: {exc}")
            failed_count += 1
            consecutive_failures += 1
            return

        new_titles.extend(out.new_titles)
        failed_ids.extend(out.failed_ids)
        new_count += out.new_count
        refreshed_count += max(len(out.titles) - out.new_count, 0)
        if isinstance(out, BookIngestOutcome):
            skipped_existing += out.skipped_existing
            skipped_external += out.skipped_external
            book_failures = out.failure_count
        else:
            book_failures = len(out.failed_ids)
        failed_count += book_failures

        if _book_consumed_quota(out):
            quota_used += 1
            consecutive_failures = 0
        elif book_failures > 0:
            consecutive_failures += 1

    page = 1
    while True:
        if _budget_exhausted() or (page_limit is not None and page > page_limit):
            break

        if on_progress is not None:
            total_hint = page_limit if page_limit is not None else known_total_pages
            if total_hint is not None:
                await on_progress(f"{prefix}：正在读取第 {page}/{total_hint} 页…")
            else:
                await on_progress(f"{prefix}：正在读取第 {page} 页…")

        page_res = await fetch_page_fn(page)
        known_total_pages = max(1, int(page_res.total_pages))

        new_cards_on_page = 0
        page_matched_cards: list[EsjBookCard] = []
        for card in page_res.items:
            if card.book_id in seen_card_ids:
                continue
            seen_card_ids.add(card.book_id)
            new_cards_on_page += 1
            if card.likes < min_like or card.word_count < min_words:
                continue
            if r18_only and not card.is_r18:
                continue
            page_matched_cards.append(card)

        if page_matched_cards:
            matched_any_card = True
            page_book_ids = [c.book_id for c in page_matched_cards]
            page_book_id_set = set(page_book_ids)
            page_named_authors: list[str] = []
            if expand_authors:
                seen_page_authors_cf: set[str] = set()
                for card in page_matched_cards:
                    cleaned = card.author_name.strip()
                    if cleaned in ESJ_PLACEHOLDER_AUTHORS:
                        continue
                    cf = cleaned.casefold()
                    if cf not in seen_page_authors_cf:
                        seen_page_authors_cf.add(cf)
                        page_named_authors.append(cleaned)

            if effective_skip_existing or (page_named_authors and not force):

                def _load_page_db_state(
                    uw: SqlUnitOfWork,
                    *,
                    book_ids: list[str] = page_book_ids,
                    author_names: list[str] = page_named_authors,
                ) -> tuple[set[str], set[str], set[str]]:
                    existing_books = (
                        _find_existing_esj_book_ids(uw, book_ids) if effective_skip_existing else set()
                    )
                    cooled: set[str] = set()
                    completed: set[str] = set()
                    if author_names:
                        repo = SQLAlchemyAuthorRepository(uw.session)
                        if not force:
                            cooldown = resolve_author_cooldown_hours(uw.session)
                            cooled = repo.find_updated_names_within(SOURCE_ESJ, author_names, cooldown)
                        if effective_skip_existing:
                            completed = repo.find_names_with_last_update(SOURCE_ESJ, author_names)
                    return existing_books, cooled, completed

                existing_page_books, cooled_lower, completed_lower = await read_transaction(
                    uow, _load_page_db_state
                )
            else:
                existing_page_books, cooled_lower, completed_lower = set(), set(), set()

            for card in page_matched_cards:
                if _budget_exhausted():
                    break
                cleaned_author = card.author_name.strip()
                if not expand_authors or cleaned_author in ESJ_PLACEHOLDER_AUTHORS:
                    if card.book_id in attempted_book_ids:
                        continue
                    if effective_skip_existing and card.book_id in existing_page_books:
                        skipped_existing_book_ids.add(card.book_id)
                        continue
                    await _try_ingest_one(card.book_id)
                    continue

                cf = cleaned_author.casefold()
                lower_name = cleaned_author.lower()
                if lower_name in cooled_lower:
                    if effective_skip_existing and card.book_id in existing_page_books:
                        skipped_existing_book_ids.add(card.book_id)
                    continue
                if cf in expanded_authors_cf:
                    if card.book_id in attempted_book_ids:
                        continue
                    if effective_skip_existing and card.book_id in existing_page_books:
                        skipped_existing_book_ids.add(card.book_id)
                        continue
                    await _try_ingest_one(card.book_id)
                    continue
                if (
                    effective_skip_existing
                    and card.book_id in existing_page_books
                    and lower_name in completed_lower
                ):
                    skipped_existing_book_ids.add(card.book_id)
                    continue

                expanded_authors_cf.add(cf)
                if on_progress is not None:
                    await on_progress(f"{prefix}：正在展开作者 {cleaned_author} 的全部作品…")
                try:
                    author_cards = await plugin.fetch_author_books(
                        cleaned_author,
                        category=0,
                        sort=1,
                        max_pages=5,
                        runtime=runtime,
                        credentials=creds,
                    )
                except (asyncio.CancelledError, SourceChallengeError):
                    raise
                except EsjError as exc:
                    logger.warning(f"{prefix} 展开作者 {cleaned_author!r} 失败: {exc}")
                    continue

                author_ids = list(dict.fromkeys(c.book_id for c in author_cards))
                # Preserve seed books from the current page even if tag search omitted them.
                for page_card in page_matched_cards:
                    if page_card.author_name.strip().casefold() == cf and page_card.book_id not in author_ids:
                        author_ids.append(page_card.book_id)

                if effective_skip_existing and author_ids:
                    unchecked_ids = [bid for bid in author_ids if bid not in page_book_id_set]
                    if unchecked_ids:

                        def _load_extra_existing(
                            uw: SqlUnitOfWork, ids: list[str] = unchecked_ids
                        ) -> set[str]:
                            return _find_existing_esj_book_ids(uw, ids)

                        extra_existing = await read_transaction(uow, _load_extra_existing)
                    else:
                        extra_existing = set()
                    existing_author_books = (existing_page_books & set(author_ids)) | extra_existing
                else:
                    existing_author_books = set()

                to_ingest: list[str] = []
                for bid in author_ids:
                    if bid in attempted_book_ids:
                        continue
                    if effective_skip_existing and bid in existing_author_books:
                        skipped_existing_book_ids.add(bid)
                        continue
                    to_ingest.append(bid)

                truncated = False
                for bid in to_ingest:
                    if _budget_exhausted():
                        truncated = True
                        break
                    await _try_ingest_one(bid)

                if author_ids and not truncated:

                    def _touch_author(uw: SqlUnitOfWork, target_author: str = cleaned_author) -> None:
                        SQLAlchemyAuthorRepository(uw.session).touch_last_update_by_source_name(
                            SOURCE_ESJ, target_author
                        )

                    await run_write_transaction(uow, _touch_author)

        if consecutive_failures >= max_consecutive_failures:
            logger.warning(f"{prefix} 连续失败 {consecutive_failures} 本，停止继续翻页")
            break
        if _budget_exhausted():
            break
        if new_cards_on_page == 0:
            break
        if page >= page_res.total_pages or _should_early_stop(
            page_res.items, sort=sort, min_like=min_like, min_words=min_words
        ):
            break
        page += 1

    if not matched_any_card:
        return TaskResult(summary=f"{prefix}: 未发现符合条件的书籍")

    skipped_existing_books = len(skipped_existing_book_ids)
    if not attempted_book_ids and skipped_existing_books > 0:
        return TaskResult(summary=f"{prefix}: 符合条件的 {skipped_existing_books} 本书籍均已入库，本次无新增")

    return TaskResult(
        summary=_format_discovery_summary(
            prefix,
            new_count=new_count,
            refreshed_count=refreshed_count,
            skipped_existing=skipped_existing,
            skipped_external=skipped_external,
            failed_count=failed_count,
            skipped_existing_books=skipped_existing_books,
        ),
        new_novel_titles=new_titles,
        failed_ids=list(dict.fromkeys(failed_ids)),
    )


async def fetch_esj_ranking(
    *,
    category: int = 2,
    sort: int = 7,
    pages: int | None = None,
    min_like: int = 0,
    min_words: int = 0,
    r18_only: bool = False,
    expand_authors: bool = True,
    max_books: int = 30,
    skip_existing: bool = True,
    force: bool = False,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Discover high-signal books on ESJZone list rankings and optionally expand their authors."""
    validate_esj_list_params(category, sort)

    registry, plugin = _resolve_esj_plugin(source_registry, source_service)
    runtime, creds = await _load_esj_runtime_and_creds(session_factory, source_service)
    prefix = f"ESJ 排行 ({ESJ_CATEGORY_LABELS.get(category, category)}/{ESJ_SORT_LABELS.get(sort, sort)})"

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
        skip_existing=skip_existing,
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
    validate_esj_list_params(category, sort)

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
        skip_existing=False,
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
