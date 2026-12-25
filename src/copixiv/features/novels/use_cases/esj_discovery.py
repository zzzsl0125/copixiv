"""ESJZone discovery, author-catalogue expansion, and book-update orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from copixiv.core.exceptions import SourceChallengeError, ValidationError
from copixiv.core.models import SOURCE_ESJ, TaskResult
from copixiv.core.sources import SourceCredentialRecord, SourceRuntimeConfig
from copixiv.db.models import Novel, Series, Setting
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.novels.ingest import BookChapterIngestor, BookIngestOutcome
from copixiv.features.novels.ingest.book_types import (
    BookOutcomeAccumulator,
    load_source_runtime_and_creds,
)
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

_ESJ_UPDATE_CURSOR_KEY = "esj_book_update_cursor"
_ESJ_UPDATE_FAV_CURSOR_KEY = "esj_book_update_fav_cursor"


def _parse_cursor_id(raw: Any) -> int:
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class _EsjDiscoveryOptions:
    prefix: str
    sort: int
    pages: int | None
    min_like: int
    min_words: int
    r18_only: bool
    expand_authors: bool
    max_books: int
    skip_existing: bool = False
    force: bool = False


@dataclass(frozen=True)
class _EsjDiscoveryDeps:
    plugin: EsjSourcePlugin
    runtime: SourceRuntimeConfig
    creds: Sequence[SourceCredentialRecord]
    session_factory: Any
    file_storage: Any
    image_downloader: Any
    source_registry: SourceRegistry | None
    source_service: Any | None
    on_progress: Callable[[str], Awaitable[None]] | None = None


@dataclass
class _EsjDiscoveryState:
    opts: _EsjDiscoveryOptions
    deps: _EsjDiscoveryDeps
    uow: SqlUnitOfWork
    ingestor: BookChapterIngestor
    outcome: BookOutcomeAccumulator = field(default_factory=BookOutcomeAccumulator)
    seen_card_ids: set[str] = field(default_factory=set)
    attempted_book_ids: set[str] = field(default_factory=set)
    skipped_existing_book_ids: set[str] = field(default_factory=set)
    expanded_authors_lower: set[str] = field(default_factory=set)
    matched_any_card: bool = False
    quota_used: int = 0
    consecutive_failures: int = 0
    known_total_pages: int | None = None

    @property
    def page_limit(self) -> int | None:
        return max(1, int(self.opts.pages)) if self.opts.pages is not None else None

    @property
    def effective_skip_existing(self) -> bool:
        return bool(self.opts.skip_existing and not self.opts.force)

    @property
    def max_consecutive_failures(self) -> int:
        return max(10, self.opts.max_books) if self.opts.max_books > 0 else 10

    def budget_exhausted(self) -> bool:
        return (self.opts.max_books > 0 and self.quota_used >= self.opts.max_books) or (
            self.consecutive_failures >= self.max_consecutive_failures
        )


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
    raise ValidationError("ESJ 书源未注册或类型不匹配")


def _format_discovery_summary(
    prefix: str,
    outcome: BookOutcomeAccumulator,
    *,
    skipped_existing_books: int = 0,
) -> str:
    parts = [f"新增 {outcome.new_count} 本小说"]
    if outcome.refreshed_count:
        parts.append(f"更新 {outcome.refreshed_count} 本")
    if skipped_existing_books:
        parts.append(f"跳过已入库 {skipped_existing_books} 本")
    if outcome.skipped_existing:
        parts.append(f"跳过已有 {outcome.skipped_existing} 章")
    if outcome.skipped_external:
        parts.append(f"跳过外链 {outcome.skipped_external} 条")
    if outcome.failure_count:
        parts.append(f"失败 {outcome.failure_count} 本")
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


def _book_consumed_quota(out: BookIngestOutcome) -> bool:
    """Return whether ingesting one book should count against ``max_books``."""
    return out.new_count > 0 or bool(out.titles) or out.skipped_existing > 0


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
    on_book_done: Callable[[str], Awaitable[None]] | None = None,
) -> BookOutcomeAccumulator:
    """Ingest a sequence of ESJ ``book_id`` values sequentially with progress reporting."""
    outcome = BookOutcomeAccumulator()
    unique_ids = list(dict.fromkeys(str(bid).strip() for bid in book_ids if str(bid).strip()))
    if not unique_ids:
        return outcome

    ingestor = BookChapterIngestor(
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=source_registry,
        source_service=source_service,
    )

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
            reason = str(exc) or type(exc).__name__
            logger.warning(f"{prefix} 抓取 esj:{book_id} 失败: {reason}")
            outcome.record_failure(book_id, reason)
            if on_book_done is not None:
                await on_book_done(book_id)
            continue
        outcome.merge_outcome(out)
        if on_book_done is not None:
            await on_book_done(book_id)

    return outcome


def _should_early_stop(
    page_items: Sequence[EsjBookCard], *, sort: int, min_like: int, min_words: int
) -> bool:
    if not page_items:
        return True
    if sort == 7 and min_like > 0 and all(card.likes < min_like for card in page_items):
        return True
    return bool(sort == 8 and min_words > 0 and all(card.word_count < min_words for card in page_items))


async def _try_ingest_one(state: _EsjDiscoveryState, book_id: str) -> None:
    opts = state.opts
    deps = state.deps
    state.attempted_book_ids.add(book_id)
    if deps.on_progress is not None:
        if opts.max_books > 0:
            await deps.on_progress(
                f"{opts.prefix}：正在抓取第 {state.quota_used + 1}/{opts.max_books} 本（esj:{book_id}）…"
            )
        else:
            await deps.on_progress(f"{opts.prefix}：正在抓取 esj:{book_id}…")
    try:
        out = await state.ingestor.ingest_book(
            SOURCE_ESJ,
            book_id,
            force=opts.force,
            on_progress=deps.on_progress,
        )
    except (asyncio.CancelledError, SourceChallengeError):
        raise
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        logger.warning(f"{opts.prefix} 抓取 esj:{book_id} 失败: {reason}")
        state.outcome.record_failure(book_id, reason)
        state.consecutive_failures += 1
        return

    state.outcome.merge_outcome(out)
    if _book_consumed_quota(out):
        state.quota_used += 1
        state.consecutive_failures = 0
    elif out.failure_count > 0:
        state.consecutive_failures += 1


async def _ingest_single_card(
    state: _EsjDiscoveryState,
    book_id: str,
    existing_page_books: set[str],
) -> None:
    if book_id in state.attempted_book_ids:
        return
    if state.effective_skip_existing and book_id in existing_page_books:
        state.skipped_existing_book_ids.add(book_id)
        return
    await _try_ingest_one(state, book_id)


async def _load_page_db_state(
    state: _EsjDiscoveryState,
    page_book_ids: list[str],
    page_named_authors: list[str],
) -> tuple[set[str], set[str], set[str]]:
    if not (state.effective_skip_existing or (page_named_authors and not state.opts.force)):
        return set(), set(), set()

    def _query(uw: SqlUnitOfWork) -> tuple[set[str], set[str], set[str]]:
        existing_books = (
            _find_existing_esj_book_ids(uw, page_book_ids) if state.effective_skip_existing else set()
        )
        cooled: set[str] = set()
        completed: set[str] = set()
        if page_named_authors:
            repo = SQLAlchemyAuthorRepository(uw.session)
            if not state.opts.force:
                cooldown = resolve_author_cooldown_hours(uw.session)
                cooled = repo.find_updated_names_within(SOURCE_ESJ, page_named_authors, cooldown)
            if state.effective_skip_existing:
                completed = repo.find_names_with_last_update(SOURCE_ESJ, page_named_authors)
        return existing_books, cooled, completed

    return await read_transaction(state.uow, _query)


async def _expand_and_ingest_author(
    state: _EsjDiscoveryState,
    cleaned_author: str,
    lower_name: str,
    page_matched_cards: list[EsjBookCard],
    page_book_id_set: set[str],
    existing_page_books: set[str],
) -> None:
    opts = state.opts
    deps = state.deps
    state.expanded_authors_lower.add(lower_name)
    if deps.on_progress is not None:
        await deps.on_progress(f"{opts.prefix}：正在展开作者 {cleaned_author} 的全部作品…")
    try:
        author_cards = await deps.plugin.fetch_author_books(
            cleaned_author,
            category=0,
            sort=1,
            max_pages=5,
            runtime=deps.runtime,
            credentials=deps.creds,
        )
    except (asyncio.CancelledError, SourceChallengeError):
        raise
    except EsjError as exc:
        logger.warning(f"{opts.prefix} 展开作者 {cleaned_author!r} 失败: {exc}")
        return

    author_ids = list(dict.fromkeys(c.book_id for c in author_cards))
    # Preserve seed books from the current page even if tag search omitted them.
    for page_card in page_matched_cards:
        if page_card.author_name.strip().lower() == lower_name and page_card.book_id not in author_ids:
            author_ids.append(page_card.book_id)

    if state.effective_skip_existing and author_ids:
        unchecked_ids = [bid for bid in author_ids if bid not in page_book_id_set]
        if unchecked_ids:

            def _load_extra_existing(uw: SqlUnitOfWork, ids: list[str] = unchecked_ids) -> set[str]:
                return _find_existing_esj_book_ids(uw, ids)

            extra_existing = await read_transaction(state.uow, _load_extra_existing)
        else:
            extra_existing = set()
        existing_author_books = (existing_page_books & set(author_ids)) | extra_existing
    else:
        existing_author_books = set()

    to_ingest: list[str] = []
    for bid in author_ids:
        if bid in state.attempted_book_ids:
            continue
        if state.effective_skip_existing and bid in existing_author_books:
            state.skipped_existing_book_ids.add(bid)
            continue
        to_ingest.append(bid)

    truncated = False
    for bid in to_ingest:
        if state.budget_exhausted():
            truncated = True
            break
        await _try_ingest_one(state, bid)

    if author_ids and not truncated:

        def _touch_author(uw: SqlUnitOfWork, target_author: str = cleaned_author) -> None:
            SQLAlchemyAuthorRepository(uw.session).touch_last_update_by_source_name(SOURCE_ESJ, target_author)

        await run_write_transaction(state.uow, _touch_author)


async def _process_discovery_page(
    state: _EsjDiscoveryState,
    page_matched_cards: list[EsjBookCard],
) -> None:
    state.matched_any_card = True
    page_book_ids = [c.book_id for c in page_matched_cards]
    page_book_id_set = set(page_book_ids)
    page_named_authors: list[str] = []
    if state.opts.expand_authors:
        seen_page_authors_lower: set[str] = set()
        for card in page_matched_cards:
            cleaned = card.author_name.strip()
            if cleaned in ESJ_PLACEHOLDER_AUTHORS:
                continue
            lower_name = cleaned.lower()
            if lower_name not in seen_page_authors_lower:
                seen_page_authors_lower.add(lower_name)
                page_named_authors.append(cleaned)

    existing_page_books, cooled_lower, completed_lower = await _load_page_db_state(
        state, page_book_ids, page_named_authors
    )

    for card in page_matched_cards:
        if state.budget_exhausted():
            break
        cleaned_author = card.author_name.strip()
        if not state.opts.expand_authors or cleaned_author in ESJ_PLACEHOLDER_AUTHORS:
            await _ingest_single_card(state, card.book_id, existing_page_books)
            continue

        lower_name = cleaned_author.lower()
        if lower_name in cooled_lower:
            if state.effective_skip_existing and card.book_id in existing_page_books:
                state.skipped_existing_book_ids.add(card.book_id)
            continue
        if lower_name in state.expanded_authors_lower:
            await _ingest_single_card(state, card.book_id, existing_page_books)
            continue
        if (
            state.effective_skip_existing
            and card.book_id in existing_page_books
            and lower_name in completed_lower
        ):
            state.skipped_existing_book_ids.add(card.book_id)
            continue

        await _expand_and_ingest_author(
            state, cleaned_author, lower_name, page_matched_cards, page_book_id_set, existing_page_books
        )


async def _discover_esj_books(
    fetch_page_fn: Callable[[int], Awaitable[EsjBookListPage]],
    opts: _EsjDiscoveryOptions,
    deps: _EsjDiscoveryDeps,
) -> TaskResult:
    """Shared pipeline: lazy list/tag pages → quality filter → optional skip/author expansion → ingest."""
    state = _EsjDiscoveryState(
        opts=opts,
        deps=deps,
        uow=SqlUnitOfWork(deps.session_factory),
        ingestor=BookChapterIngestor(
            session_factory=deps.session_factory,
            file_storage=deps.file_storage,
            image_downloader=deps.image_downloader,
            source_registry=deps.source_registry,
            source_service=deps.source_service,
        ),
    )

    page = 1
    while True:
        if state.budget_exhausted() or (state.page_limit is not None and page > state.page_limit):
            break

        if deps.on_progress is not None:
            total_hint = state.page_limit if state.page_limit is not None else state.known_total_pages
            if total_hint is not None:
                await deps.on_progress(f"{opts.prefix}：正在读取第 {page}/{total_hint} 页…")
            else:
                await deps.on_progress(f"{opts.prefix}：正在读取第 {page} 页…")

        page_res = await fetch_page_fn(page)
        state.known_total_pages = max(1, int(page_res.total_pages))

        new_cards_on_page = 0
        page_matched_cards: list[EsjBookCard] = []
        for card in page_res.items:
            if card.book_id in state.seen_card_ids:
                continue
            state.seen_card_ids.add(card.book_id)
            new_cards_on_page += 1
            if card.likes < opts.min_like or card.word_count < opts.min_words:
                continue
            if opts.r18_only and not card.is_r18:
                continue
            page_matched_cards.append(card)

        if page_matched_cards:
            await _process_discovery_page(state, page_matched_cards)

        if state.budget_exhausted():
            if state.consecutive_failures >= state.max_consecutive_failures:
                logger.warning(f"{opts.prefix} 连续失败 {state.consecutive_failures} 本，停止继续翻页")
            break
        if new_cards_on_page == 0:
            break
        if page >= page_res.total_pages or _should_early_stop(
            page_res.items, sort=opts.sort, min_like=opts.min_like, min_words=opts.min_words
        ):
            break
        page += 1

    if not state.matched_any_card:
        return TaskResult(summary=f"{opts.prefix}: 未发现符合条件的书籍")

    skipped_existing_books = len(state.skipped_existing_book_ids)
    if not state.attempted_book_ids and skipped_existing_books > 0:
        return TaskResult(
            summary=f"{opts.prefix}: 符合条件的 {skipped_existing_books} 本书籍均已入库，本次无新增"
        )

    return TaskResult(
        summary=_format_discovery_summary(
            opts.prefix,
            state.outcome,
            skipped_existing_books=skipped_existing_books,
        ),
        new_novel_titles=state.outcome.new_titles,
        failed_ids=state.outcome.failed_ids,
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
    runtime, creds = await load_source_runtime_and_creds(
        session_factory,
        SOURCE_ESJ,
        source_service=source_service,
        source_registry=registry,
    )
    prefix = f"ESJ 排行 ({ESJ_CATEGORY_LABELS.get(category, category)}/{ESJ_SORT_LABELS.get(sort, sort)})"

    return await _discover_esj_books(
        lambda page: plugin.fetch_book_list(
            category=category, sort=sort, page=page, runtime=runtime, credentials=creds
        ),
        _EsjDiscoveryOptions(
            prefix=prefix,
            sort=sort,
            pages=pages,
            min_like=max(0, min_like),
            min_words=max(0, min_words),
            r18_only=r18_only,
            expand_authors=expand_authors,
            max_books=max(0, max_books),
            skip_existing=skip_existing,
            force=force,
        ),
        _EsjDiscoveryDeps(
            plugin=plugin,
            runtime=runtime,
            creds=creds,
            session_factory=session_factory,
            file_storage=file_storage,
            image_downloader=image_downloader,
            source_registry=registry,
            source_service=source_service,
            on_progress=on_progress,
        ),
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
    skip_existing: bool = False,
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
    runtime, creds = await load_source_runtime_and_creds(
        session_factory,
        SOURCE_ESJ,
        source_service=source_service,
        source_registry=registry,
    )
    prefix = f"ESJ 搜索 ({cleaned_query})"

    return await _discover_esj_books(
        lambda page: plugin.fetch_tag_books(
            cleaned_query, category=category, sort=sort, page=page, runtime=runtime, credentials=creds
        ),
        _EsjDiscoveryOptions(
            prefix=prefix,
            sort=sort,
            pages=pages,
            min_like=max(0, min_like),
            min_words=max(0, min_words),
            r18_only=r18_only,
            expand_authors=expand_authors,
            max_books=max(0, max_books),
            skip_existing=skip_existing,
            force=force,
        ),
        _EsjDiscoveryDeps(
            plugin=plugin,
            runtime=runtime,
            creds=creds,
            session_factory=session_factory,
            file_storage=file_storage,
            image_downloader=image_downloader,
            source_registry=registry,
            source_service=source_service,
            on_progress=on_progress,
        ),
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

    runtime, creds = await load_source_runtime_and_creds(
        session_factory,
        SOURCE_ESJ,
        source_service=source_service,
        source_registry=registry,
    )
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

    outcome = await _ingest_esj_book_ids(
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
        summary=_format_discovery_summary(f"ESJ 作者 {author_name}", outcome),
        new_novel_titles=outcome.new_titles,
        failed_ids=outcome.failed_ids,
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
    cursor_key = _ESJ_UPDATE_FAV_CURSOR_KEY if only_favourites else _ESJ_UPDATE_CURSOR_KEY

    def _base_stmt() -> Any:
        if only_favourites:
            return (
                select(Series.series_id, Series.source_key)
                .join(Novel, Novel.series_id == Series.series_id)
                .where(
                    Series.source == SOURCE_ESJ,
                    Novel.source == SOURCE_ESJ,
                    Novel.is_favourite.is_(True),
                )
                .distinct()
                .order_by(Series.series_id.asc())
            )
        return (
            select(Series.series_id, Series.source_key)
            .where(Series.source == SOURCE_ESJ)
            .order_by(Series.series_id.asc())
        )

    def _load_book_entries(uw: SqlUnitOfWork) -> list[tuple[int, str]]:
        if limit is not None and limit > 0:
            setting = uw.session.get(Setting, cursor_key)
            cursor_id = _parse_cursor_id(setting.value if setting is not None else None)
            rows = list(
                uw.session.execute(_base_stmt().where(Series.series_id > cursor_id).limit(limit)).all()
            )
            remaining = limit - len(rows)
            if remaining > 0 and cursor_id > 0:
                rows.extend(
                    uw.session.execute(
                        _base_stmt().where(Series.series_id <= cursor_id).limit(remaining)
                    ).all()
                )
        else:
            rows = list(uw.session.execute(_base_stmt()).all())

        entries: list[tuple[int, str]] = []
        seen_keys: set[str] = set()
        for sid, raw_key in rows:
            key = str(raw_key).strip()
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            entries.append((int(sid), key))
        return entries

    book_entries = await read_transaction(uow, _load_book_entries)
    if not book_entries:
        empty_msg = (
            "ESJ 追更: 书库中暂无收藏的 ESJ 书籍" if only_favourites else "ESJ 追更: 书库中暂无 ESJ 书籍"
        )
        return TaskResult(summary=empty_msg)

    key_to_sid = {book_key: sid for sid, book_key in book_entries}

    async def _persist_cursor(book_key: str) -> None:
        sid = key_to_sid.get(book_key)
        if sid is None:
            return

        def _save(uw: SqlUnitOfWork, last_sid: int = sid) -> None:
            uw.session.merge(Setting(key=cursor_key, value=str(last_sid)))

        await run_write_transaction(uow, _save)

    outcome = await _ingest_esj_book_ids(
        [book_key for _, book_key in book_entries],
        prefix="ESJ 追更",
        force=force,
        session_factory=session_factory,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=registry,
        source_service=source_service,
        on_progress=on_progress,
        on_book_done=_persist_cursor,
    )

    return TaskResult(
        summary=_format_discovery_summary("ESJ 追更", outcome),
        new_novel_titles=outcome.new_titles,
        failed_ids=outcome.failed_ids,
    )


__all__ = [
    "fetch_esj_author_books",
    "fetch_esj_ranking",
    "fetch_esj_search",
    "update_esj_library_books",
]
