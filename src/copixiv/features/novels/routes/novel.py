"""Single-novel action endpoints — favourite, edit, sync, delete."""

from typing import Annotated

from fastapi import APIRouter, File, UploadFile

from copixiv.core.exceptions import ValidationError
from copixiv.db.tx import read_transaction, run_write_transaction_sync
from copixiv.deps import (
    FileStorageDep,
    ImageDownloaderDep,
    SourceRegistryDep,
    SourceServiceDep,
    UowDep,
)
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.schemas import NovelBase, NovelUpdateRequest
from copixiv.features.novels.use_cases.delete_novel import delete_novel as _delete_novel
from copixiv.features.novels.use_cases.replace_content import (
    replace_novel_content as _replace_novel_content,
)
from copixiv.features.novels.use_cases.replace_content import (
    unlock_novel_body as _unlock_novel_body,
)
from copixiv.features.novels.use_cases.sync_novel import sync_novel as _sync_novel
from copixiv.features.novels.use_cases.update_metadata import (
    update_novel_metadata as _update_novel_metadata,
)

_MAX_REPLACE_BYTES = 128 * 1024 * 1024
_REPLACE_TOO_LARGE_ERROR = "文件过大（单个文件最多 128 MB）"

router = APIRouter()


@router.post("/{novel_id}/favourite", status_code=204)
def toggle_favourite(novel_id: int, uow: UowDep):
    run_write_transaction_sync(
        uow, lambda tx: SQLAlchemyNovelRepository(tx.session).toggle_favourite(novel_id)
    )


@router.patch("/{novel_id}", response_model=NovelBase)
async def update_novel_metadata(
    novel_id: int,
    body: NovelUpdateRequest,
    uow: UowDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Update a single novel's editable metadata (pure local DB; zero network side effects)."""
    updated = await _update_novel_metadata(
        novel_id,
        body.model_dump(exclude_unset=True),
        uow=uow,
    )
    await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).hydrate_links(
            [updated],
            source_service=source_service,
            source_registry=source_registry,
        ),
    )
    return updated


@router.post("/{novel_id}/sync", response_model=NovelBase)
async def sync_novel(
    novel_id: int,
    uow: UowDep,
    file_storage: FileStorageDep,
    image_downloader: ImageDownloaderDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Re-fetch metadata for one novel from its upstream source and persist updates.

    Returns the updated ``NovelBase`` card; local or disabled sources return 400,
    and missing/inaccessible upstream items return 404. Network I/O runs outside
    the write transaction managed inside ``sync_novel``.
    """
    updated = await _sync_novel(
        novel_id,
        uow=uow,
        download_dir=file_storage.download_dir,
        file_storage=file_storage,
        image_downloader=image_downloader,
        source_registry=source_registry,
        source_service=source_service,
    )
    await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).hydrate_links(
            [updated],
            source_service=source_service,
            source_registry=source_registry,
        ),
    )
    return updated


@router.put("/{novel_id}/content", response_model=NovelBase)
async def replace_novel_content(
    novel_id: int,
    file: Annotated[UploadFile, File()],
    uow: UowDep,
    file_storage: FileStorageDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Replace a novel's on-disk body with an uploaded TXT/EPUB and lock it."""
    data = await file.read(_MAX_REPLACE_BYTES + 1)
    if len(data) > _MAX_REPLACE_BYTES:
        raise ValidationError(_REPLACE_TOO_LARGE_ERROR)
    updated = await _replace_novel_content(
        novel_id,
        file.filename or "replace.txt",
        data,
        uow=uow,
        file_storage=file_storage,
    )
    await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).hydrate_links(
            [updated],
            source_service=source_service,
            source_registry=source_registry,
        ),
    )
    return updated


@router.delete("/{novel_id}/content-lock", response_model=NovelBase)
async def unlock_novel_body(
    novel_id: int,
    uow: UowDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """Unlock a novel's body so subsequent syncs or re-downloads may overwrite it."""
    updated = await _unlock_novel_body(novel_id, uow=uow)
    await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).hydrate_links(
            [updated],
            source_service=source_service,
            source_registry=source_registry,
        ),
    )
    return updated


@router.delete("/{novel_id}", status_code=204)
def delete_novel(
    novel_id: int,
    file_storage: FileStorageDep,
    uow: UowDep,
):
    _delete_novel(novel_id, uow=uow, file_storage=file_storage)
