"""Single-novel action endpoints — favourite, edit, sync, delete."""

from fastapi import APIRouter

from copixiv.db.tx import read_transaction, run_write_transaction_sync
from copixiv.deps import (
    FileStorageDep,
    ImageDownloaderDep,
    PixivClientDep,
    SourceRegistryDep,
    SourceServiceDep,
    UowDep,
)
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.schemas import NovelBase, NovelUpdateRequest
from copixiv.features.novels.use_cases.delete_novel import delete_novel as _delete_novel
from copixiv.features.novels.use_cases.sync_novel import sync_novel as _sync_novel
from copixiv.features.novels.use_cases.update_metadata import (
    update_novel_metadata as _update_novel_metadata,
)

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
    client: PixivClientDep,
    file_storage: FileStorageDep,
    image_downloader: ImageDownloaderDep,
    source_registry: SourceRegistryDep,
    source_service: SourceServiceDep,
):
    """按 id 从来源重抓这一本的元数据并落库（编辑器的「同步」）。

    修的是"手改会与来源打架"那类错配：pixiv 书的 ``title`` / ``author_id`` /
    ``series_id`` 都是只读（``field_policy.py``），错配之后的出口就是这里 ——
    把来源值拉回来（docs/NOVEL_EDIT_DESIGN.md §4.3 的单本版）。

    **无请求体**：动作的输入只有路径上的 id。响应与 PATCH 同形状（更新后的完整
    ``NovelBase``），前端同样原地替换卡片。本地书或未启用来源 → 400；
    pixiv 上已不存在 / 受限（webview 返回空）→ 404。

    依赖用 ``UowDep`` 而**不是** ``get_write_uow``：抓取必须在写事务
    之外，写事务由用例里的 ``run_write_transaction`` 自己开。
    """
    updated = await _sync_novel(
        novel_id,
        uow=uow,
        client=client,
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


@router.delete("/{novel_id}", status_code=204)
def delete_novel(
    novel_id: int,
    file_storage: FileStorageDep,
    uow: UowDep,
):
    _delete_novel(novel_id, uow=uow, file_storage=file_storage)
