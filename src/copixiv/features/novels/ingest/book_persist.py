"""Disk write, DB batch persistence, asset settlement, and failure helpers for book ingest."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy import text as sa_text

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
from copixiv.features.sources.entity_resolver import EntityResolver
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
        select(
            models.Novel.id,
            models.Novel.source_key,
            models.Novel.path,
            models.Novel.title,
            models.Novel.body_locked,
        ).where(
            models.Novel.source == source,
            models.Novel.source_key == source_key,
        )
    ).one_or_none()
    if row is None:
        return None
    return _ExistingChapterRow(
        id=int(row[0]),
        source_key=row[1],
        path=row[2],
        title=row[3],
        body_locked=bool(row[4]),
    )


def load_existing_rows_by_key(
    uw: SqlUnitOfWork,
    source: str,
    source_keys: set[str],
) -> dict[str, _ExistingChapterRow]:
    if not source_keys:
        return {}
    rows = uw.session.execute(
        select(
            models.Novel.id,
            models.Novel.source_key,
            models.Novel.path,
            models.Novel.title,
            models.Novel.body_locked,
        ).where(
            models.Novel.source == source,
            models.Novel.source_key.in_(source_keys),
        )
    ).all()
    return {
        skey: _ExistingChapterRow(
            id=int(nid),
            source_key=skey,
            path=path,
            title=title,
            body_locked=bool(body_locked),
        )
        for nid, skey, path, title, body_locked in rows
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


@dataclass(frozen=True)
class _PreparedChapterWrite:
    item: _FetchedChapterItem
    novel_id: int
    author_id: int
    author_name: str
    author_source_key: str
    existing: bool
    stored_path: str | None
    body_locked: bool


@dataclass(frozen=True)
class _ChapterAllocationPlan:
    series_id: int
    series_key: str
    series_name: str | None
    series_sibling_paths: list[str]
    entries: list[_PreparedChapterWrite]
    existing_ids_before: set[int]
    locked_ids: set[int]
    resolved_author_ids: set[int]


def _lock_book_ingest(session: Any, source: str, book_key: str) -> None:
    """Acquire a transaction-scoped advisory lock scoped to one ``(source, book_key)``."""
    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"copixiv.book_ingest:{source}:{book_key}"},
    )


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
    """Persist fetched chapters in 3 phases (allocate tx -> off-tx disk I/O -> persist tx), then assets."""
    if not fetched_items and not metadata_updates:
        return _PersistBatchResult()

    local_texts: dict[str, str | None] = {}
    if use_body_diff and not force and file_storage is not None and fetched_items:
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
            if existing is not None and not existing.body_locked and existing.path:
                anchor = file_storage.adopt_anchor(existing.path)
                if anchor:
                    local_texts[item.source_key] = await asyncio.to_thread(
                        file_storage.read_novel_text,
                        existing.id,
                        existing.title,
                        anchor=anchor,
                        source=source,
                    )

    # Phase A (short write tx — allocate/prepare only, zero disk I/O).
    plan = await run_write_transaction(
        uow,
        lambda tx: _prepare_chapters_plan_tx(
            tx,
            source=source,
            book_key=book_key,
            outline=outline,
            fetched_items=fetched_items,
            book_author_override=book_author_override,
            plugin=plugin,
        ),
    )

    # Phase B (off-tx disk I/O via asyncio.to_thread) + Phase C (short write tx — DB persist only).
    created_files: list[Path] = []
    try:
        drafts = (
            await asyncio.to_thread(
                _write_chapter_files_sync,
                plan=plan,
                file_storage=file_storage,
                source=source,
                outline=outline,
                force=force,
                use_body_diff=use_body_diff,
                local_texts=local_texts,
                created_files=created_files,
            )
            if plan.entries
            else []
        )

        new_titles, new_count = await run_write_transaction(
            uow,
            lambda tx: _persist_chapters_tx(
                tx,
                source=source,
                outline=outline,
                series_id=plan.series_id,
                drafts=drafts,
                existing_ids_before=plan.existing_ids_before,
                metadata_updates=metadata_updates,
            ),
        )
    except BaseException:
        _unlink_paths(created_files)
        raise

    result = _PersistBatchResult(
        titles=[d.title for d in drafts if d.title],
        new_titles=new_titles,
        new_author_ids=set(plan.resolved_author_ids),
        new_count=new_count,
        rewritten_ids={d.id for d in drafts if d.rewrote_body and d.id is not None},
    )

    asset_drafts = [
        d
        for d in drafts
        if d.id not in plan.locked_ids and (d.images or d.cover_url or has_image_placeholders(d.content))
    ]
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
) -> dict[str, tuple[int, str | None, bool]]:
    if not source_keys:
        return {}
    rows = session.execute(
        select(
            models.Novel.id,
            models.Novel.source_key,
            models.Novel.path,
            models.Novel.body_locked,
        ).where(
            models.Novel.source == source,
            models.Novel.source_key.in_(source_keys),
        )
    ).all()
    return {skey: (int(nid), spath, bool(body_locked)) for nid, skey, spath, body_locked in rows}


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


def _prepare_chapters_plan_tx(
    tx: SqlUnitOfWork,
    *,
    source: str,
    book_key: str,
    outline: ExternalBookOutline,
    fetched_items: list[_FetchedChapterItem],
    book_author_override: tuple[str, str] | None = None,
    plugin: Any = None,
) -> _ChapterAllocationPlan:
    """Phase A (short write tx, zero disk I/O): lock book, resolve entities, allocate IDs."""
    session = tx.session
    _lock_book_ingest(session, source, book_key)
    resolver = EntityResolver(session)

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

    if not fetched_items:
        return _ChapterAllocationPlan(
            series_id=series_id,
            series_key=series_key,
            series_name=series_name,
            series_sibling_paths=[],
            entries=[],
            existing_ids_before=set(),
            locked_ids=set(),
            resolved_author_ids=set(),
        )

    fetched_keys = {item.source_key for item in fetched_items}
    existing_by_key = _query_existing_paths(session, source, fetched_keys)
    missing_keys = list(
        dict.fromkeys(item.source_key for item in fetched_items if item.source_key not in existing_by_key)
    )
    allocated_ids = resolver.allocate_novel_ids(len(missing_keys)) if missing_keys else []
    allocated_by_key = dict(zip(missing_keys, allocated_ids, strict=True))
    series_sibling_paths = load_series_sibling_paths(session, series_id)

    entries: list[_PreparedChapterWrite] = []
    existing_ids_before: set[int] = set()
    locked_ids: set[int] = set()
    resolved_author_ids: set[int] = set()

    for item, akey in zip(fetched_items, item_author_keys, strict=True):
        ch_author_id = author_ids_by_key[akey]
        ch_author_name = author_pairs[akey]
        resolved_author_ids.add(ch_author_id)

        existing_info = existing_by_key.get(item.source_key)
        if existing_info is not None:
            novel_id, stored_path, body_locked = existing_info
            existing_ids_before.add(novel_id)
            if body_locked:
                locked_ids.add(novel_id)
            entries.append(
                _PreparedChapterWrite(
                    item=item,
                    novel_id=novel_id,
                    author_id=ch_author_id,
                    author_name=ch_author_name,
                    author_source_key=akey,
                    existing=True,
                    stored_path=stored_path,
                    body_locked=body_locked,
                )
            )
        else:
            entries.append(
                _PreparedChapterWrite(
                    item=item,
                    novel_id=allocated_by_key[item.source_key],
                    author_id=ch_author_id,
                    author_name=ch_author_name,
                    author_source_key=akey,
                    existing=False,
                    stored_path=None,
                    body_locked=False,
                )
            )

    return _ChapterAllocationPlan(
        series_id=series_id,
        series_key=series_key,
        series_name=series_name,
        series_sibling_paths=series_sibling_paths,
        entries=entries,
        existing_ids_before=existing_ids_before,
        locked_ids=locked_ids,
        resolved_author_ids=resolved_author_ids,
    )


def _write_chapter_files_sync(
    *,
    plan: _ChapterAllocationPlan,
    file_storage: Any,
    source: str,
    outline: ExternalBookOutline,
    force: bool,
    use_body_diff: bool,
    local_texts: dict[str, str | None],
    created_files: list[Path],
) -> list[NovelDraft]:
    """Phase B (off-tx disk I/O): write unlocked chapter text files and assemble drafts."""
    if not plan.entries:
        return []
    if file_storage is None:
        raise RuntimeError("FileStorage is required when persisting fetched chapters")

    series_dir: Path | None = file_storage.find_existing_series_dir(plan.series_sibling_paths, source)
    drafts: list[NovelDraft] = []

    for entry in plan.entries:
        item = entry.item
        title = item.chapter.title.strip() or item.fallback_title or f"第{item.chapter_key}章"
        anchor = file_storage.adopt_anchor(entry.stored_path) if entry.stored_path else None

        if entry.body_locked:
            rewrote = False
            path_str = entry.stored_path or ""
            has_epub: bool | None = None
            file_missing: bool | None = None
        else:
            if entry.existing and use_body_diff and not force:
                local_body = local_texts.get(item.source_key)
                unchanged = body_unchanged(local_body, item.chapter.content)
                rewrote = bool(item.chapter.content) and not unchanged
            else:
                rewrote = True

            target_path = Path(
                anchor
                or file_storage.novel_text_path(
                    entry.novel_id,
                    title,
                    source=source,
                    series_id=plan.series_id,
                    series_name=plan.series_name,
                    series_index=item.series_index,
                    series_dir=series_dir,
                )
            )
            if rewrote:
                existed_before = target_path.exists()
                saved_path = file_storage.save_novel_text(
                    entry.novel_id,
                    title,
                    item.chapter.content,
                    anchor=anchor,
                    source=source,
                    series_id=plan.series_id,
                    series_name=plan.series_name,
                    series_index=item.series_index,
                    series_dir=series_dir,
                )
                if not existed_before:
                    created_files.append(saved_path)
                if anchor is None and series_dir is None:
                    series_dir = saved_path.parent
            else:
                saved_path = target_path

            path_str = str(saved_path)
            has_epub = None if (entry.existing and not rewrote and anchor is not None) else False
            file_missing = False

        combined_tags: list[str | dict[Any, Any]] = list(
            dict.fromkeys([*(outline.tags or ()), *(item.chapter.tags or ())])
        )
        like_val = item.chapter.like if item.chapter.like else outline.like
        view_val = item.chapter.view if item.chapter.view else outline.view
        create_time_str = _format_create_time(item.chapter.create_time)

        draft = build_novel(
            id=entry.novel_id,
            title=title,
            author_id=entry.author_id,
            author_name=entry.author_name,
            author_source_key=entry.author_source_key,
            path=path_str,
            likes=like_val,
            views=view_val,
            char_count=len(item.chapter.content),
            series_id=plan.series_id,
            series_name=plan.series_name,
            series_source_key=plan.series_key,
            series_index=item.series_index,
            create_time=create_time_str,
            has_epub=has_epub,
            file_missing=file_missing,
            tags=combined_tags,
            content=item.chapter.content,
            images=dict(item.chapter.images) if item.chapter.images else None,
            cover_url=item.chapter.cover_url or outline.series.cover_url,
            source=source,
            source_key=item.source_key,
            download_dir=file_storage.download_dir,
        )
        drafts.append(replace(draft, rewrote_body=rewrote))

    return drafts


def _persist_chapters_tx(
    tx: SqlUnitOfWork,
    *,
    source: str,
    outline: ExternalBookOutline,
    series_id: int,
    drafts: list[NovelDraft],
    existing_ids_before: set[int],
    metadata_updates: list[tuple[ExternalChapterEntry, _ExistingChapterRow]],
) -> tuple[list[str], int]:
    """Phase C (short write tx, zero disk I/O): persist drafts, clear failures, refresh metadata."""
    session = tx.session
    novel_repo = SQLAlchemyNovelRepository(session)
    failed_repo = FailedNovelRepository(session)
    tag_resolver = TagAliasResolver(session)

    new_count = (
        novel_repo.persist_downloaded_novels(
            drafts,
            sync_parents=True,
            sync_series_index=True,
            sync_create_time=True,
        )
        if drafts
        else 0
    )

    succeeded_keys = {d.source_key for d in drafts if d.source_key}
    if succeeded_keys:
        failed_repo.forget_by_source_keys(source, succeeded_keys)

    new_titles = [d.title for d in drafts if d.title and d.id not in existing_ids_before]

    if metadata_updates:
        _update_existing_metadata_rows(
            session=session,
            tag_resolver=tag_resolver,
            outline=outline,
            series_id=series_id,
            metadata_updates=metadata_updates,
        )

    return new_titles, new_count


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
