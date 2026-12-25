"""Series API endpoints: Combobox search, explicit local create, explicit Pixiv import."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.models import SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.sources import EntityLookupSource, SourceCapability, local_name_key
from copixiv.db.tx import run_write_transaction, run_write_transaction_sync
from copixiv.deps import SourceRegistryDep, SourceServiceDep, UowDep
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.sources.entity_resolver import EntityResolver


class SeriesSearchItem(BaseModel):
    """Series search result item (``GET /api/novels/series/search``)."""

    series_id: int
    series_name: str | None = None
    source: str
    source_key: str = ""
    author_id: int | None = None
    novel_count: int = 0


class SeriesCreateRequest(BaseModel):
    """Create a local series explicitly (``POST /api/novels/series``)."""

    model_config = ConfigDict(extra="forbid")

    series_name: str = Field(min_length=1, max_length=300)
    author_id: int | None = None


class SeriesImportPixivRequest(BaseModel):
    """Explicitly import a Pixiv series by Pixiv series ID (``POST /api/novels/series/import-pixiv``)."""

    model_config = ConfigDict(extra="forbid")

    pixiv_series_id: int = Field(gt=0)


router = APIRouter()


@router.get("/search", response_model=list[SeriesSearchItem])
def search_series(
    uow: UowDep,
    q: str = "",
    source: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """Search known series by exact ID, ``source_key``, or name substring."""
    with uow.begin(read_only=True):
        rows = SQLAlchemySeriesRepository(uow.session).search_series(
            q,
            source=source,
            limit=limit,
        )
    return [SeriesSearchItem(**row) for row in rows]


@router.post("", response_model=SeriesSearchItem, status_code=201)
def create_local_series(body: SeriesCreateRequest, uow: UowDep):
    """Explicitly create (or reuse) a local series by title."""
    name = body.series_name.strip()
    if not name:
        raise ValidationError("系列名称不能为空")

    def _create(tx):
        if (
            body.author_id is not None
            and SQLAlchemyAuthorRepository(tx.session).get_by_id(int(body.author_id)) is None
        ):
            raise ValidationError("指定的作者不存在")
        resolver = EntityResolver(tx.session)
        series_id = resolver.resolve_series(
            SOURCE_LOCAL,
            local_name_key(name),
            name=name,
            author_id=body.author_id,
        )
        item = SQLAlchemySeriesRepository(tx.session).get_search_item(series_id)
        assert item is not None
        return item

    return SeriesSearchItem(**run_write_transaction_sync(uow, _create))


@router.post("/import-pixiv", response_model=SeriesSearchItem)
async def import_pixiv_series(
    body: SeriesImportPixivRequest,
    uow: UowDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Explicitly import a Pixiv series by Pixiv series ID into the local ``series`` table."""
    sid = int(body.pixiv_series_id)
    source_key = str(sid)

    if not source_service.is_enabled(SOURCE_PIXIV):
        raise ValidationError("Pixiv 书源未启用，无法导入 Pixiv 系列")

    plugin = source_service.registry.get(SOURCE_PIXIV) or source_registry.get(SOURCE_PIXIV)
    if (
        plugin is None
        or not plugin.manifest.has_capability(SourceCapability.LOOKUP_ENTITY)
        or not isinstance(plugin, EntityLookupSource)
    ):
        raise ValidationError("Pixiv 书源未注册或不支持系列查询，无法导入 Pixiv 系列")

    try:
        looked_up = await plugin.lookup_series(source_key)
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"无法从 Pixiv 拉取系列 {sid}: {exc}") from exc

    if looked_up is None:
        raise NotFoundError(f"Pixiv 系列 {sid} 不存在或已失效")

    title, raw_uid, uname = looked_up

    def _persist(tx):
        resolver = EntityResolver(tx.session)
        author_id: int | None = None
        if raw_uid is not None:
            author_id = resolver.resolve_author(SOURCE_PIXIV, raw_uid, name=uname)
        series_id = resolver.resolve_series(SOURCE_PIXIV, source_key, name=title, author_id=author_id)
        item = SQLAlchemySeriesRepository(tx.session).get_search_item(series_id)
        assert item is not None
        return item

    return SeriesSearchItem(**await run_write_transaction(uow, _persist))
