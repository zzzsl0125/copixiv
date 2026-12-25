"""Shared types and pure helpers for multi-chapter external source ingestion."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from copixiv.core.sources import (
    BookChapterSource,
    ExternalBookOutline,
    ExternalChapter,
    SourceCredentialRecord,
    SourceRuntimeConfig,
)
from copixiv.db.tx import read_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.ingest.pipeline import IngestOutcome

if TYPE_CHECKING:
    from copixiv.sources.registry import SourceRegistry

DEFAULT_BOOK_BATCH_SIZE = 25


@dataclass(frozen=True)
class BookIngestOutcome(IngestOutcome):
    """Ingest outcome extended with multi-chapter book and source-key failure metrics."""

    skipped_external: int = 0
    skipped_existing: int = 0
    failed_keys: list[tuple[str, str]] = field(default_factory=list)

    @property
    def failure_count(self) -> int:
        """Total number of failed chapters/items across ID and key ledgers."""
        return max(len(self.failed_keys), len(self.failed_ids))


@dataclass
class BookOutcomeAccumulator:
    """Mutable accumulator unifying chapter-batch and multi-book outcome aggregation."""

    titles: list[str] = field(default_factory=list)
    new_titles: list[str] = field(default_factory=list)
    new_count: int = 0
    refreshed_count: int = 0
    failed: list[tuple[int, str]] = field(default_factory=list)
    failed_keys: list[tuple[str, str]] = field(default_factory=list)
    failure_count: int = 0
    skipped_external: int = 0
    skipped_existing: int = 0
    rewritten_ids: set[int] = field(default_factory=set)
    new_author_ids: set[int] = field(default_factory=set)

    @property
    def failed_ids(self) -> list[int]:
        """Deduped failed external/novel IDs in first-seen order."""
        return list(dict.fromkeys(nid for nid, _ in self.failed))

    def merge_batch(self, batch_result: _PersistBatchResult) -> None:
        """Merge a persisted chapter batch result into this accumulator."""
        self.titles.extend(batch_result.titles)
        self.new_titles.extend(batch_result.new_titles)
        self.new_author_ids.update(batch_result.new_author_ids)
        self.failed.extend(batch_result.failed_with_ids)
        self.failed_keys.extend(batch_result.failed_keys)
        self.rewritten_ids.update(batch_result.rewritten_ids)
        self.new_count += batch_result.new_count
        self.refreshed_count += max(len(batch_result.titles) - batch_result.new_count, 0)
        self.failure_count += max(len(batch_result.failed_keys), len(batch_result.failed_with_ids))

    def merge_outcome(self, outcome: BookIngestOutcome) -> None:
        """Merge a completed :class:`BookIngestOutcome` into this accumulator."""
        self.titles.extend(outcome.titles)
        self.new_titles.extend(outcome.new_titles)
        self.new_author_ids.update(outcome.new_author_ids)
        self.failed.extend(outcome.failed)
        self.failed_keys.extend(outcome.failed_keys)
        self.rewritten_ids.update(outcome.rewritten_ids)
        self.new_count += outcome.new_count
        self.refreshed_count += max(len(outcome.titles) - outcome.new_count, 0)
        self.skipped_external += outcome.skipped_external
        self.skipped_existing += outcome.skipped_existing
        self.failure_count += outcome.failure_count

    def record_failure(self, key: str, reason: str, *, novel_id: int | None = None) -> None:
        """Record a single key-level (and optionally ID-level) failure."""
        self.failed_keys.append((key, reason))
        if novel_id is not None:
            self.failed.append((novel_id, reason))
        self.failure_count += 1

    def to_outcome(
        self,
        *,
        skipped_external: int | None = None,
        skipped_existing: int | None = None,
    ) -> BookIngestOutcome:
        """Materialise an immutable :class:`BookIngestOutcome` snapshot."""
        return BookIngestOutcome(
            titles=list(self.titles),
            new_titles=list(self.new_titles),
            new_author_ids=set(self.new_author_ids),
            failed=list(self.failed),
            new_count=self.new_count,
            rewritten_ids=set(self.rewritten_ids),
            skipped_external=self.skipped_external if skipped_external is None else skipped_external,
            skipped_existing=self.skipped_existing if skipped_existing is None else skipped_existing,
            failed_keys=list(self.failed_keys),
        )


async def load_source_runtime_and_creds(
    uow_or_sf: Any,
    source: str,
    *,
    source_service: Any | None = None,
    source_registry: SourceRegistry | None = None,
) -> tuple[SourceRuntimeConfig, Sequence[SourceCredentialRecord]]:
    """Load runtime config and credentials for *source* using either a UoW or sessionmaker."""
    if source_service is not None:
        uow = uow_or_sf if isinstance(uow_or_sf, SqlUnitOfWork) else SqlUnitOfWork(uow_or_sf)

        def _read(uw: SqlUnitOfWork) -> tuple[SourceRuntimeConfig, Sequence[SourceCredentialRecord]]:
            return (
                source_service.get_runtime_config(source, session=uw.session),
                source_service.get_credentials(source, session=uw.session),
            )

        return await read_transaction(uow, _read)

    plugin = source_registry.get(source) if source_registry is not None else None
    defaults = plugin.default_config() if plugin is not None else {}
    return SourceRuntimeConfig.from_values(source, True, defaults), ()


@dataclass(frozen=True)
class _ExistingChapterRow:
    id: int
    source_key: str
    path: str | None
    title: str
    body_locked: bool = False


@dataclass(frozen=True)
class _FetchedChapterItem:
    source_key: str
    chapter_key: str
    series_index: int | None
    chapter: ExternalChapter
    fallback_title: str = ""


@dataclass(frozen=True)
class _RetryTarget:
    row_id: int | None
    source_key: str
    book_id: str | None
    chapter_id: str | None
    title: str | None
    extra: dict[str, Any] | None


@dataclass
class _PersistBatchResult:
    titles: list[str] = field(default_factory=list)
    new_titles: list[str] = field(default_factory=list)
    new_author_ids: set[int] = field(default_factory=set)
    new_count: int = 0
    rewritten_ids: set[int] = field(default_factory=set)
    failed_with_ids: list[tuple[int, str]] = field(default_factory=list)
    failed_keys: list[tuple[str, str]] = field(default_factory=list)


def _split_chapter_key(source_key: str, fallback_book_key: str = "") -> tuple[str, str]:
    cleaned = source_key.strip()
    if "/" in cleaned:
        book_part, chapter_part = cleaned.split("/", 1)
        return book_part.strip() or fallback_book_key, chapter_part.strip()
    return fallback_book_key, cleaned


def _format_create_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return dt.isoformat()


def _normalize_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _resolve_author_attribution(
    plugin: Any,
    outline: ExternalBookOutline,
    chapter: ExternalChapter | None = None,
) -> tuple[str, str]:
    """Delegate author attribution to *plugin* with a source-agnostic fallback."""
    if isinstance(plugin, BookChapterSource):
        return plugin.resolve_author_attribution(outline, chapter)
    if outline.author is None and chapter is not None and chapter.author is not None:
        name = (chapter.author.name or "").strip() or "佚名"
        return chapter.author.source_key or f"name:{name}", name
    if outline.author is not None:
        name = (outline.author.name or "").strip() or "佚名"
        return outline.author.source_key or f"name:{name}", name
    return "name:佚名", "佚名"


def _resolve_book_author(
    plugin: Any,
    outline: ExternalBookOutline,
    fetched_items: Sequence[_FetchedChapterItem],
) -> tuple[str, str]:
    """Delegate book/series-level author attribution to *plugin*."""
    if isinstance(plugin, BookChapterSource):
        return plugin.resolve_book_author(outline, [item.chapter for item in fetched_items])
    return _resolve_author_attribution(plugin, outline, None)


def _merge_sticky_book_author(
    plugin: Any,
    current: tuple[str, str] | None,
    outline: ExternalBookOutline,
    batch_items: Sequence[_FetchedChapterItem],
) -> tuple[str, str]:
    """Delegate sticky book-author preservation across chapter flushes to *plugin*."""
    if isinstance(plugin, BookChapterSource):
        return plugin.merge_sticky_book_author(current, outline, [item.chapter for item in batch_items])
    candidate = _resolve_book_author(plugin, outline, batch_items)
    return candidate if current is None else current


def _extract_retry_target(item: Any) -> _RetryTarget:
    """Normalise a ``FailedNovel`` object, tuple ``(id, key, extra)``, or mapping."""
    row_id: int | None = None
    source_key = ""
    title: str | None = None
    extra_raw: Any = None

    if isinstance(item, (tuple, list)):
        if len(item) >= 3:
            row_id, source_key, extra_raw = item[0], str(item[1] or ""), item[2]
        elif len(item) == 2:
            row_id, source_key = item[0], str(item[1] or "")
    elif isinstance(item, Mapping):
        row_id = item.get("id")
        source_key = str(item.get("source_key") or "")
        title = item.get("title")
        extra_raw = item.get("extra")
    else:
        row_id = getattr(item, "id", None)
        source_key = str(getattr(item, "source_key", "") or "")
        title = getattr(item, "title", None)
        extra_raw = getattr(item, "extra", None)

    extra = dict(extra_raw) if isinstance(extra_raw, Mapping) else None
    book_id_raw = extra.get("book_id") if extra else None
    chapter_id_raw = extra.get("chapter_id") if extra else None
    book_id = str(book_id_raw).strip() if book_id_raw is not None and str(book_id_raw).strip() else None
    chapter_id = (
        str(chapter_id_raw).strip() if chapter_id_raw is not None and str(chapter_id_raw).strip() else None
    )

    cleaned_key = source_key.strip()
    if "/" in cleaned_key:
        split_book, split_chapter = cleaned_key.split("/", 1)
        book_id = book_id or (split_book.strip() or None)
        chapter_id = chapter_id or (split_chapter.strip() or None)
    elif cleaned_key and book_id is None and chapter_id is None:
        book_id = cleaned_key

    return _RetryTarget(
        row_id=int(row_id) if row_id is not None else None,
        source_key=cleaned_key,
        book_id=book_id,
        chapter_id=chapter_id,
        title=str(title) if title else None,
        extra=extra,
    )


async def _invoke_fetch_chapter(
    plugin: BookChapterSource,
    book_key: str,
    chapter_key: str,
    runtime: SourceRuntimeConfig,
    creds: Sequence[SourceCredentialRecord],
    *,
    password: str | None = None,
) -> ExternalChapter:
    """Invoke ``plugin.fetch_chapter`` using the standard ``BookChapterSource`` signature."""
    if password is not None:
        return await plugin.fetch_chapter(book_key, chapter_key, runtime, creds, password=password)
    return await plugin.fetch_chapter(book_key, chapter_key, runtime, creds)


def _unlink_paths(paths: Sequence[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


__all__ = [
    "DEFAULT_BOOK_BATCH_SIZE",
    "BookIngestOutcome",
    "BookOutcomeAccumulator",
    "load_source_runtime_and_creds",
]
