"""Background task adapter for cross-source book/chapter fetch by URL or ID ref."""

from __future__ import annotations

from pydantic import BaseModel, Field

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, TaskResult
from copixiv.core.sources import ParsedSourceRef, SourceCapability
from copixiv.features.novels.ingest.source_actions import get_source_ingest_adapter
from copixiv.features.novels.use_cases.esj_discovery import (
    fetch_esj_author_books,
    fetch_esj_ranking,
    fetch_esj_search,
    update_esj_library_books,
)
from copixiv.log import logger
from copixiv.sources import SourceRegistry, build_default_source_registry
from copixiv.sources.esj.client import ESJ_CATEGORY_OPTIONS, ESJ_SORT_OPTIONS
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register
from copixiv.tasks.schemas import BlankToNoneInt, BlankToNoneStr


class SourceFetchArgs(BaseModel):
    """Arguments for the ``source_fetch`` background task."""

    source: BlankToNoneStr = None
    refs: list[str] = Field(default_factory=list)
    force: bool | None = Field(
        default=None,
        description="是否强制重抓：留空自动判断（单篇/单章强制重抓，整本/系列增量补新章）；true 全部强制重抓；false 全部增量跳过已有",
    )


def _resolve_registry(ctx: TaskContext) -> SourceRegistry:
    registry = ctx.get_source_registry()
    if registry is not None:
        return registry
    return build_default_source_registry()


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

    refs_by_source: dict[str, list[ParsedSourceRef]] = {}
    for parsed in parsed_refs:
        refs_by_source.setdefault(parsed.source, []).append(parsed)

    new_novel_titles: list[str] = []
    failed_ids: list[int] = []
    new_count = 0
    fetched_count = 0
    failed_count = 0
    skipped_external = 0
    skipped_existing = 0

    book_force = args.force is True
    single_force = True if args.force is None else args.force

    for src, src_refs in refs_by_source.items():
        adapter = get_source_ingest_adapter(
            src,
            source_registry=registry,
            source_service=ctx.source_service,
        )
        src_out = await adapter.fetch_refs(
            src_refs,
            book_force=book_force,
            single_force=single_force,
            session_factory=ctx.session_factory,
            file_storage=ctx.file_storage,
            image_downloader=ctx.image_downloader,
            on_progress=ctx.report_progress,
        )
        new_novel_titles.extend(src_out.new_titles)
        failed_ids.extend(src_out.failed_ids)
        new_count += src_out.new_count
        fetched_count += len(src_out.titles)
        failed_count += src_out.failure_count
        skipped_external += src_out.skipped_external
        skipped_existing += src_out.skipped_existing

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


class EsjDiscoveryArgsBase(BaseModel):
    """Shared filter and expansion arguments for ESJZone discovery tasks."""

    category: int = Field(
        default=2,
        ge=0,
        le=3,
        description="ESJ 分类",
        json_schema_extra={"options": list(ESJ_CATEGORY_OPTIONS)},
    )
    sort: int = Field(
        default=7,
        ge=1,
        le=8,
        description="排序方式（推荐最多收藏 / 最新更新）",
        json_schema_extra={"options": list(ESJ_SORT_OPTIONS)},
    )
    pages: int = Field(default=2, ge=1, le=20, description="最多抓取列表页数（每页 40 本）")
    min_like: int = Field(default=0, ge=0, description="最低收藏筛选阈值")
    min_words: int = Field(default=0, ge=0, description="最低字数筛选阈值")
    r18_only: bool = Field(default=False, description="是否仅筛选 18+ 书籍")
    expand_authors: bool = Field(
        default=True,
        description="是否以达标书籍的作者为单位抓取其全部作品",
    )
    max_books: int = Field(default=30, ge=1, le=200, description="单次任务最多抓取书籍本数上限")
    force: bool = Field(default=False, description="是否强制重抓已存在章节并忽略作者冷却期")


class _EsjQueryArg(BaseModel):
    query: str = Field(..., min_length=1, description="ESJ 搜索标签或关键词")


class EsjRankingArgs(EsjDiscoveryArgsBase):
    """Arguments for the ``esj_ranking`` background task."""

    sort: int = Field(
        default=7,
        ge=1,
        le=8,
        description="排序方式（推荐最多收藏）",
        json_schema_extra={"options": list(ESJ_SORT_OPTIONS)},
    )
    pages: BlankToNoneInt = Field(  # type: ignore[assignment]
        default=None,
        ge=1,
        description="最多翻阅列表页数（每页 40 本；留空不限，凑满 max_books、触达阈值或榜尾即停）",
    )
    min_like: int = Field(
        default=0,
        ge=0,
        description="最低收藏筛选阈值（sort=7 时低于此值提前停止翻页）",
    )
    skip_existing: bool = Field(
        default=True,
        description="是否跳过本地书库中已入库的书籍（不占 max_books 配额；开启 force 时不跳过）",
    )


class EsjSearchArgs(EsjDiscoveryArgsBase, _EsjQueryArg):
    """Arguments for the ``esj_search`` background task."""

    category: int = Field(
        default=0,
        ge=0,
        le=3,
        description="ESJ 分类",
        json_schema_extra={"options": list(ESJ_CATEGORY_OPTIONS)},
    )
    pages: int = Field(default=2, ge=1, le=20, description="最多抓取结果页数（每页 40 本）")
    skip_existing: bool = Field(
        default=False,
        description="是否跳过本地书库中已入库的书籍（不占 max_books 配额；开启 force 时不跳过）",
    )


class EsjAuthorFetchArgs(BaseModel):
    """Arguments for the ``esj_author_fetch`` background task."""

    author: str = Field(..., min_length=1, description="ESJ 作者名称或站内作者 ID")
    max_pages: int = Field(default=5, ge=1, le=20, description="最多检索作者标签页数")
    force: bool = Field(default=False, description="是否强制重抓并忽略作者冷却期")


class EsjBookUpdateArgs(BaseModel):
    """Arguments for the ``esj_book_update`` background task."""

    only_favourites: bool = Field(default=False, description="是否仅检查含已收藏章节的 ESJ 书籍")
    limit: BlankToNoneInt = Field(default=None, ge=1, le=500, description="单轮最多检查书籍数（留空不限）")
    force: bool = Field(default=False, description="是否强制重抓已存在章节（默认仅增量补全）")


@register(
    "esj_ranking",
    description="浏览 ESJZone 分类排行，筛选高赞/长篇作品并展开作者全集入库",
    args=EsjRankingArgs,
    lane="esj",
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
        skip_existing=args.skip_existing,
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
    lane="esj",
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
        skip_existing=args.skip_existing,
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
    lane="esj",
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
    lane="esj",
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
