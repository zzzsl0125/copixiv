"""Background task adapter for cross-source book/chapter fetch by URL or ID ref."""

from __future__ import annotations

import asyncio

from pydantic import BaseModel, Field, JsonValue, field_validator

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_PIXIV, TaskResult
from copixiv.core.sources import ParsedSourceRef, SourceCapability
from copixiv.features.novels.ingest import BookChapterIngestor, BookIngestOutcome, ingest
from copixiv.features.novels.use_cases.esj_discovery import (
    fetch_esj_author_books,
    fetch_esj_ranking,
    fetch_esj_search,
    update_esj_library_books,
)
from copixiv.features.novels.use_cases.series_actions import ingest_pixiv_series
from copixiv.log import logger
from copixiv.sources.esj.client import EsjChallengeError
from copixiv.sources.local import LocalSourcePlugin
from copixiv.sources.pixiv import PixivSourcePlugin
from copixiv.sources.registry import SourceRegistry
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register


class SourceFetchArgs(BaseModel):
    """Arguments for the ``source_fetch`` background task."""

    source: str | None = None
    refs: list[str] = Field(default_factory=list)
    force: bool | None = Field(
        default=None,
        description="是否强制重抓：留空自动判断（单篇/单章强制重抓，整本/系列增量补新章）；true 全部强制重抓；false 全部增量跳过已有",
    )


def _resolve_registry(ctx: TaskContext) -> SourceRegistry:
    if ctx.source_service is not None and getattr(ctx.source_service, "registry", None) is not None:
        return ctx.source_service.registry
    if ctx.source_registry is not None:
        return ctx.source_registry
    return SourceRegistry([PixivSourcePlugin(), LocalSourcePlugin()])


def _validate_source(
    source: str,
    registry: SourceRegistry,
    ctx: TaskContext,
) -> None:
    if ctx.source_service is not None:
        plugin = ctx.source_service.require_enabled(source)
        if not plugin.manifest.has_capability(SourceCapability.FETCH_BY_REF):
            raise ValidationError(f"书源 {plugin.manifest.display_name} 不支持按引用抓取")
        return
    if not registry.has_capability(source, SourceCapability.FETCH_BY_REF):
        raise ValidationError(f"书源 {source} 未注册或不支持按引用抓取")


def _format_summary(
    *,
    new_count: int,
    refreshed_count: int,
    skipped_existing: int,
    skipped_external: int,
    failed_count: int,
    invalid_count: int,
) -> str:
    parts = [f"新增 {new_count} 本小说"]
    if refreshed_count:
        parts.append(f"更新 {refreshed_count} 本")
    if skipped_existing:
        parts.append(f"跳过已有 {skipped_existing} 章")
    if skipped_external:
        parts.append(f"跳过外链 {skipped_external} 条")
    if failed_count:
        parts.append(f"失败 {failed_count} 条")
    if invalid_count:
        parts.append(f"无效引用 {invalid_count} 条")
    return "按引用抓取: " + "，".join(parts)


def _source_fetch_timeout_sources(args: SourceFetchArgs, ctx: TaskContext) -> tuple[str, ...]:
    raw_refs = [r.strip() for r in args.refs if isinstance(r, str) and r.strip()]
    registry = _resolve_registry(ctx)
    sources: list[str] = []
    for raw in raw_refs:
        parsed = registry.parse_ref(raw, preferred_source=args.source)
        if parsed is not None and parsed.source not in sources:
            sources.append(parsed.source)
    if not sources and args.source and registry.get(args.source) is not None:
        sources.append(args.source)
    return tuple(sources)


@register(
    "source_fetch",
    description="从指定或自动识别的书源抓取书本/系列/章节",
    args=SourceFetchArgs,
    lane="fetch",
    timeout_sources=_source_fetch_timeout_sources,
)
async def source_fetch(args: SourceFetchArgs, ctx: TaskContext) -> TaskResult:
    """Parse refs across sources and fetch books/chapters via the matching ingestor."""
    raw_refs = [r.strip() for r in args.refs if isinstance(r, str) and r.strip()]
    if not raw_refs:
        return TaskResult(summary="按引用抓取: 未提供任何有效引用")

    registry = _resolve_registry(ctx)
    invalid_refs: list[str] = []
    parsed_refs: list[ParsedSourceRef] = []
    seen_refs: set[tuple[str, str, str, str | None]] = set()

    for raw in raw_refs:
        parsed = registry.parse_ref(raw, preferred_source=args.source)
        if parsed is None:
            logger.warning(f"source_fetch: 无法解析引用 {raw!r}")
            invalid_refs.append(raw)
            continue
        key = (parsed.source, parsed.kind, parsed.series_key, parsed.chapter_key)
        if key not in seen_refs:
            seen_refs.add(key)
            parsed_refs.append(parsed)

    for src in dict.fromkeys(p.source for p in parsed_refs):
        _validate_source(src, registry, ctx)

    if not parsed_refs:
        return TaskResult(
            summary=f"按引用抓取: 全部 {len(invalid_refs)} 条引用无法识别",
        )

    pixiv_novel_ids: list[int] = []
    pixiv_series_ids: list[int] = []
    external_refs: list[ParsedSourceRef] = []
    for parsed in parsed_refs:
        if parsed.source == SOURCE_PIXIV:
            is_series = parsed.kind == "book"
            raw_id = parsed.series_key if is_series else (parsed.chapter_key or parsed.series_key)
            try:
                nid = int(raw_id)
            except (TypeError, ValueError):
                invalid_refs.append(parsed.normalized_ref or raw_id)
                continue
            if nid > 0:
                if is_series:
                    pixiv_series_ids.append(nid)
                else:
                    pixiv_novel_ids.append(nid)
            else:
                invalid_refs.append(parsed.normalized_ref or raw_id)
        else:
            external_refs.append(parsed)

    new_novel_titles: list[str] = []
    failed_ids: list[int] = []
    new_count = 0
    fetched_count = 0
    failed_count = 0
    skipped_external = 0
    skipped_existing = 0

    book_force = args.force is True
    single_force = True if args.force is None else args.force

    if pixiv_novel_ids:
        pixiv_novel_ids = list(dict.fromkeys(pixiv_novel_ids))
        pixiv_out = await ingest(
            ids=pixiv_novel_ids,
            force=single_force,
            session_factory=ctx.session_factory,
            client=ctx.client,
            file_storage=ctx.file_storage,
            image_downloader=ctx.image_downloader,
        )
        new_novel_titles.extend(pixiv_out.new_titles)
        failed_ids.extend(pixiv_out.failed_ids)
        new_count += pixiv_out.new_count
        fetched_count += len(pixiv_out.titles)
        failed_count += len(pixiv_out.failed_ids)

    if pixiv_series_ids:
        for sid in list(dict.fromkeys(pixiv_series_ids)):
            await ctx.report_progress(f"抓取 Pixiv 系列 #{sid}…")
            try:
                series_res = await ingest_pixiv_series(
                    sid,
                    force=book_force,
                    session_factory=ctx.session_factory,
                    client=ctx.client,
                    file_storage=ctx.file_storage,
                    image_downloader=ctx.image_downloader,
                )
            except (asyncio.CancelledError, ValidationError):
                raise
            except Exception as exc:
                logger.warning(f"source_fetch: 抓取 Pixiv 系列 #{sid} 失败: {exc}")
                failed_count += 1
                continue

            if series_res is None:
                logger.warning(f"source_fetch: Pixiv 系列 #{sid} 不存在或没有章节")
                failed_count += 1
                continue

            series_out, total_in_series = series_res
            new_novel_titles.extend(series_out.new_titles)
            failed_ids.extend(series_out.failed_ids)
            new_count += series_out.new_count
            fetched_count += len(series_out.titles)
            failed_count += len(series_out.failed_ids)
            if not book_force:
                skipped_existing += max(
                    total_in_series - len(series_out.titles) - len(series_out.failed_ids),
                    0,
                )

    if external_refs:
        ingestor = BookChapterIngestor(
            session_factory=ctx.session_factory,
            file_storage=ctx.file_storage,
            image_downloader=ctx.image_downloader,
            source_registry=registry,
            source_service=ctx.source_service,
        )
        for parsed in external_refs:
            try:
                if parsed.kind == "book":
                    ext_out = await ingestor.ingest_book(
                        parsed.source,
                        parsed.series_key,
                        force=book_force,
                        on_progress=ctx.report_progress,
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
            except (EsjChallengeError, ValidationError):
                raise
            except Exception as exc:
                logger.warning(f"source_fetch: 抓取 {parsed.normalized_ref or parsed.series_key} 失败: {exc}")
                failed_count += 1
                continue

            new_novel_titles.extend(ext_out.new_titles)
            failed_ids.extend(ext_out.failed_ids)
            new_count += ext_out.new_count
            fetched_count += len(ext_out.titles)
            if isinstance(ext_out, BookIngestOutcome):
                failed_count += ext_out.failure_count
                skipped_external += ext_out.skipped_external
                skipped_existing += ext_out.skipped_existing
            else:
                failed_count += len(ext_out.failed_ids)

    refreshed_count = max(fetched_count - new_count, 0)
    summary = _format_summary(
        new_count=new_count,
        refreshed_count=refreshed_count,
        skipped_existing=skipped_existing,
        skipped_external=skipped_external,
        failed_count=failed_count,
        invalid_count=len(invalid_refs),
    )
    return TaskResult(
        summary=summary,
        new_novel_titles=new_novel_titles,
        failed_ids=list(dict.fromkeys(failed_ids)),
    )


_ESJ_CATEGORY_OPTIONS: tuple[JsonValue, ...] = (
    {"value": 0, "label": "全部 (0)"},
    {"value": 1, "label": "日轻 (1)"},
    {"value": 2, "label": "原创 (2)"},
    {"value": 3, "label": "韩轻 (3)"},
)

_ESJ_SORT_OPTIONS: tuple[JsonValue, ...] = (
    {"value": 7, "label": "最多收藏 (7)"},
    {"value": 1, "label": "最新更新 (1)"},
    {"value": 8, "label": "最多字数 (8)"},
    {"value": 3, "label": "最高评分 (3)"},
    {"value": 4, "label": "最多观看 (4)"},
    {"value": 5, "label": "最多文章 (5)"},
    {"value": 6, "label": "最多讨论 (6)"},
    {"value": 2, "label": "最新上架 (2)"},
)


class EsjRankingArgs(BaseModel):
    """Arguments for the ``esj_ranking`` background task."""

    category: int = Field(
        default=2,
        ge=0,
        le=3,
        description="ESJ 分类",
        json_schema_extra={"options": list(_ESJ_CATEGORY_OPTIONS)},
    )
    sort: int = Field(
        default=7,
        ge=1,
        le=8,
        description="排序方式（推荐最多收藏）",
        json_schema_extra={"options": list(_ESJ_SORT_OPTIONS)},
    )
    pages: int = Field(default=2, ge=1, le=20, description="最多抓取列表页数（每页 40 本）")
    min_like: int = Field(default=0, ge=0, description="最低收藏筛选阈值（sort=7 时低于此值提前停止翻页）")
    min_words: int = Field(default=0, ge=0, description="最低字数筛选阈值")
    r18_only: bool = Field(default=False, description="是否仅筛选 18+ 书籍")
    expand_authors: bool = Field(
        default=True,
        description="是否以达标书籍的作者为单位抓取其全部作品",
    )
    max_books: int = Field(default=30, ge=1, le=200, description="单次任务最多抓取书籍本数上限")
    force: bool = Field(default=False, description="是否强制重抓已存在章节并忽略作者冷却期")


class EsjSearchArgs(BaseModel):
    """Arguments for the ``esj_search`` background task."""

    query: str = Field(..., min_length=1, description="ESJ 搜索标签或关键词")
    category: int = Field(
        default=0,
        ge=0,
        le=3,
        description="ESJ 分类",
        json_schema_extra={"options": list(_ESJ_CATEGORY_OPTIONS)},
    )
    sort: int = Field(
        default=7,
        ge=1,
        le=8,
        description="排序方式（推荐最多收藏 / 最新更新）",
        json_schema_extra={"options": list(_ESJ_SORT_OPTIONS)},
    )
    pages: int = Field(default=2, ge=1, le=20, description="最多抓取结果页数（每页 40 本）")
    min_like: int = Field(default=0, ge=0, description="最低收藏筛选阈值")
    min_words: int = Field(default=0, ge=0, description="最低字数筛选阈值")
    r18_only: bool = Field(default=False, description="是否仅筛选 18+ 书籍")
    expand_authors: bool = Field(
        default=True,
        description="是否以达标书籍的作者为单位抓取其全部作品",
    )
    max_books: int = Field(default=30, ge=1, le=200, description="单次任务最多抓取书籍本数上限")
    force: bool = Field(default=False, description="是否强制重抓已存在章节并忽略作者冷却期")


class EsjAuthorFetchArgs(BaseModel):
    """Arguments for the ``esj_author_fetch`` background task."""

    author: str = Field(..., min_length=1, description="ESJ 作者名称或站内作者 ID")
    max_pages: int = Field(default=5, ge=1, le=20, description="最多检索作者标签页数")
    force: bool = Field(default=False, description="是否强制重抓并忽略作者冷却期")


class EsjBookUpdateArgs(BaseModel):
    """Arguments for the ``esj_book_update`` background task."""

    only_favourites: bool = Field(default=False, description="是否仅检查含已收藏章节的 ESJ 书籍")
    limit: int | None = Field(default=None, ge=1, le=500, description="单轮最多检查书籍数（留空不限）")
    force: bool = Field(default=False, description="是否强制重抓已存在章节（默认仅增量补全）")

    @field_validator("limit", mode="before")
    @classmethod
    def _blank_limit_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@register(
    "esj_ranking",
    description="浏览 ESJZone 分类排行，筛选高赞/长篇作品并展开作者全集入库",
    args=EsjRankingArgs,
    lane="fetch",
    source=SOURCE_ESJ,
)
async def esj_ranking(args: EsjRankingArgs, ctx: TaskContext) -> TaskResult:
    """Discover high-signal ESJZone books via ranking lists and expand authors."""
    return await fetch_esj_ranking(
        category=args.category,
        sort=args.sort,
        pages=args.pages,
        min_like=args.min_like,
        min_words=args.min_words,
        r18_only=args.r18_only,
        expand_authors=args.expand_authors,
        max_books=args.max_books,
        force=args.force,
        session_factory=ctx.session_factory,
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "esj_search",
    description="按 ESJZone 标签/关键词搜索高赞作品，并展开达标作者全部作品",
    args=EsjSearchArgs,
    lane="fetch",
    source=SOURCE_ESJ,
)
async def esj_search(args: EsjSearchArgs, ctx: TaskContext) -> TaskResult:
    """Search ESJZone tags/keywords and expand qualifying authors."""
    return await fetch_esj_search(
        query=args.query,
        category=args.category,
        sort=args.sort,
        pages=args.pages,
        min_like=args.min_like,
        min_words=args.min_words,
        r18_only=args.r18_only,
        expand_authors=args.expand_authors,
        max_books=args.max_books,
        force=args.force,
        session_factory=ctx.session_factory,
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "esj_author_fetch",
    description="按作者名称或 ID 抓取该作者在 ESJZone 的全部书籍",
    args=EsjAuthorFetchArgs,
    lane="fetch",
    source=SOURCE_ESJ,
)
async def esj_author_fetch(args: EsjAuthorFetchArgs, ctx: TaskContext) -> TaskResult:
    """Fetch all ESJZone books written by one author."""
    return await fetch_esj_author_books(
        author=args.author,
        max_pages=args.max_pages,
        force=args.force,
        session_factory=ctx.session_factory,
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


@register(
    "esj_book_update",
    description="增量检查书库内已入库 ESJ 书籍的新章节并补全入库",
    args=EsjBookUpdateArgs,
    lane="fetch",
    source=SOURCE_ESJ,
)
async def esj_book_update(args: EsjBookUpdateArgs, ctx: TaskContext) -> TaskResult:
    """Check existing library ESJ books for newly published chapters."""
    return await update_esj_library_books(
        only_favourites=args.only_favourites,
        limit=args.limit,
        force=args.force,
        session_factory=ctx.session_factory,
        file_storage=ctx.file_storage,
        image_downloader=ctx.image_downloader,
        source_registry=ctx.source_registry,
        source_service=ctx.source_service,
        on_progress=ctx.report_progress,
    )


__all__ = [
    "EsjAuthorFetchArgs",
    "EsjBookUpdateArgs",
    "EsjRankingArgs",
    "EsjSearchArgs",
    "SourceFetchArgs",
    "esj_author_fetch",
    "esj_book_update",
    "esj_ranking",
    "esj_search",
    "source_fetch",
]
