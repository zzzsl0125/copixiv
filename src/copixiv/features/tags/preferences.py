"""Tag preference API endpoints."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, field_validator

from copixiv.core.exceptions import NotFoundError
from copixiv.core.text import normalize_tag
from copixiv.db.tx import run_write_transaction_sync
from copixiv.db.uow import SqlUnitOfWork
from copixiv.deps import UowDep
from copixiv.features.tags.repo import SQLAlchemyTagRepository


class TagPreferenceResponse(BaseModel):
    id: int
    tag: str
    preference: Literal["favourite", "blocked"]
    sort_index: int
    reference_count: int = 0
    model_config = ConfigDict(from_attributes=True)


class TagPreferenceCreate(BaseModel):
    tag: str
    preference: Literal["favourite", "blocked"]
    sort_index: int | None = None

    @field_validator("tag")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        stripped = normalize_tag(v)
        if not stripped:
            raise ValueError("标签名称不能为空")
        return stripped


class TagPreferenceUpdate(BaseModel):
    preference: Literal["favourite", "blocked"]


def _to_response(pref: Any, tag_counts: Mapping[str, int]) -> TagPreferenceResponse:
    return TagPreferenceResponse(
        id=pref.id,
        tag=pref.tag,
        preference=pref.preference,
        sort_index=pref.sort_index,
        reference_count=tag_counts.get(normalize_tag(pref.tag), 0),
    )


router = APIRouter()


@router.get("", response_model=list[TagPreferenceResponse])
def get_tag_preferences(uow: UowDep):
    with uow.begin(read_only=True):
        repo = SQLAlchemyTagRepository(uow.session)
        counts = repo.get_tag_count_map()
        return [_to_response(pref, counts) for pref in repo.get_preferences()]


@router.post("", response_model=TagPreferenceResponse)
def create_tag_preference(data: TagPreferenceCreate, uow: UowDep):
    def _write(tx: SqlUnitOfWork):
        repo = SQLAlchemyTagRepository(tx.session)
        pref = repo.create_preference(data.model_dump())
        counts = repo.get_tag_count_map()
        return _to_response(pref, counts)

    return run_write_transaction_sync(uow, _write)


@router.patch("/{pref_id}", response_model=TagPreferenceResponse)
def update_tag_preference(pref_id: int, data: TagPreferenceUpdate, uow: UowDep):
    def _write(tx: SqlUnitOfWork):
        repo = SQLAlchemyTagRepository(tx.session)
        pref = repo.update_preference(pref_id, data.preference)
        if pref is None:
            raise NotFoundError(f"Tag preference {pref_id} not found")
        counts = repo.get_tag_count_map()
        return _to_response(pref, counts)

    return run_write_transaction_sync(uow, _write)


@router.delete("/{pref_id}", status_code=204)
def delete_tag_preference(pref_id: int, uow: UowDep):
    def _write(tx: SqlUnitOfWork):
        if not SQLAlchemyTagRepository(tx.session).delete_preference(pref_id):
            raise NotFoundError(f"Tag preference {pref_id} not found")

    run_write_transaction_sync(uow, _write)


@router.post("/reorder")
def reorder_tag_preferences(ids: list[int], uow: UowDep):
    run_write_transaction_sync(
        uow,
        lambda tx: SQLAlchemyTagRepository(tx.session).reorder_preferences(ids),
    )
    return {"ok": True}
