"""Author API endpoints: Combobox search, explicit local create, explicit Pixiv import, follow."""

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
from copixiv.features.authors.service import lookup_author_profile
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


class AuthorLookupResponse(BaseModel):
    """Author ID preview (``GET /api/novels/author/{author_id}``)."""

    author_id: int
    author_name: str | None = None
    source: Literal["local", "pixiv", "unknown"] = "unknown"
    novel_count: int = 0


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
        author_id = resolver.resolve_author(SOURCE_LOCAL, f"name:{name}", name=name)
        item = SQLAlchemyAuthorRepository(tx.session).get_search_item(author_id)
        assert item is not None
        return item

    return AuthorSearchItem(**run_write_transaction_sync(uow, _create))


@router.post("/import-pixiv", response_model=AuthorSearchItem)
async def import_pixiv_author(
    body: AuthorImportPixivRequest,
    uow: UowDep,
    client: PixivClientDep,
    source_service: SourceServiceDep,
):
    """Explicitly import a Pixiv author by Pixiv UID into the local ``author`` table."""
    uid = int(body.pixiv_uid)
    source_key = str(uid)

    if not source_service.is_enabled(SOURCE_PIXIV):
        raise ValidationError("Pixiv 书源未启用，无法导入 Pixiv 作者")

    try:
        detail = await client.user_detail(uid)
    except Exception as exc:
        raise ValidationError(f"无法从 Pixiv 拉取作者 {uid}: {exc}") from exc

    user = safe_get(detail, "user") if detail else None
    raw_name = safe_get(user, "name") if user else None
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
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


@router.get("/{author_id}", response_model=AuthorLookupResponse)
async def lookup_author(
    author_id: int,
    uow: UowDep,
    client: PixivClientDep,
    source_service: SourceServiceDep,
):
    """Author ID preview (read-only)."""
    active_client = client if source_service.is_enabled(SOURCE_PIXIV) else None
    profile = await lookup_author_profile(author_id, uow=uow, client=active_client)
    novel_count = await read_transaction(
        uow,
        lambda tx: SQLAlchemyAuthorRepository(tx.session).count_novels_by_author(author_id),
    )
    return AuthorLookupResponse(
        author_id=profile.author_id,
        author_name=profile.author_name or None,
        source=profile.source,
        novel_count=novel_count,
    )
