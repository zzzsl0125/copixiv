"""Tag browse and autocomplete API endpoints."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel

from copixiv.deps import UowDep
from copixiv.features.tags.repo import list_tags as _list_tags


class TagSummaryItem(BaseModel):
    name: str
    reference_count: int
    preference: Literal["favourite", "blocked"] | None = None
    alias_count: int = 0


class TagListResponse(BaseModel):
    items: list[TagSummaryItem]
    total: int


router = APIRouter()


@router.get("", response_model=TagListResponse)
def list_tags(
    uow: UowDep,
    q: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Literal["count", "name"], Query()] = "count",
):
    """Browse or autocomplete live tags with reference counts, preferences, and alias counts."""
    with uow.begin(read_only=True):
        return _list_tags(uow.session, q=q, limit=limit, offset=offset, sort=sort)
