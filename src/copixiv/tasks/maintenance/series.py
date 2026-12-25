"""``fix_series_index`` task adapter (general lane)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from copixiv.core.models import SOURCE_PIXIV, TaskResult
from copixiv.features.series.service import run_series_repair
from copixiv.sources import resolve_pixiv_client
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.registry import register
from copixiv.tasks.schemas import BlankToNoneInt


class FixSeriesIndexArgs(BaseModel):
    """Parameters for ``fix_series_index``."""

    model_config = ConfigDict(extra="ignore")

    max_series: BlankToNoneInt = Field(
        default=200,
        ge=1,
        description="单轮最多检查系列数（留空不限）",
    )


@register(
    "fix_series_index",
    description="修复缺失或错误的小说章节号",
    args=FixSeriesIndexArgs,
    lane="general",
    notify=False,
    source=SOURCE_PIXIV,
)
async def fix_series_index(
    args: FixSeriesIndexArgs,
    ctx: TaskContext,
) -> TaskResult:
    """Repair missing/mismatched ``series_index`` values using Pixiv series rosters."""
    if ctx.source_service is not None:
        ctx.source_service.require_enabled(SOURCE_PIXIV)
    client = resolve_pixiv_client(ctx.source_registry, ctx.source_service)
    if client is None:
        raise RuntimeError("PixivClient is not configured")
    return await run_series_repair(
        uow=ctx.require_uow(),
        client=client,
        max_series=args.max_series,
        on_progress=ctx.report_progress,
    )


__all__ = [
    "FixSeriesIndexArgs",
    "fix_series_index",
]
