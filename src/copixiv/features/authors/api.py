"""Author API endpoints: Combobox search, explicit local create, explicit Pixiv import, follow."""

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
from copixiv.features.sources.entity_resolver import EntityResolver


class AuthorSearchItem(BaseModel):
    """Author search result item (``GET /api/novels/author/search``)."""

    author_id: int
    author_name: str | None = None
    source: str
    source_key: str = ""
    novel_count: int = 0


class AuthorCreateRequest(BaseModel):
    """Create a local author explicitly (``POST /api/novels/author``)."""

    model_config = ConfigDict(extra="forbid")

    author_name: str = Field(min_length=1, max_length=200)


class AuthorImportPixivRequest(BaseModel):
    """Explicitly import a Pixiv author by Pixiv UID (``POST /api/novels/author/import-pixiv``)."""

    model_config = ConfigDict(extra="forbid")

    pixiv_uid: int = Field(gt=0)


router = APIRouter()


@router.get("/search", response_model=list[AuthorSearchItem])
def search_authors(
    uow: UowDep,
    q: str = "",
    source: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    """Search known authors by exact ID, ``source_key``, or name substring."""
    with uow.begin(read_only=True):
        rows = SQLAlchemyAuthorRepository(uow.session).search_authors(
            q,
            source=source,
            limit=limit,
        )
    return [AuthorSearchItem(**row) for row in rows]


@router.post("", response_model=AuthorSearchItem, status_code=201)
def create_local_author(body: AuthorCreateRequest, uow: UowDep):
    """Explicitly create (or reuse) a local author by display name."""
    name = body.author_name.strip()
    if not name:
        raise ValidationError("作者名称不能为空")

    def _create(tx):
        resolver = EntityResolver(tx.session)
        author_id = resolver.resolve_author(SOURCE_LOCAL, local_name_key(name), name=name)
        item = SQLAlchemyAuthorRepository(tx.session).get_search_item(author_id)
        assert item is not None
        return item

    return AuthorSearchItem(**run_write_transaction_sync(uow, _create))


@router.post("/import-pixiv", response_model=AuthorSearchItem)
async def import_pixiv_author(
    body: AuthorImportPixivRequest,
    uow: UowDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Explicitly import a Pixiv author by Pixiv UID into the local ``author`` table."""
    uid = int(body.pixiv_uid)
    source_key = str(uid)

    if not source_service.is_enabled(SOURCE_PIXIV):
        raise ValidationError("Pixiv 书源未启用，无法导入 Pixiv 作者")

    plugin = source_service.registry.get(SOURCE_PIXIV) or source_registry.get(SOURCE_PIXIV)
    if (
        plugin is None
        or not plugin.manifest.has_capability(SourceCapability.LOOKUP_ENTITY)
        or not isinstance(plugin, EntityLookupSource)
    ):
        raise ValidationError("Pixiv 书源未注册或不支持作者查询，无法导入 Pixiv 作者")

    try:
        name = await plugin.lookup_author(source_key)
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"无法从 Pixiv 拉取作者 {uid}: {exc}") from exc

    if not name:
        raise NotFoundError(f"Pixiv 作者 {uid} 不存在或已失效")

    def _persist(tx):
        resolver = EntityResolver(tx.session)
        author_id = resolver.resolve_author(SOURCE_PIXIV, source_key, name=name)
        item = SQLAlchemyAuthorRepository(tx.session).get_search_item(author_id)
        assert item is not None
        return item

    return AuthorSearchItem(**await run_write_transaction(uow, _persist))


@router.post("/{author_id}/follow", status_code=204)
def toggle_special_follow(author_id: int, uow: UowDep):
    run_write_transaction_sync(
        uow,
        lambda tx: SQLAlchemyAuthorRepository(tx.session).toggle_special_follow(author_id),
    )
