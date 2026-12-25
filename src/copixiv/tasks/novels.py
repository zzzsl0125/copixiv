"""Background task adapters for novel discovery and author removal (pixiv / fetch lanes)."""

import asyncio
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from copixiv.core.models import SOURCE_PIXIV, TaskResult
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.authors.service import delete_author
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.use_cases.discovery import (
    fetch_author_novels,
    fetch_follow_feed,
    fetch_ranking_novels,
    fetch_search_novels,
    fetch_special_follow_novels,
    retry_failed_novels,
)
from copixiv.features.system.service import resolve_failed_max_retries
from copixiv.sources import resolve_pixiv_client
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register
from copixiv.tasks.schemas import BlankToNoneInt, BlankToNoneStr


class NovelFollowArgs(BaseModel):
    days: int = Field(default=3, ge=1, le=365, description="向前追溯天数")
    force: bool = False


class AuthorFetchArgs(BaseModel):
    author_id: int = Field(gt=0, description="Pixiv 作者 UID（外部编号）")
    auto_follow: bool = Field(default=True, description="库内无该作者时自动在 Pixiv 关注")
    force: bool = False


class AuthorDeleteArgs(BaseModel):
    author_id: int = Field(gt=0, description="库内作者 ID")


_PIXIV_RANKING_MODES: tuple[JsonValue, ...] = (
    {"value": "day_r18", "label": "日榜 R-18 (day_r18)"},
    {"value": "week_r18", "label": "周榜 R-18 (week_r18)"},
    {"value": "day_male_r18", "label": "男性向 R-18 (day_male_r18)"},
    {"value": "day_female_r18", "label": "女性向 R-18 (day_female_r18)"},
    {"value": "day", "label": "日榜 (day)"},
    {"value": "week", "label": "周榜 (week)"},
    {"value": "month", "label": "月榜 (month)"},
    {"value": "day_male", "label": "男性向 (day_male)"},
    {"value": "day_female", "label": "女性向 (day_female)"},
)


class NovelRankingArgs(BaseModel):
    mode: Literal[
        "day_r18",
        "week_r18",
        "day_male_r18",
        "day_female_r18",
        "day",
        "week",
        "month",
        "day_male",
        "day_female",
    ] = Field(
        default="day_r18",
        description="Pixiv 排行榜模式",
        json_schema_extra={"options": list(_PIXIV_RANKING_MODES)},
    )
    days: int = Field(default=3, ge=1, le=365, description="抓取最近多少天的榜单")
    force: bool = False


class NovelSearchArgs(BaseModel):
    keyword: str = Field(default="R-18", min_length=1, description="搜索关键词")
    months: int = Field(default=1, ge=1, le=60, description="向前搜索月数")
    minlike: int = Field(default=500, ge=0, description="最低收藏数")
    force: bool = False


class FailedRetryArgs(BaseModel):
    ids: list[int] = Field(
        default_factory=list,
        description="指定失败记录 ID 列表（留空时自动拉取台账中未达重试上限的记录）",
    )
    source: BlankToNoneStr = Field(
        default=None,
        description="仅重试指定书源（如 pixiv / esj；留空表示全部已启用源；自动拉取模式生效）",
    )
    limit: BlankToNoneInt = Field(
        default=None,
        ge=1,
        description="自动拉取模式下本轮最多重试条数（留空表示不限）",
    )


async def _failed_retry_timeout_sources(
    args: FailedRetryArgs,
    ctx: TaskContext,
) -> tuple[str, ...]:
    failed_ids = list(dict.fromkeys(args.ids or ()))
    if failed_ids:
        if ctx.session_factory is None:
            return ()

        def _read_selected_sources() -> tuple[str, ...]:
            with ctx.session_factory() as session:
                rows = FailedNovelRepository(session).get_by_ids(failed_ids)
                return tuple(dict.fromkeys(r.source for r in rows if r.source))

        return await asyncio.to_thread(_read_selected_sources)

    if args.source:
        return (args.source,)
    if ctx.session_factory is None:
        return ()

    def _read_retryable_sources() -> tuple[str, ...]:
        with ctx.session_factory() as session:
            max_retries = resolve_failed_max_retries(session)
            rows = FailedNovelRepository(session, max_retries=max_retries).get_retryable_rows(
                limit=args.limit,
            )
            return tuple(dict.fromkeys(r.source for r in rows if r.source))

    return await asyncio.to_thread(_read_retryable_sources)


async def _special_follow_timeout_sources(
    _args: object,
    ctx: TaskContext,
) -> tuple[str, ...]:
    if ctx.session_factory is None:
        return ()

    def _read_follow_sources() -> tuple[str, ...]:
        with ctx.session_factory() as session:
            grouped = SQLAlchemyAuthorRepository(session).get_special_follow_authors_by_source()
            return tuple(dict.fromkeys(grouped.keys()))

    return await asyncio.to_thread(_read_follow_sources)


@register(
    "novel_follow",
    description="抓取指定pixiv账号中关注的作者的新作",
    args=NovelFollowArgs,
    lane="pixiv",
    source=SOURCE_PIXIV,
)
async def novel_follow(args: NovelFollowArgs, ctx: TaskContext) -> TaskResult:
    """Fetch new novels from followed users."""
    return await fetch_follow_feed(
        days=args.days,
        force=args.force,
        session_factory=ctx.session_factory,
        client=resolve_pixiv_client(ctx.source_registry, ctx.source_service),
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "author_fetch",
    description="抓取指定作者的全部作品",
    args=AuthorFetchArgs,
    lane="pixiv",
    source=SOURCE_PIXIV,
)
async def author_fetch(args: AuthorFetchArgs, ctx: TaskContext) -> TaskResult:
    """Fetch all novels by an author."""
    return await fetch_author_novels(
        str(args.author_id),
        force=args.force,
        auto_follow=args.auto_follow,
        uow=ctx.require_uow(),
        client=resolve_pixiv_client(ctx.source_registry, ctx.source_service),
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "author_delete",
    description="删除指定作者及其全部小说",
    args=AuthorDeleteArgs,
    lane="fetch",
)
async def author_delete(args: AuthorDeleteArgs, ctx: TaskContext) -> TaskResult:
    """Delete an author and all their novels."""
    return await delete_author(
        args.author_id,
        uow=ctx.require_uow(),
        file_storage=ctx.require_file_storage(),
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
    )


@register(
    "author_special_follow",
    description="抓取特别关注的作者的新作（支持 Pixiv 与 ESJZone）",
    lane="fetch",
    timeout_sources=_special_follow_timeout_sources,
)
async def author_special_follow(ctx: TaskContext) -> TaskResult:
    """Check for new novels from specially-followed authors."""
    return await fetch_special_follow_novels(
        uow=ctx.require_uow(),
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "novel_ranking",
    description="逐日抓取指定日期范围的日排行榜",
    args=NovelRankingArgs,
    lane="pixiv",
    source=SOURCE_PIXIV,
)
async def novel_ranking(args: NovelRankingArgs, ctx: TaskContext) -> TaskResult:
    """Fetch novel rankings."""
    return await fetch_ranking_novels(
        mode=args.mode,
        days=args.days,
        force=args.force,
        client=resolve_pixiv_client(ctx.source_registry, ctx.source_service),
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        child_uow_factory=ctx.child_uow,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "novel_search",
    description="搜索指定关键词与时间范围的小说",
    args=NovelSearchArgs,
    lane="pixiv",
    source=SOURCE_PIXIV,
)
async def novel_search(args: NovelSearchArgs, ctx: TaskContext) -> TaskResult:
    """Search novels by keyword over a time range."""
    return await fetch_search_novels(
        keyword=args.keyword,
        months=args.months,
        minlike=args.minlike,
        force=args.force,
        client=resolve_pixiv_client(ctx.source_registry, ctx.source_service),
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        child_uow_factory=ctx.child_uow,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "failed_retry",
    description="重试「下载失败」清单中的小说（留空可定时自动重试）",
    args=FailedRetryArgs,
    lane="fetch",
    timeout_sources=_failed_retry_timeout_sources,
)
async def failed_retry(args: FailedRetryArgs, ctx: TaskContext) -> TaskResult:
    """Manually or automatically retry failed downloads from the 「下载失败」 ledger."""
    return await retry_failed_novels(
        ids=args.ids or None,
        source=args.source,
        limit=args.limit,
        on_progress=ctx.report_progress,
        session_factory=ctx.session_factory,
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
    )
