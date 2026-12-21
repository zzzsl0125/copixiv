"""Series API endpoints: Combobox search, explicit local create, explicit Pixiv import."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from copixiv.core.draft import safe_get
from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.models import SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.db.tx import read_transaction, run_write_transaction, run_write_transaction_sync
from copixiv.deps import PixivClientDep, SourceServiceDep, UowDep
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.series.service import lookup_series_profile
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


class SeriesLookupResponse(BaseModel):
    """Series ID preview (``GET /api/novels/series/{series_id}``)."""

    series_id: int
    series_name: str | None = None
    source: Literal["local", "pixiv", "unknown"] = "unknown"
    novel_count: int = 0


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
            f"name:{name}",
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
    client: PixivClientDep,
    source_service: SourceServiceDep,
):
    """Explicitly import a Pixiv series by Pixiv series ID into the local ``series`` table."""
    sid = int(body.pixiv_series_id)
    source_key = str(sid)

    if not source_service.is_enabled(SOURCE_PIXIV):
        raise ValidationError("Pixiv 书源未启用，无法导入 Pixiv 系列")

    try:
        resp = await client.novel_series(sid, fetch_all=False)
    except Exception as exc:
        raise ValidationError(f"无法从 Pixiv 拉取系列 {sid}: {exc}") from exc

    detail = safe_get(resp, "novel_series_detail") if resp else None
    raw_title = safe_get(detail, "title") if detail else None
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    if not title:
        raise NotFoundError(f"Pixiv 系列 {sid} 不存在或已失效")

    user = safe_get(detail, "user") if detail else None
    raw_uid = safe_get(user, "id") if user else None
    raw_uname = safe_get(user, "name") if user else None

    def _persist(tx):
        resolver = EntityResolver(tx.session)
        author_id: int | None = None
        if raw_uid is not None:
            uname = raw_uname.strip() if isinstance(raw_uname, str) and raw_uname.strip() else None
            author_id = resolver.resolve_author(SOURCE_PIXIV, str(raw_uid), name=uname)
        series_id = resolver.resolve_series(SOURCE_PIXIV, source_key, name=title, author_id=author_id)
        item = SQLAlchemySeriesRepository(tx.session).get_search_item(series_id)
        assert item is not None
        return item

    return SeriesSearchItem(**await run_write_transaction(uow, _persist))


@router.get("/{series_id}", response_model=SeriesLookupResponse)
async def lookup_series(
    series_id: int,
    uow: UowDep,
    client: PixivClientDep,
    source_service: SourceServiceDep,
):
    """Series ID preview (read-only)."""
    active_client = client if source_service.is_enabled(SOURCE_PIXIV) else None
    profile = await lookup_series_profile(series_id, uow=uow, client=active_client)
    novel_count = await read_transaction(
        uow,
        lambda tx: SQLAlchemySeriesRepository(tx.session).count_novels_by_series(series_id),
    )
    return SeriesLookupResponse(
        series_id=profile.series_id,
        series_name=profile.series_name or None,
        source=profile.source,
        novel_count=novel_count,
    )
