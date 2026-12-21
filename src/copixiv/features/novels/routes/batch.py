"""Novel batch operation and export endpoints using explicit ``{novel_ids, series_ids}``."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks

from copixiv.core.exceptions import ValidationError
from copixiv.core.naming import FormatMode, NovelNamingTemplate
from copixiv.db.tx import read_transaction
from copixiv.deps import (
    FileStorageDep,
    TaskManagerDep,
    UowDep,
)
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.schemas import (
    BatchExportPreviewRequest,
    BatchExportPreviewResponse,
    BatchExportRequest,
    BatchExportResponse,
    BatchMetadataRequest,
    BatchMetadataResponse,
    BatchOperationRequest,
    BatchOperationResponse,
)
from copixiv.features.novels.use_cases.batch_edit_metadata import (
    batch_edit_metadata,
)
from copixiv.features.novels.use_cases.batch_operations import (
    batch_delete,
    batch_tag,
    delete_novel_paths,
    resolve_batch_scope_keys,
)
from copixiv.features.system.service import (
    resolve_effective_batch_naming,
    resolve_effective_export_format,
)
from copixiv.storage.zip import zip_entry_path

router = APIRouter()


@router.post("/batch", response_model=BatchOperationResponse)
def batch_operation(
    body: BatchOperationRequest,
    background_tasks: BackgroundTasks,
    file_storage: FileStorageDep,
    uow: UowDep,
):
    novel_ids, series_ids = resolve_batch_scope_keys(
        body.scope.novel_ids,
        body.scope.series_ids,
    )
    if body.operation == "delete":
        with uow.begin(read_only=True):
            series_chapter_ids = (
                SQLAlchemyNovelRepository(uow.session).list_novel_ids_by_series(series_ids)
                if series_ids
                else []
            )
        series_chapter_set = set(series_chapter_ids)
        standalone_novel_ids = [nid for nid in novel_ids if nid not in series_chapter_set]
        total_matched = len(series_chapter_set | set(novel_ids))
        affected = batch_delete(
            standalone_novel_ids,
            series_ids=series_ids,
            uow=uow,
            file_storage=file_storage,
            defer_file_cleanup=lambda paths: background_tasks.add_task(
                delete_novel_paths,
                file_storage,
                paths,
            ),
        )
        return BatchOperationResponse(matched=total_matched, affected=affected)

    with uow.begin(read_only=True):
        series_chapter_ids = (
            SQLAlchemyNovelRepository(uow.session).list_novel_ids_by_series(series_ids) if series_ids else []
        )
    all_ids = sorted(set(novel_ids) | set(series_chapter_ids))
    affected = batch_tag(body.operation, all_ids, body.tags, uow=uow)
    return BatchOperationResponse(matched=len(all_ids), affected=affected)


@router.post("/batch-metadata", response_model=BatchMetadataResponse)
async def batch_metadata_operation(
    body: BatchMetadataRequest,
    uow: UowDep,
):
    """Batch-edit ``author_id`` / ``series_id`` on editable novels (dry-run or apply)."""
    novel_ids, series_ids = resolve_batch_scope_keys(
        body.scope.novel_ids,
        body.scope.series_ids,
        empty_message="请先勾选要修改的小说",
    )
    if series_ids:
        series_chapter_ids = await read_transaction(
            uow,
            lambda tx: SQLAlchemyNovelRepository(tx.session).list_novel_ids_by_series(series_ids),
        )
        all_ids = sorted(set(novel_ids) | set(series_chapter_ids))
    else:
        all_ids = novel_ids

    changes = body.model_dump(exclude_unset=True)
    field_changes = {name: changes[name] for name in ("author_id", "series_id") if name in changes}

    counts = await batch_edit_metadata(
        all_ids,
        uow=uow,
        apply=body.apply,
        **field_changes,
    )
    return BatchMetadataResponse(**counts)


@router.post("/batch-export/preview", response_model=BatchExportPreviewResponse)
async def batch_export_preview(
    body: BatchExportPreviewRequest,
    uow: UowDep,
):
    """Preview the ZIP entry path for the highest-ID selected novel or series."""

    def _read_defaults(tx):
        eff_naming = body.naming_template or resolve_effective_batch_naming(tx.session)
        eff_fmt = (
            body.format_mode
            if body.format_mode is not None
            else FormatMode(resolve_effective_export_format(tx.session))
        )
        return eff_naming, eff_fmt

    naming, eff_format = await read_transaction(uow, _read_defaults)
    try:
        template = NovelNamingTemplate(naming)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    novel_ids = sorted({int(i) for i in body.novel_ids})
    series_ids = sorted({int(i) for i in body.series_ids})
    if not novel_ids and not series_ids:
        return BatchExportPreviewResponse(path=None)

    def _read_preview(tx):
        repo = SQLAlchemyNovelRepository(tx.session)
        if body.merge_series and series_ids:
            card = repo.get_folded_series_card(series_ids[-1])
            if card is not None:
                return card.model_copy(update={"series_name": None, "series_index": None})
        candidate_nids = list(novel_ids)
        if series_ids:
            candidate_nids = sorted(set(candidate_nids) | set(repo.list_novel_ids_by_series(series_ids)))
        if not candidate_nids:
            return None
        return repo.get_latest_novel_by_ids(candidate_nids)

    item = await read_transaction(uow, _read_preview)
    if item is None:
        return BatchExportPreviewResponse(path=None)
    return BatchExportPreviewResponse(
        path=zip_entry_path(item, eff_format, template),
    )


@router.post("/batch-export", response_model=BatchExportResponse)
def batch_export_task(
    body: BatchExportRequest,
    uow: UowDep,
    task_manager: TaskManagerDep,
):
    """Enqueue a batch export into the background task system."""
    novel_ids, series_ids = resolve_batch_scope_keys(
        body.novel_ids,
        body.series_ids,
        empty_message="请先勾选要导出的小说",
    )
    with uow.begin(read_only=True):
        naming = body.naming_template or resolve_effective_batch_naming(uow.session)
        eff_format = (
            body.format_mode
            if body.format_mode is not None
            else FormatMode(resolve_effective_export_format(uow.session))
        )
    try:
        NovelNamingTemplate(naming)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    task_id = task_manager.run_task(
        "batch_export",
        params={
            "novel_ids": novel_ids,
            "series_ids": series_ids,
            "format_mode": eff_format.value,
            "zip_name": body.zip_name,
            "naming_template": naming,
            "merge_series": body.merge_series,
        },
    )
    return BatchExportResponse(task_id=task_id, matched=len(novel_ids) + len(series_ids))
