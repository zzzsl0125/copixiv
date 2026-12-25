"""Disk write, DB batch persistence, asset settlement, and failure helpers for book ingest."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import select

from copixiv.core.draft import NovelDraft, build_novel
from copixiv.core.sources import ExternalBookOutline, ExternalChapterEntry
from copixiv.core.text import body_unchanged, has_image_placeholders, parse_tags
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.repo.write_repo import merge_upstream_tags
from copixiv.features.sources.entity_resolver import EntityResolver, lock_local_uploads
from copixiv.features.tags.resolver import TagAliasResolver

from .book_types import (
    _ExistingChapterRow,
    _FetchedChapterItem,
    _format_create_time,
    _PersistBatchResult,
    _resolve_author_attribution,
    _resolve_book_author,
    _split_chapter_key,
    _unlink_paths,
)


def read_existing_one(
    uw: SqlUnitOfWork,
    source: str,
    source_key: str,
) -> _ExistingChapterRow | None:
    row = uw.session.execute(
        select(models.Novel.id, models.Novel.source_key, models.Novel.path, models.Novel.title).where(
            models.Novel.source == source,
            models.Novel.source_key == source_key,
        )
    ).one_or_none()
    if row is None:
        return None
    return _ExistingChapterRow(id=int(row[0]), source_key=row[1], path=row[2], title=row[3])


def load_existing_rows_by_key(
    uw: SqlUnitOfWork,
    source: str,
    source_keys: set[str],
) -> dict[str, _ExistingChapterRow]:
    if not source_keys:
        return {}
    rows = uw.session.execute(
        select(models.Novel.id, models.Novel.source_key, models.Novel.path, models.Novel.title).where(
            models.Novel.source == source,
            models.Novel.source_key.in_(source_keys),
        )
    ).all()
    return {
        skey: _ExistingChapterRow(id=int(nid), source_key=skey, path=path, title=title)
        for nid, skey, path, title in rows
    }


async def record_chapter_failure(
    uow: SqlUnitOfWork,
    *,
    source: str,
    source_key: str,
    title: str | None,
    reason: str,
    book_id: str,
    chapter_id: str,
    series_index: int | None,
) -> None:
    extra: dict[str, Any] = {"book_id": book_id, "chapter_id": chapter_id}
    if series_index is not None:
        extra["series_index"] = series_index

    def _write(tx: SqlUnitOfWork) -> None:
        FailedNovelRepository(tx.session).record(
            source,
            source_key,
            reason,
            title=title,
            extra=extra,
        )

    await run_write_transaction(uow, _write)


async def persist_and_process_chapters(
    uow: SqlUnitOfWork,
    *,
    file_storage: Any,
    image_downloader: Any,
    source: str,
    book_key: str,
    outline: ExternalBookOutline,
    fetched_items: list[_FetchedChapterItem],
    metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]],
    force: bool,
    use_body_diff: bool,
    book_author_override: tuple[str, str] | None = None,
    plugin: Any = None,
) -> _PersistBatchResult:
    """Persist fetched chapters + metadata updates in a short write tx, then run assets."""
    if not fetched_items and not metadata_updates:
        return _PersistBatchResult()

    local_texts: dict[str, str | None] = {}
    if use_body_diff and not force and file_storage is not None:
        existing_rows = await read_transaction(
            uow,
            lambda uw: load_existing_rows_by_key(
                uw,
                source,
                {item.source_key for item in fetched_items},
            ),
        )
        for item in fetched_items:
            existing = existing_rows.get(item.source_key)
            if existing is not None and existing.path:
                anchor = file_storage.adopt_anchor(existing.path)
                if anchor:
                    local_texts[item.source_key] = await asyncio.to_thread(
                        file_storage.read_novel_text,
                        existing.id,
                        existing.title,
                        anchor=anchor,
                        source=source,
                    )

    drafts, resolved_author_ids, new_titles, new_count = await run_write_transaction(
        uow,
        lambda tx: _write_chapters_tx(
            tx,
            file_storage=file_storage,
            source=source,
            book_key=book_key,
            outline=outline,
            fetched_items=fetched_items,
            metadata_updates=metadata_updates,
            force=force,
            use_body_diff=use_body_diff,
            local_texts=local_texts,
            book_author_override=book_author_override,
            plugin=plugin,
        ),
    )

    result = _PersistBatchResult(
        titles=[d.title for d in drafts if d.title],
        new_titles=new_titles,
        new_author_ids=resolved_author_ids,
        new_count=new_count,
        rewritten_ids={d.id for d in drafts if d.rewrote_body and d.id is not None},
    )

    asset_drafts = [d for d in drafts if d.images or d.cover_url or has_image_placeholders(d.content)]
    if image_downloader is None or not asset_drafts:
        return result

    await _settle_chapter_assets(
        uow,
        image_downloader=image_downloader,
        source=source,
        book_key=book_key,
        drafts=drafts,
        asset_drafts=asset_drafts,
        force=force,
        result=result,
    )
    return result


async def _settle_chapter_assets(
    uow: SqlUnitOfWork,
    *,
    image_downloader: Any,
    source: str,
    book_key: str,
    drafts: list[NovelDraft],
    asset_drafts: list[NovelDraft],
    force: bool,
    result: _PersistBatchResult,
) -> None:
    batch = image_downloader.new_batch()
    for draft in asset_drafts:
        await image_downloader.process_novel_assets(
            draft,
            force=(force or draft.rewrote_body),
            batch=batch,
        )

    asset_failures = await batch.await_all()
    outcomes = batch.drain_outcomes()

    done_ids = [nid for nid, out in outcomes.items() if out == "done"]
    no_images_ids = [nid for nid, out in outcomes.items() if out == "no_images"]
    draft_by_id = {d.id: d for d in drafts if d.id is not None}
    for nid, out in outcomes.items():
        if out == "skipped":
            draft_obj = draft_by_id.get(nid)
            if (
                draft_obj is not None
                and draft_obj.has_epub is False
                and not draft_obj.images
                and not has_image_placeholders(draft_obj.content)
            ):
                no_images_ids.append(nid)

    failed_asset_map: dict[int, str] = dict(asset_failures)
    for nid, out in outcomes.items():
        if out == "failed" and nid not in failed_asset_map:
            failed_asset_map[nid] = f"资产处理失败: novel {nid}"

    if done_ids or no_images_ids or failed_asset_map:

        def _apply_asset_statuses(tx: SqlUnitOfWork) -> None:
            novel_repo = SQLAlchemyNovelRepository(tx.session)
            if done_ids:
                novel_repo.update_epub_flags(done_ids, has_epub=True, file_missing=False)
            false_ids = list(dict.fromkeys([*no_images_ids, *failed_asset_map.keys()]))
            if false_ids:
                novel_repo.update_epub_flags(false_ids, has_epub=False)
            if failed_asset_map:
                failed_repo = FailedNovelRepository(tx.session)
                for nid, reason in failed_asset_map.items():
                    d = draft_by_id.get(nid)
                    skey = d.source_key if d and d.source_key else str(nid)
                    b_id, c_id = _split_chapter_key(skey, book_key)
                    failed_repo.record(
                        source,
                        skey,
                        reason,
                        title=d.title if d else None,
                        extra={
                            "book_id": b_id,
                            "chapter_id": c_id,
                            "series_index": d.series_index if d else None,
                        },
                    )

        await run_write_transaction(uow, _apply_asset_statuses)

    for nid, reason in failed_asset_map.items():
        d = draft_by_id.get(nid)
        result.failed_with_ids.append((nid, reason))
        if d and d.source_key:
            result.failed_keys.append((d.source_key, reason))


def load_series_sibling_paths(session: Any, series_id: int) -> list[str]:
    """Return non-empty stored file paths for all chapters belonging to *series_id*."""
    return [
        p
        for p in session.execute(
            select(models.Novel.path).where(
                models.Novel.series_id == series_id,
                models.Novel.path.isnot(None),
            )
        )
        .scalars()
        .all()
        if p
    ]


def _query_existing_paths(
    session: Any,
    source: str,
    source_keys: set[str],
) -> dict[str, tuple[int, str | None]]:
    if not source_keys:
        return {}
    rows = session.execute(
        select(models.Novel.id, models.Novel.source_key, models.Novel.path).where(
            models.Novel.source == source,
            models.Novel.source_key.in_(source_keys),
        )
    ).all()
    return {skey: (int(nid), spath) for nid, skey, spath in rows}


def _resolve_batch_entities(
    *,
    resolver: EntityResolver,
    source: str,
    book_key: str,
    outline: ExternalBookOutline,
    fetched_items: list[_FetchedChapterItem],
    book_author_override: tuple[str, str] | None,
    plugin: Any,
) -> tuple[dict[str, str], list[str], dict[str, int], int, str, str | None]:
    """Resolve deterministic author IDs and the parent series row for a chapter batch."""
    book_author_key, book_author_name = (
        book_author_override
        if book_author_override is not None
        else _resolve_book_author(plugin, outline, fetched_items)
    )
    author_pairs: dict[str, str] = {book_author_key: book_author_name}
    item_author_keys: list[str] = []
    for item in fetched_items:
        akey, aname = _resolve_author_attribution(plugin, outline, item.chapter)
        item_author_keys.append(akey)
        if akey not in author_pairs or (aname and aname != "佚名"):
            author_pairs[akey] = aname

    author_ids_by_key = {
        akey: resolver.resolve_author(source, akey, name=author_pairs[akey]) for akey in sorted(author_pairs)
    }
    book_author_id = author_ids_by_key[book_author_key]

    series_key = outline.series.source_key or book_key
    series_name = outline.series.title
    series_id = resolver.resolve_series(
        source,
        series_key,
        name=series_name,
        author_id=book_author_id,
    )
    return author_pairs, item_author_keys, author_ids_by_key, series_id, series_key, series_name


def _build_chapter_drafts(
    *,
    session: Any,
    resolver: EntityResolver,
    file_storage: Any,
    source: str,
    outline: ExternalBookOutline,
    fetched_items: list[_FetchedChapterItem],
    existing_by_key: dict[str, tuple[int, str | None]],
    author_pairs: dict[str, str],
    item_author_keys: list[str],
    author_ids_by_key: dict[str, int],
    series_id: int,
    series_key: str,
    series_name: str | None,
    force: bool,
    use_body_diff: bool,
    local_texts: dict[str, str | None],
    created_files: list[Path],
) -> tuple[list[NovelDraft], set[int], set[int]]:
    """Write novel text files (recording newly created paths) and assemble drafts."""
    if not fetched_items:
        return [], set(), set()
    if file_storage is None:
        raise RuntimeError("FileStorage is required when persisting fetched chapters")

    series_sibling_paths = load_series_sibling_paths(session, series_id)
    series_dir: Path | None = file_storage.find_existing_series_dir(series_sibling_paths, source)

    drafts: list[NovelDraft] = []
    existing_ids_before: set[int] = set()
    resolved_author_ids: set[int] = set()

    for item, akey in zip(fetched_items, item_author_keys, strict=True):
        ch_author_id = author_ids_by_key[akey]
        ch_author_name = author_pairs[akey]
        resolved_author_ids.add(ch_author_id)

        existing_info = existing_by_key.get(item.source_key)
        if existing_info is not None:
            novel_id, stored_path = existing_info
            existing_ids_before.add(novel_id)
        else:
            novel_id = resolver.next_novel_id()
            stored_path = None

        title = item.chapter.title.strip() or item.fallback_title or f"第{item.chapter_key}章"
        anchor = file_storage.adopt_anchor(stored_path) if stored_path else None

        if existing_info is not None and use_body_diff and not force:
            local_body = local_texts.get(item.source_key)
            unchanged = body_unchanged(local_body, item.chapter.content)
            rewrote = bool(item.chapter.content) and not unchanged
        else:
            rewrote = True

        target_path = Path(
            anchor
            or file_storage.novel_text_path(
                novel_id,
                title,
                source=source,
                series_id=series_id,
                series_name=series_name,
                series_index=item.series_index,
                series_dir=series_dir,
            )
        )
        if rewrote:
            existed_before = target_path.exists()
            saved_path = file_storage.save_novel_text(
                novel_id,
                title,
                item.chapter.content,
                anchor=anchor,
                source=source,
                series_id=series_id,
                series_name=series_name,
                series_index=item.series_index,
                series_dir=series_dir,
            )
            if not existed_before:
                created_files.append(saved_path)
            if anchor is None and series_dir is None:
                series_dir = saved_path.parent
        else:
            saved_path = target_path

        has_epub: bool | None = (
            None if (existing_info is not None and not rewrote and anchor is not None) else False
        )
        combined_tags: list[str | dict[Any, Any]] = list(
            dict.fromkeys([*(outline.tags or ()), *(item.chapter.tags or ())])
        )
        like_val = item.chapter.like if item.chapter.like else outline.like
        view_val = item.chapter.view if item.chapter.view else outline.view
        create_time_str = _format_create_time(item.chapter.create_time)

        draft = build_novel(
            id=novel_id,
            title=title,
            author_id=ch_author_id,
            author_name=ch_author_name,
            author_source_key=akey,
            path=str(saved_path),
            likes=like_val,
            views=view_val,
            char_count=len(item.chapter.content),
            series_id=series_id,
            series_name=series_name,
            series_source_key=series_key,
            series_index=item.series_index,
            create_time=create_time_str,
            has_epub=has_epub,
            file_missing=False,
            tags=combined_tags,
            content=item.chapter.content,
            images=dict(item.chapter.images) if item.chapter.images else None,
            cover_url=item.chapter.cover_url or outline.series.cover_url,
            source=source,
            source_key=item.source_key,
            download_dir=file_storage.download_dir,
        )
        drafts.append(replace(draft, rewrote_body=rewrote))

    return drafts, existing_ids_before, resolved_author_ids


def _write_chapters_tx(
    tx: SqlUnitOfWork,
    *,
    file_storage: Any,
    source: str,
    book_key: str,
    outline: ExternalBookOutline,
    fetched_items: list[_FetchedChapterItem],
    metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]],
    force: bool,
    use_body_diff: bool,
    local_texts: dict[str, str | None],
    book_author_override: tuple[str, str] | None = None,
    plugin: Any = None,
) -> tuple[list[NovelDraft], set[int], list[str], int]:
    """Short synchronous write callback: resolve entities, write files, persist, refresh metadata."""
    session = tx.session
    resolver = EntityResolver(session)
    novel_repo = SQLAlchemyNovelRepository(session)
    failed_repo = FailedNovelRepository(session)
    tag_resolver = TagAliasResolver(session)

    author_pairs, item_author_keys, author_ids_by_key, series_id, series_key, series_name = (
        _resolve_batch_entities(
            resolver=resolver,
            source=source,
            book_key=book_key,
            outline=outline,
            fetched_items=fetched_items,
            book_author_override=book_author_override,
            plugin=plugin,
        )
    )

    fetched_keys = {item.source_key for item in fetched_items}
    existing_by_key = _query_existing_paths(session, source, fetched_keys)
    missing_keys = fetched_keys - set(existing_by_key)
    if missing_keys:
        lock_local_uploads(session)
        existing_by_key.update(_query_existing_paths(session, source, missing_keys))

    created_files: list[Path] = []
    try:
        drafts, existing_ids_before, resolved_author_ids = _build_chapter_drafts(
            session=session,
            resolver=resolver,
            file_storage=file_storage,
            source=source,
            outline=outline,
            fetched_items=fetched_items,
            existing_by_key=existing_by_key,
            author_pairs=author_pairs,
            item_author_keys=item_author_keys,
            author_ids_by_key=author_ids_by_key,
            series_id=series_id,
            series_key=series_key,
            series_name=series_name,
            force=force,
            use_body_diff=use_body_diff,
            local_texts=local_texts,
            created_files=created_files,
        )

        new_count = novel_repo.persist_downloaded_novels(
            drafts,
            sync_parents=True,
            sync_series_index=True,
            sync_create_time=True,
        )

        succeeded_keys = {d.source_key for d in drafts if d.source_key}
        if succeeded_keys:
            failed_repo.forget_by_source_keys(source, succeeded_keys)
    except BaseException:
        _unlink_paths(created_files)
        raise

    new_titles = [d.title for d in drafts if d.title and d.id not in existing_ids_before]

    if metadata_updates:
        _update_existing_metadata_rows(
            session=session,
            tag_resolver=tag_resolver,
            outline=outline,
            series_id=series_id,
            metadata_updates=metadata_updates,
        )

    return drafts, resolved_author_ids, new_titles, new_count


def _update_existing_metadata_rows(
    *,
    session: Any,
    tag_resolver: TagAliasResolver,
    outline: ExternalBookOutline,
    series_id: int,
    metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]],
) -> None:
    ids_to_update = [row.id for _, row in metadata_updates]
    orm_rows = {
        int(obj.id): obj
        for obj in session.execute(select(models.Novel).where(models.Novel.id.in_(ids_to_update)))
        .scalars()
        .all()
    }
    incoming_tags = tag_resolver.resolve_set(parse_tags(outline.tags or ()))
    changed_ids: list[int] = []

    for entry, old_row in metadata_updates:
        orm_row = orm_rows.get(old_row.id)
        if orm_row is None:
            continue
        row_changed = False
        if orm_row.series_index != entry.series_index:
            orm_row.series_index = entry.series_index
            row_changed = True
        if orm_row.series_id != series_id:
            orm_row.series_id = series_id
            row_changed = True
        if orm_row.likes != int(outline.like):
            orm_row.likes = int(outline.like)
            row_changed = True
        if orm_row.views != int(outline.view):
            orm_row.views = int(outline.view)
            row_changed = True
        if incoming_tags:
            merged_tags = merge_upstream_tags(
                orm_row.tags,
                incoming_tags,
                orm_row.removed_tags,
                tag_resolver=tag_resolver,
            )
            if merged_tags is not None:
                orm_row.tags = merged_tags
                row_changed = True
        if row_changed:
            changed_ids.append(int(orm_row.id))

    if changed_ids:
        session.flush()
        engine_delta.record_novel_upserts(session, changed_ids)
