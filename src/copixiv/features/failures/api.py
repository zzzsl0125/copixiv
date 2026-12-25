"""Failed-novel ledger API (list, reset count, enqueue retries)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.db.tx import run_write_transaction_sync
from copixiv.deps import SourceServiceDep, TaskManagerDep, UowDep
from copixiv.features.failures.repo import FailedNovelRepository


class FailedNovelItem(BaseModel):
    """One download-failure record keyed by ``(source, source_key)``."""

    id: int
    source: str
    source_key: str = ""
    title: str | None = None
    error_message: str | None = None
    failed_times: int = 1
    last_failed_at: datetime | None = None
    external_url: str | None = None
    model_config = ConfigDict(from_attributes=True)


class FailedNovelListResponse(BaseModel):
    items: list[FailedNovelItem]
    total: int
    offset: int = 0
    limit: int = 100


class FailedNovelRetryRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)


class BatchTaskResponse(BaseModel):
    """A batch operation enqueued into the background task system."""

    task_id: int
    matched: int


router = APIRouter()
MAX_RETRY_IDS = 500


@router.get("", response_model=FailedNovelListResponse)
def list_failed_novels(
    uow: UowDep,
    source_service: SourceServiceDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    with uow.begin(read_only=True):
        repo = FailedNovelRepository(uow.session)
        rows = repo.list_failures(offset=offset, limit=limit)
        total = repo.count()
        items = [
            FailedNovelItem.model_validate(
                {
                    **row,
                    "external_url": source_service.build_external_url(
                        row["source"],
                        "novel",
                        row["source_key"],
                    ),
                }
            )
            for row in rows
        ]
        return FailedNovelListResponse(
            items=items,
            total=total,
            offset=offset,
            limit=limit,
        )


@router.post("/{failed_id}/reset-count", status_code=204)
def reset_failed_novel_count(
    failed_id: int,
    uow: UowDep,
):
    """Reset one record's failure count to 0 (row stays visible and becomes retryable)."""

    def _reset(tx) -> None:
        if not FailedNovelRepository(tx.session).reset_count(failed_id):
            raise NotFoundError(f"Failed novel {failed_id} not found")

    run_write_transaction_sync(uow, _reset)


@router.post("/reset-count", status_code=204)
def reset_all_failed_novel_counts(
    uow: UowDep,
):
    """Reset every failure count to 0."""
    run_write_transaction_sync(uow, lambda tx: FailedNovelRepository(tx.session).reset_all())


@router.post("/retry", response_model=BatchTaskResponse)
def retry_failed_novels(
    body: FailedNovelRetryRequest,
    task_manager: TaskManagerDep,
):
    """Enqueue a background ``failed_retry`` task for the given failure record IDs."""
    if not body.ids:
        raise ValidationError("请至少选择一条失败记录")
    ids = list(dict.fromkeys(body.ids))
    if len(ids) > MAX_RETRY_IDS:
        raise ValidationError(f"一次最多重试 {MAX_RETRY_IDS} 条（当前 {len(ids)} 条）")
    task_id = task_manager.run_task("failed_retry", params={"ids": ids})
    return BatchTaskResponse(task_id=task_id, matched=len(ids))


@router.post("/retry-all", response_model=BatchTaskResponse)
def retry_all_failed_novels(
    uow: UowDep,
    task_manager: TaskManagerDep,
):
    """Enqueue a background ``failed_retry`` task for every record in the ledger."""
    with uow.begin(read_only=True):
        ids = FailedNovelRepository(uow.session).all_ids()
    if not ids:
        raise ValidationError("当前没有失败记录")
    if len(ids) > MAX_RETRY_IDS:
        raise ValidationError(f"一次最多重试 {MAX_RETRY_IDS} 条（当前 {len(ids)} 条），请分批重试")
    task_id = task_manager.run_task("failed_retry", params={"ids": ids})
    return BatchTaskResponse(task_id=task_id, matched=len(ids))
