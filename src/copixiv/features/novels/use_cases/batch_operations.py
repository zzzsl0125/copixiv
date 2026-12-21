"""Use cases: batch delete and batch tag operations on novel scopes."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from copixiv.core.exceptions import ValidationError
from copixiv.core.text import MAX_TAG_LENGTH, validate_tags
from copixiv.db.tx import run_write_transaction_sync
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.log import logger
from copixiv.storage.file_storage import FileStorage

BATCH_MAX_TAGS = 20

# Internal chunk size for statements/transactions addressing explicit ID lists
# (match-ids intersection, blocked-ids, batch delete/tag chunks).
BATCH_ID_CHUNK_SIZE = 30_000


def resolve_batch_scope(
    novel_ids: Sequence[int],
    *,
    empty_message: str = "请先勾选要操作的小说",
) -> list[int]:
    """Deduplicate, sort, and validate non-empty explicit novel IDs.

    Raises:
        ValidationError: Empty selection.
    """
    ids = sorted({int(i) for i in novel_ids})
    if not ids:
        raise ValidationError(empty_message)
    return ids


def resolve_batch_scope_keys(
    novel_ids: Sequence[int],
    series_ids: Sequence[int] = (),
    *,
    empty_message: str = "请先勾选要操作的小说",
) -> tuple[list[int], list[int]]:
    """Deduplicate, sort, and validate a non-empty typed ``(novel_ids, series_ids)`` scope."""
    nids = sorted({int(i) for i in novel_ids})
    sids = sorted({int(i) for i in series_ids})
    if not nids and not sids:
        raise ValidationError(empty_message)
    return nids, sids


def delete_novel_paths(file_storage: FileStorage, paths: Sequence[str | None]) -> None:
    """Best-effort delete novel files on disk."""
    for path in paths:
        if path:
            try:
                file_storage.delete_novel_files(path)
            except Exception:  # noqa: BLE001
                logger.exception("删除小说文件失败: {}", path)


def batch_delete(
    novel_ids: list[int],
    *,
    uow: SqlUnitOfWork,
    file_storage: FileStorage,
    series_ids: Sequence[int] = (),
    defer_file_cleanup: Callable[[list[str]], None] | None = None,
) -> int:
    """Delete all novels in a resolved ID list (plus any explicitly targeted series rows), then clean up files."""
    deleted_count = 0
    all_paths: list[str] = []
    unique_sids = sorted({int(sid) for sid in series_ids})
    for sid in unique_sids:

        def _delete_one_series(tx: SqlUnitOfWork, target_sid: int = sid) -> tuple[int, list[str]]:
            return SQLAlchemyNovelRepository(tx.session).delete_series(target_sid)

        count, paths = run_write_transaction_sync(uow, _delete_one_series)
        deleted_count += count
        all_paths.extend(paths)

    for i in range(0, len(novel_ids), BATCH_ID_CHUNK_SIZE):
        chunk = novel_ids[i : i + BATCH_ID_CHUNK_SIZE]

        def _delete_chunk(tx: SqlUnitOfWork, chunk: list[int] = chunk) -> tuple[int, list[str]]:
            return SQLAlchemyNovelRepository(tx.session).delete_many(chunk)

        count, paths = run_write_transaction_sync(uow, _delete_chunk)
        deleted_count += count
        all_paths.extend(paths)

    if defer_file_cleanup is not None and len(all_paths) > 500:
        defer_file_cleanup(all_paths)
    else:
        delete_novel_paths(file_storage, all_paths)
    return deleted_count


def batch_tag(
    operation: str,
    novel_ids: list[int],
    tags: list[str],
    *,
    uow: SqlUnitOfWork,
) -> int:
    """Add or remove tags on all novels in a resolved ID list.

    Tag names are normalized (stripped, deduped) and resolved through the
    alias map so a batch add behaves exactly like the write path.
    """
    if operation not in ("add_tags", "remove_tags"):
        raise ValidationError(f"未知的批量操作: {operation}")
    cleaned_tags = validate_tags(
        list(tags),
        max_count=BATCH_MAX_TAGS,
        max_length=MAX_TAG_LENGTH,
        require_non_empty=True,
    )
    tag_set = set(cleaned_tags)

    affected = 0
    for i in range(0, len(novel_ids), BATCH_ID_CHUNK_SIZE):
        chunk = novel_ids[i : i + BATCH_ID_CHUNK_SIZE]

        def _tag_chunk(tx: SqlUnitOfWork, chunk: list[int] = chunk) -> int:
            novel_repo = SQLAlchemyNovelRepository(tx.session)
            resolved = TagAliasResolver(tx.session).resolve_set(tag_set)
            if operation == "add_tags":
                return novel_repo.add_tags_to_novels(chunk, resolved)
            return novel_repo.remove_tags_from_novels(chunk, resolved)

        affected += run_write_transaction_sync(uow, _tag_chunk)
    return affected
