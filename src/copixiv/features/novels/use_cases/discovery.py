"""Novel discovery and Pixiv crawl orchestration use cases.

Contains all pure business orchestration previously embedded inside
``tasks/novels.py``, taking explicit runtime dependencies instead of
``TaskContext``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from copixiv.core.draft import safe_get
from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_PIXIV, TaskResult
from copixiv.core.sources import SourceCapability
from copixiv.core.text import filter_chinese
from copixiv.core.time import month_ranges
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.ingest import ingest
from copixiv.features.novels.ingest.source_actions import get_source_ingest_adapter
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.system.service import resolve_author_cooldown_hours, resolve_failed_max_retries
from copixiv.log import logger
from copixiv.pixiv.client import PixivClient
from copixiv.sources import SourceRegistry, build_default_source_registry

# How many ``fetch_author_novels`` branches may run at once during ranking/search fan-out.
_FAN_OUT_LIMIT = 8


def _ensure_pixiv_enabled(source_service: Any | None) -> None:
    if source_service is not None and not source_service.is_enabled(SOURCE_PIXIV):
        raise ValidationError("Pixiv 书源已禁用")


def _resolve_registry(
    source_registry: Any | None,
    source_service: Any | None,
) -> SourceRegistry | None:
    if source_service is not None and getattr(source_service, "registry", None) is not None:
        return source_service.registry
    return source_registry


def _batch_summary(prefix: str, out: Any) -> str:
    """One-line result summary that does not hide partial failure."""
    new = out.new_count
    refreshed = max(len(out.titles) - new, 0)
    summary = f"{prefix}: 新增 {new} 本小说"
    if refreshed:
        summary += f"，更新 {refreshed} 本"
    failed = len(out.failed_ids)
    if failed:
        summary += f"，失败 {failed} 本"
    return summary


async def fetch_follow_feed(
    *,
    days: int = 3,
    force: bool = False,
    session_factory: Any,
    client: PixivClient | None,
    file_storage: Any,
    image_downloader: Any,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Fetch new novels from followed users on Pixiv."""
    _ensure_pixiv_enabled(source_service)
    if client is None:
        raise RuntimeError("PixivClient is not configured")
    if on_progress is not None:
        await on_progress(f"关注更新：正在拉取最近 {days} 天动态…")
    fetch_til = datetime.now().astimezone() - timedelta(days=days)
    async with client.account_rule(force_follow=True):
        resp = await client.novel_follow(fetch_til=fetch_til)

    novels = filter_chinese(safe_get(resp, "novels", []))
    if on_progress is not None and novels:
        await on_progress(f"关注更新：正在入库 {len(novels)} 篇中文作品…")
    out = await ingest(
        novels,
        force=force,
        session_factory=session_factory,
        client=client,
        file_storage=file_storage,
        image_downloader=image_downloader,
    )

    return TaskResult(
        summary=_batch_summary("关注更新", out),
        new_novel_titles=out.new_titles,
        failed_ids=out.failed_ids,
    )


async def fetch_author_novels(
    author_source_key: str,
    *,
    force: bool = False,
    auto_follow: bool = True,
    uow: SqlUnitOfWork,
    client: PixivClient | None,
    file_storage: Any,
    image_downloader: Any,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Fetch all novels by a Pixiv author (identified by external ``source_key``)."""
    _ensure_pixiv_enabled(source_service)
    if client is None:
        raise RuntimeError("PixivClient is not configured")

    author_key = str(author_source_key)

    def _plan(uw: SqlUnitOfWork) -> tuple[bool, dict | None]:
        repo = SQLAlchemyAuthorRepository(uw.session)
        cooldown_hours = resolve_author_cooldown_hours(uw.session)
        skip = (not force) and repo.was_updated_today_by_source_key(
            SOURCE_PIXIV, author_key, cooldown_hours=cooldown_hours
        )
        return skip, (None if skip else repo.get_by_source_key(SOURCE_PIXIV, author_key))

    skip, author = await read_transaction(uow, _plan)
    if skip:
        logger.info(f"Skip Author {author_key}, already updated today.")
        return TaskResult(summary=f"作者 #{author_key} 今日已更新，跳过")

    remote_author_id = int(author_key)
    if not author and auto_follow:
        async with client.account_rule(force_follow=True):
            await client.user_follow_add(remote_author_id)

    if on_progress is not None:
        await on_progress(f"作者 #{author_key}：正在拉取作品目录…")
    resp = await client.user_novels(remote_author_id, fetch_all=True)
    raw_novels = safe_get(resp, "novels", [])
    novels = filter_chinese(raw_novels)
    if on_progress is not None and novels:
        await on_progress(f"作者 #{author_key}：正在入库 {len(novels)} 篇中文作品…")

    out = await ingest(
        novels,
        force=force,
        session_factory=uow.session_factory,
        client=client,
        file_storage=file_storage,
        image_downloader=image_downloader,
    )

    name = (
        safe_get(resp, "user.name", "")
        or next((safe_get(n, "user.name", "") for n in raw_novels if safe_get(n, "user.name")), "")
        or (author.get("author_name") or "" if author else "")
    )

    def _finish_author_update(uw: SqlUnitOfWork) -> None:
        db_aid = EntityResolver(uw.session).resolve_author(
            SOURCE_PIXIV,
            author_key,
            name=name or None,
        )
        repo = SQLAlchemyAuthorRepository(uw.session)
        repo.update_last_update(db_aid)
        if name and (author is None or author.get("author_name") != name):
            repo.update_author_name(db_aid, name)

    await run_write_transaction(uow, _finish_author_update)

    label = name or f"#{author_key}"
    return TaskResult(
        summary=_batch_summary(f"作者 {label}", out),
        new_novel_titles=out.new_titles,
        failed_ids=out.failed_ids,
    )


async def fetch_special_follow_novels(
    *,
    uow: SqlUnitOfWork,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Check for new novels from specially-followed authors across supported sources."""
    authors_by_source = await read_transaction(
        uow,
        lambda uw: SQLAlchemyAuthorRepository(uw.session).get_special_follow_authors_by_source(),
    )

    if not authors_by_source:
        logger.info("No special followed authors.")
        return TaskResult(summary="无特别关注的作者")

    registry = _resolve_registry(source_registry, source_service)
    total_new = 0
    total_refreshed = 0
    total_failed = 0
    new_titles: list[str] = []
    failed_ids: list[int] = []

    for src, keys in authors_by_source.items():
        if not keys:
            continue
        if source_service is not None and not source_service.is_enabled(src):
            logger.info(f"Special follow: skipping disabled source {src}")
            continue
        if registry is None or not registry.has_capability(src, SourceCapability.AUTHOR_FEED):
            logger.info(f"Special follow: skipping unsupported source {src}")
            continue

        adapter = get_source_ingest_adapter(
            src,
            source_registry=registry,
            source_service=source_service,
        )
        src_out = await adapter.fetch_special_follow(
            keys,
            uow=uow,
            file_storage=file_storage,
            image_downloader=image_downloader,
            on_progress=on_progress,
        )
        new_titles.extend(src_out.new_titles)
        failed_ids.extend(src_out.failed_ids)
        total_new += src_out.new_count
        total_refreshed += max(len(src_out.titles) - src_out.new_count, 0)
        total_failed += src_out.failure_count

    summary = f"特别关注: 新增 {total_new} 本小说"
    if total_refreshed:
        summary += f"，更新 {total_refreshed} 本"
    if total_failed:
        summary += f"，失败 {total_failed} 本"

    return TaskResult(
        summary=summary,
        new_novel_titles=new_titles,
        failed_ids=list(dict.fromkeys(failed_ids)),
    )


async def fan_out_author_fetch(
    novels: list,
    *,
    force: bool,
    client: PixivClient,
    file_storage: Any,
    image_downloader: Any,
    child_uow_factory: Callable[[], SqlUnitOfWork],
    seen_authors: set[str] | None = None,
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    stats: dict[str, int] | None = None,
) -> tuple[list[str], list[int]]:
    """Filter to Chinese novels and fan out ``fetch_author_novels`` concurrently."""
    cn = filter_chinese(novels)
    if not cn:
        return [], []

    authors = {str(safe_get(n, "user.id")) for n in cn if safe_get(n, "user.id") is not None}
    if seen_authors is not None:
        authors -= seen_authors
        seen_authors.update(authors)
    if not authors:
        return [], []

    author_list = sorted(authors)
    total = len(author_list)
    completed = 0
    if on_progress is not None:
        await on_progress(f"正在抓取 {total} 位作者的作品…")

    async with client.account_rule():
        gate = asyncio.Semaphore(_FAN_OUT_LIMIT)

        async def _one(akey: str) -> TaskResult:
            nonlocal completed
            async with gate:
                try:
                    res = await fetch_author_novels(
                        akey,
                        force=force,
                        uow=child_uow_factory(),
                        client=client,
                        file_storage=file_storage,
                        image_downloader=image_downloader,
                        source_service=source_service,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    completed += 1
                    if on_progress is not None:
                        await on_progress(f"作者抓取进度 {completed}/{total}（#{akey} 失败）")
                    raise
                completed += 1
                if on_progress is not None:
                    await on_progress(f"作者抓取进度 {completed}/{total}（#{akey}）")
                return res

        results = await asyncio.gather(
            *[_one(a) for a in author_list],
            return_exceptions=True,
        )

    for r in results:
        if isinstance(r, BaseException) and not isinstance(r, Exception):
            raise r

    titles: list[str] = []
    failed_ids: list[int] = []
    failed_authors = 0
    for akey, r in zip(author_list, results, strict=True):
        if isinstance(r, TaskResult):
            titles.extend(r.new_novel_titles)
            failed_ids.extend(r.failed_ids)
        else:
            failed_authors += 1
            logger.error(f"扇出 author_fetch 失败: 作者 #{akey}: {r!r}")
    if stats is not None:
        stats["attempted"] = stats.get("attempted", 0) + total
        stats["failed_authors"] = stats.get("failed_authors", 0) + failed_authors
    return titles, failed_ids


def _fan_out_result(
    prefix: str,
    titles: list[str],
    failed_ids: list[int],
    *,
    failed_authors: int = 0,
    attempted_authors: int = 0,
) -> TaskResult:
    unique_failed = list(dict.fromkeys(failed_ids))
    if attempted_authors > 0 and failed_authors == attempted_authors and not titles:
        raise RuntimeError(f"{prefix}: 全部 {failed_authors} 位作者抓取失败")
    summary = f"{prefix}: 新增 {len(titles)} 本小说"
    if unique_failed:
        summary += f"，失败 {len(unique_failed)} 本"
    if failed_authors:
        summary += f"，失败作者 {failed_authors} 位"
    return TaskResult(
        summary=summary,
        new_novel_titles=titles,
        failed_ids=unique_failed,
    )


async def fetch_ranking_novels(
    *,
    mode: str = "day_r18",
    days: int = 3,
    force: bool = False,
    client: PixivClient | None,
    file_storage: Any,
    image_downloader: Any,
    child_uow_factory: Callable[[], SqlUnitOfWork],
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Fetch novel rankings over the last *days* days."""
    _ensure_pixiv_enabled(source_service)
    if client is None:
        raise RuntimeError("PixivClient is not configured")
    titles: list[str] = []
    failed_ids: list[int] = []
    seen_authors: set[str] = set()
    fan_out_stats: dict[str, int] = {"attempted": 0, "failed_authors": 0}
    for delta in range(1, days + 1):
        if on_progress is not None:
            await on_progress(f"排行榜 ({mode})：第 {delta}/{days} 天…")
        target = datetime.now().astimezone() - timedelta(days=delta)
        resp = await client.novel_ranking(
            mode=mode,
            date=target,
            fetch_all=True,
        )
        novels = safe_get(resp, "novels", [])
        if not novels:
            continue
        t, f = await fan_out_author_fetch(
            novels,
            force=force,
            client=client,
            file_storage=file_storage,
            image_downloader=image_downloader,
            child_uow_factory=child_uow_factory,
            seen_authors=seen_authors,
            source_service=source_service,
            on_progress=on_progress,
            stats=fan_out_stats,
        )
        titles.extend(t)
        failed_ids.extend(f)

    return _fan_out_result(
        f"排行榜 ({mode})",
        titles,
        failed_ids,
        failed_authors=fan_out_stats["failed_authors"],
        attempted_authors=fan_out_stats["attempted"],
    )


async def fetch_search_novels(
    *,
    keyword: str = "R-18",
    months: int = 1,
    minlike: int = 500,
    force: bool = False,
    client: PixivClient | None,
    file_storage: Any,
    image_downloader: Any,
    child_uow_factory: Callable[[], SqlUnitOfWork],
    source_service: Any | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> TaskResult:
    """Search novels by keyword over a time range and fan out author catalogues."""
    _ensure_pixiv_enabled(source_service)
    if client is None:
        raise RuntimeError("PixivClient is not configured")
    end = datetime.now().astimezone() - timedelta(days=1)
    end_date = datetime(end.year, end.month, end.day)

    ranges = list(month_ranges(end_date, months))
    all_titles: list[str] = []
    failed_ids: list[int] = []
    seen_authors: set[str] = set()
    fan_out_stats: dict[str, int] = {"attempted": 0, "failed_authors": 0}
    async with client.account_rule(need_premium=True):
        for idx, (start_date, slice_end) in enumerate(ranges, start=1):
            if on_progress is not None:
                await on_progress(
                    f"搜索 ({keyword})：第 {idx}/{len(ranges)} 段 ({start_date.date()} ~ {slice_end.date()})…"
                )
            logger.info(f"Searching {start_date.date()} ~ {slice_end.date()}")
            resp = await client.search_novel(
                keyword,
                "keyword",
                "popular_desc",
                start_date=start_date,
                end_date=slice_end,
                fetch_minlike=minlike,
            )
            novels = safe_get(resp, "novels", [])
            if not novels:
                continue
            t, f = await fan_out_author_fetch(
                novels,
                force=force,
                client=client,
                file_storage=file_storage,
                image_downloader=image_downloader,
                child_uow_factory=child_uow_factory,
                seen_authors=seen_authors,
                source_service=source_service,
                on_progress=on_progress,
                stats=fan_out_stats,
            )
            all_titles.extend(t)
            failed_ids.extend(f)

    return _fan_out_result(
        f"搜索 ({keyword})",
        all_titles,
        failed_ids,
        failed_authors=fan_out_stats["failed_authors"],
        attempted_authors=fan_out_stats["attempted"],
    )


async def retry_failed_novels(
    *,
    ids: list[int] | None = None,
    source: str | None = None,
    limit: int | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    session_factory: Any,
    file_storage: Any,
    image_downloader: Any,
    source_registry: Any | None = None,
    source_service: Any | None = None,
) -> TaskResult:
    """Retry failed downloads from the 「下载失败」 ledger."""
    normalized_source = source.strip() if isinstance(source, str) and source.strip() else None
    failed_row_ids = list(dict.fromkeys(ids or []))
    uow = SqlUnitOfWork(session_factory)
    if failed_row_ids:
        row_tuples: list[tuple[int, str, str, dict[str, Any] | None]] = await read_transaction(
            uow,
            lambda uw: [
                (
                    r.id,
                    r.source,
                    r.source_key,
                    dict(r.extra) if r.extra is not None else None,
                )
                for r in FailedNovelRepository(uw.session).get_by_ids(failed_row_ids)
            ],
        )
        if not row_tuples:
            return TaskResult(summary="重试列表为空", new_novel_titles=[])
    else:
        row_tuples = await read_transaction(
            uow,
            lambda uw: [
                (
                    r.id,
                    r.source,
                    r.source_key,
                    dict(r.extra) if r.extra is not None else None,
                )
                for r in FailedNovelRepository(
                    uw.session,
                    max_retries=resolve_failed_max_retries(uw.session),
                ).get_retryable_rows(
                    source=normalized_source,
                    limit=limit,
                )
            ],
        )
        if not row_tuples:
            return TaskResult(summary="没有可重试的失败记录", new_novel_titles=[])

    registry = _resolve_registry(source_registry, source_service) or build_default_source_registry()

    by_source: dict[str, list[tuple[int, str, dict[str, Any] | None]]] = {}
    for row_id, src, source_key, extra in row_tuples:
        by_source.setdefault(src, []).append((row_id, source_key, extra))

    new_titles: list[str] = []
    failed_ids: list[int] = []
    skipped = 0
    total_attempted = 0
    total_ok = 0

    for src, items in by_source.items():
        if source_service is not None and not source_service.is_enabled(src):
            logger.warning(f"retry_failed_novels: 书源 {src} 已禁用，跳过 {len(items)} 条失败记录")
            skipped += len(items)
            continue
        if not registry.has_capability(src, SourceCapability.RETRY_FAILURE):
            logger.warning(f"retry_failed_novels: 书源 {src} 不支持重试，跳过 {len(items)} 条失败记录")
            skipped += len(items)
            continue

        valid_items = [item for item in items if str(item[1] or "").strip()]
        skipped += len(items) - len(valid_items)
        if not valid_items:
            continue

        adapter = get_source_ingest_adapter(
            src,
            source_registry=registry,
            source_service=source_service,
        )
        src_out = await adapter.retry_failures(
            valid_items,
            session_factory=session_factory,
            file_storage=file_storage,
            image_downloader=image_downloader,
            on_progress=on_progress,
        )
        new_titles.extend(src_out.new_titles)
        failed_ids.extend(src_out.failed_ids)
        attempted = len(valid_items)
        total_attempted += attempted
        total_ok += max(attempted - src_out.failure_count, 0)

    failed_ids = list(dict.fromkeys(failed_ids))
    if skipped and not total_attempted:
        summary = f"重试失败记录: 跳过 {skipped} 条不支持或已禁用来源"
    elif skipped:
        summary = f"重试失败小说: 成功 {total_ok}/{total_attempted}（跳过 {skipped} 条不支持或已禁用来源）"
    else:
        summary = f"重试失败小说: 成功 {total_ok}/{total_attempted}"
    return TaskResult(
        summary=summary,
        new_novel_titles=new_titles,
        failed_ids=failed_ids,
    )


__all__ = [
    "_batch_summary",
    "fan_out_author_fetch",
    "fetch_author_novels",
    "fetch_follow_feed",
    "fetch_ranking_novels",
    "fetch_search_novels",
    "fetch_special_follow_novels",
    "retry_failed_novels",
]
