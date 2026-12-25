"""Single-novel upstream sync: re-fetch metadata by source and update DB.

Invariants:
- Never touches ``has_epub`` or ``file_missing`` (owned by the EPUB pipeline).
- Never overwrites an existing non-NULL ``path``.
- Performs all network calls outside the write transaction.
"""

from __future__ import annotations

from typing import Any

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.sources import SourceCapability
from copixiv.db.tx import read_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.ingest.source_actions import get_source_ingest_adapter
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.features.series.repo import SQLAlchemySeriesRepository

LOCAL_BOOK_HAS_NO_SOURCE = "本地书没有来源可同步（同步用于恢复来源值）"


async def sync_novel(
    novel_id: int,
    *,
    uow: SqlUnitOfWork,
    download_dir: str,
    source_registry: Any | None = None,
    source_service: Any | None = None,
    file_storage: Any | None = None,
    image_downloader: Any | None = None,
) -> StoredNovel:
    """Re-fetch one novel from its upstream source and apply metadata sync."""
    novel, old_series_source_key = await read_transaction(
        uow,
        lambda read_uow: _read_novel_with_series_key(read_uow, novel_id),
    )
    if novel is None:
        raise NotFoundError(f"Novel {novel_id} not found")

    novel_source = str(novel.source)
    registry = (
        source_service.registry
        if source_service is not None and getattr(source_service, "registry", None) is not None
        else source_registry
    )
    can_sync = (
        registry.has_capability(novel_source, SourceCapability.SYNC_NOVEL) if registry is not None else False
    )
    if not can_sync:
        raise ValidationError(LOCAL_BOOK_HAS_NO_SOURCE)
    if source_service is not None and not source_service.is_enabled(novel_source):
        raise ValidationError(f"书源 {novel_source} 已禁用，无法同步")

    adapter = get_source_ingest_adapter(
        novel_source,
        source_registry=registry,
        source_service=source_service,
    )
    return await adapter.sync_novel(
        novel,
        old_series_source_key,
        uow=uow,
        download_dir=download_dir,
        file_storage=file_storage,
        image_downloader=image_downloader,
    )


def _read_novel_with_series_key(uow: SqlUnitOfWork, novel_id: int) -> tuple[StoredNovel | None, str | None]:
    novel = SQLAlchemyNovelRepository(uow.session).get_by_id(novel_id)
    if novel is None or novel.series_id is None:
        return novel, None
    series = SQLAlchemySeriesRepository(uow.session).get_by_id(novel.series_id)
    old_key = str(series["source_key"]) if series and series.get("source_key") else None
    return novel, old_key
