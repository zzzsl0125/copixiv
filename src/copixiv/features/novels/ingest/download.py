"""Fetch a single Pixiv novel's text and assets.

Compares freshly fetched text against the local disk copy so unchanged bodies
do not rewrite files or trigger redundant EPUB rebuilds.
"""

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from copixiv.core.draft import NovelDraft, build_from_webview
from copixiv.core.exceptions import NovelNotFoundError
from copixiv.core.text import body_unchanged
from copixiv.log import logger
from copixiv.pixiv.client import PixivClient
from copixiv.storage.file_storage import FileStorage

from .asset_pipeline import AssetBatch, NovelAssetPipeline


async def fetch_novel_and_assets(
    source_key: str,
    client: PixivClient,
    file_storage: FileStorage,
    image_downloader: NovelAssetPipeline,
    redownload: bool = False,
    stored_path: str | None = None,
    asset_batch: AssetBatch | None = None,
    series_dirs: Mapping[str, Path] | None = None,
    series_db_ids: Mapping[str, int] | None = None,
    existing_novel_id: int | None = None,
    create_time_override: str | datetime | None = None,
) -> NovelDraft | None:
    """Fetch a Pixiv novel by external ``source_key`` and persist its text + assets.

    Converts ``source_key`` to ``int`` only at the ``PixivClient.webview_novel``
    HTTP boundary. *existing_novel_id* carries the internal DB ``novel.id``;
    *stored_path* anchors writes to the existing file path when inside the root.
    *create_time_override* preserves second-precision listing timestamps over
    the date-only ``webview.cdate`` field.
    """
    remote_id = int(source_key)
    try:
        resp = await client.webview_novel(remote_id)
    except NovelNotFoundError:
        logger.warning(f"小说 #{source_key} 不存在或无法获取，跳过")
        return None
    if resp is None:
        return None

    data = build_from_webview(resp, file_storage.download_dir)
    if create_time_override:
        data = replace(data, create_time=create_time_override)

    resolved_id = int(existing_novel_id) if existing_novel_id is not None else remote_id
    data = replace(data, id=resolved_id, source_key=str(source_key))
    if anchor := file_storage.adopt_anchor(stored_path):
        data = replace(data, path=anchor)
    else:
        reused_dir: Path | None = None
        if series_dirs and data.series_source_key:
            reused_dir = series_dirs.get(data.series_source_key)

        path_series_id: int | None = None
        if data.series_source_key:
            if series_db_ids and data.series_source_key in series_db_ids:
                path_series_id = series_db_ids[data.series_source_key]
            elif data.series_source_key.isdigit():
                path_series_id = int(data.series_source_key)
        elif data.series_id is not None:
            path_series_id = data.series_id

        data = replace(
            data,
            path=str(
                file_storage.novel_text_path(
                    resolved_id,
                    data.title,
                    source=data.source,
                    series_id=path_series_id,
                    series_name=data.series_name,
                    series_index=data.series_index,
                    series_dir=reused_dir,
                )
            ),
        )

    content = data.content
    unchanged = False
    if content:
        local = file_storage.read_novel_text(
            resolved_id,
            data.title,
            anchor=data.path,
        )
        unchanged = (not redownload) and body_unchanged(local, content)

    rewrote = bool(content) and not unchanged
    if rewrote and content is not None:
        file_storage.save_novel_text(
            resolved_id,
            data.title,
            content,
            anchor=data.path,
        )
    elif content:
        logger.info(f"下载: #{resolved_id} 正文未变，保留本地副本")

    if rewrote:
        data = replace(data, rewrote_body=True, has_epub=False, file_missing=False)
    elif stored_path is not None:
        # Leave has_epub owned by the EPUB pipeline/reconciler when body did not change.
        data = replace(data, has_epub=None, file_missing=False)

    await image_downloader.process_novel_assets(
        data,
        force=redownload or rewrote,
        batch=asset_batch,
    )

    return data
