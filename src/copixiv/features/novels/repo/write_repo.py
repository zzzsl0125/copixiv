"""Novel write repository and combined read+write repository facade.

Each write mode is an explicit method (``refresh_passive_metadata``,
``persist_downloaded_novels``, ``apply_source_sync``) instead of string
whitelists. All cross-source matching is strictly keyed by
``(source, source_key)``; ``body_locked`` protects body-derived columns.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import BigInteger, Text, and_, any_, bindparam, func, or_, select, tuple_, update
from sqlalchemy import delete as _delete
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from copixiv.core.draft import NovelDraft
from copixiv.core.exceptions import NotFoundError
from copixiv.core.text import normalize_tag
from copixiv.core.time import parse_pixiv_time
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.novel_snapshot import fetch_folded_sources
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.log import logger

from .read_repo import SQLAlchemyNovelReadRepository

# Passive metadata-only refreshes skip UPDATE when only likes/views churned insignificantly.
_MIN_PASSIVE_LIKE_DELTA = 5
_NOISE_ONLY_FIELDS = frozenset({"views", "likes"})

BATCH_METADATA_COLUMNS = frozenset(
    {
        "author_id",
        "series_id",
        "series_index",
    }
)


def _require_source(raw: str | None) -> str:
    source = (raw or "").strip()
    if not source:
        raise ValueError("NovelDraft missing source")
    return source


def _normalize_create_time(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        return parse_pixiv_time(value)
    return value


def _set_if_changed(obj: models.Novel, changes: dict[str, Any], field: str, value: Any) -> None:
    if getattr(obj, field) != value:
        changes[field] = value


def merge_upstream_tags(
    existing_tags: Sequence[str] | None,
    incoming_tags: Iterable[str] | None,
    removed_tags: Sequence[str] | None = None,
    *,
    tag_resolver: TagAliasResolver | None = None,
) -> list[str] | None:
    """Merge upstream *incoming_tags* into *existing_tags*, honoring *removed_tags* tombstones.

    Returns the new sorted tag list if at least one new tag should be added,
    or ``None`` when no tags change.
    """
    if not incoming_tags:
        return None
    current_list = [t for t in (existing_tags or ()) if t]
    current_lower = {normalize_tag(t) for t in current_list if normalize_tag(t)}
    tombstones: set[str] = {normalize_tag(r) for r in (removed_tags or ()) if normalize_tag(r)}
    if tombstones and tag_resolver is not None:
        tombstones |= {normalize_tag(t) for t in tag_resolver.resolve_set(tombstones) if normalize_tag(t)}

    added: dict[str, str] = {}
    for raw in incoming_tags:
        norm = normalize_tag(raw)
        if not norm or norm in tombstones or norm in current_lower or norm in added:
            continue
        added[norm] = raw
    if not added:
        return None
    return sorted(set(current_list) | set(added.values()))


class SQLAlchemyNovelWriteRepository:
    """Write repository for novel upserts, deletes, and tag/metadata mutations."""

    def __init__(self, session: Session):
        self.session = session

    def refresh_passive_metadata(self, drafts: Sequence[NovelDraft]) -> int:
        """Refresh listing metadata for existing novels without touching local body/EPUB state."""
        if not drafts:
            return 0

        resolved_parents = self._resolve_parents(drafts)
        tag_resolver = TagAliasResolver(self.session)
        tags_list = [tag_resolver.resolve_set(draft.tags or []) for draft in drafts]
        _, existing_by_key = self._fetch_existing_novels(drafts)

        updated_count = 0
        for idx, draft in enumerate(drafts):
            source = _require_source(draft.source)
            if not draft.source_key:
                continue
            existing = existing_by_key.get((source, str(draft.source_key)))
            if existing is None:
                continue

            author_id, series_id = resolved_parents[idx]
            incoming_tags = tags_list[idx]
            merged_tags = merge_upstream_tags(
                existing.tags,
                incoming_tags,
                existing.removed_tags,
                tag_resolver=tag_resolver,
            )
            tags_changed = merged_tags is not None

            changes: dict[str, Any] = {}
            _set_if_changed(existing, changes, "title", draft.title)
            _set_if_changed(existing, changes, "likes", int(draft.likes))
            _set_if_changed(existing, changes, "views", int(draft.views))
            if not bool(existing.body_locked):
                _set_if_changed(existing, changes, "char_count", int(draft.char_count))
            if existing.author_id is None and author_id is not None:
                changes["author_id"] = author_id
            if existing.series_id is None and series_id is not None:
                changes["series_id"] = series_id
            if existing.series_index is None and draft.series_index is not None:
                changes["series_index"] = int(draft.series_index)

            if not tags_changed and set(changes) <= _NOISE_ONLY_FIELDS:
                like_delta = abs(int(changes.get("likes", existing.likes)) - int(existing.likes))
                if like_delta < _MIN_PASSIVE_LIKE_DELTA:
                    continue

            if not changes and not tags_changed:
                continue
            for key, value in changes.items():
                setattr(existing, key, value)
            if merged_tags is not None:
                existing.tags = merged_tags
            updated_count += 1

        if updated_count:
            self.session.flush()
        logger.info(f"refresh_passive_metadata: {updated_count} updated (out of {len(drafts)})")
        return 0

    def persist_downloaded_novels(
        self,
        drafts: Sequence[NovelDraft],
        *,
        sync_parents: bool = False,
        sync_series_index: bool = False,
        sync_create_time: bool = False,
    ) -> int:
        """Insert newly downloaded novels or update existing rows by ``(source, source_key)``.

        Respects ``body_locked`` on ``path``, ``char_count``, ``has_epub``, and
        ``file_missing``. Empty ``path`` and ``None`` EPUB flags leave existing
        values untouched.
        """
        if not drafts:
            return 0

        resolved_parents = self._resolve_parents(drafts)
        tag_resolver = TagAliasResolver(self.session)
        tags_list = [tag_resolver.resolve_set(draft.tags or []) for draft in drafts]
        existing_by_id, existing_by_key = self._fetch_existing_novels(drafts)

        new_ids: list[int] = []
        max_explicit_id: int | None = None

        for idx, draft in enumerate(drafts):
            source = _require_source(draft.source)
            skey = str(draft.source_key) if draft.source_key else None
            author_id, series_id = resolved_parents[idx]
            incoming_tags = tags_list[idx]
            create_time = _normalize_create_time(draft.create_time)
            series_index = int(draft.series_index) if draft.series_index is not None else None

            existing = existing_by_key.get((source, skey)) if skey else None
            if existing is None and not skey and draft.id is not None:
                cand = existing_by_id.get(int(draft.id))
                if cand is not None and str(cand.source) == source:
                    existing = cand

            if existing is not None:
                locked = bool(existing.body_locked)
                changes: dict[str, Any] = {}
                _set_if_changed(existing, changes, "title", draft.title)
                _set_if_changed(existing, changes, "likes", int(draft.likes))
                _set_if_changed(existing, changes, "views", int(draft.views))
                if not locked:
                    _set_if_changed(existing, changes, "char_count", int(draft.char_count))
                    if draft.path:
                        _set_if_changed(existing, changes, "path", draft.path)
                    if draft.has_epub is not None:
                        _set_if_changed(existing, changes, "has_epub", bool(draft.has_epub))
                    if draft.file_missing is not None:
                        _set_if_changed(existing, changes, "file_missing", bool(draft.file_missing))

                if sync_parents:
                    if author_id is not None:
                        _set_if_changed(existing, changes, "author_id", author_id)
                    if series_id is not None:
                        _set_if_changed(existing, changes, "series_id", series_id)
                else:
                    if existing.author_id is None and author_id is not None:
                        changes["author_id"] = author_id
                    if existing.series_id is None and series_id is not None:
                        changes["series_id"] = series_id

                if series_index is not None and (sync_series_index or existing.series_index is None):
                    _set_if_changed(existing, changes, "series_index", series_index)

                if create_time is not None and (sync_create_time or existing.create_time is None):
                    _set_if_changed(existing, changes, "create_time", create_time)

                for key, value in changes.items():
                    setattr(existing, key, value)

                merged_tags = merge_upstream_tags(
                    existing.tags,
                    incoming_tags,
                    existing.removed_tags,
                    tag_resolver=tag_resolver,
                )
                if merged_tags is not None:
                    existing.tags = merged_tags
                continue

            if not skey:
                raise ValueError(f"NovelDraft missing source_key for source={source!r}")

            row_kwargs: dict[str, Any] = {
                "source": source,
                "source_key": skey,
                "title": draft.title,
                "author_id": author_id,
                "series_id": series_id,
                "series_index": series_index,
                "path": draft.path or None,
                "likes": int(draft.likes),
                "views": int(draft.views),
                "char_count": int(draft.char_count),
                "create_time": create_time or datetime.now(UTC),
                "tags": sorted(incoming_tags),
            }
            if draft.has_epub is not None:
                row_kwargs["has_epub"] = bool(draft.has_epub)
            if draft.file_missing is not None:
                row_kwargs["file_missing"] = bool(draft.file_missing)

            used_explicit_id = False
            if draft.id is not None and int(draft.id) not in existing_by_id:
                row_kwargs["id"] = int(draft.id)
                used_explicit_id = True

            new_novel = models.Novel(**row_kwargs)
            self.session.add(new_novel)
            self.session.flush()
            assigned_id = int(new_novel.id)
            if used_explicit_id:
                max_explicit_id = (
                    assigned_id if max_explicit_id is None else max(max_explicit_id, assigned_id)
                )
            existing_by_id[assigned_id] = new_novel
            existing_by_key[(source, skey)] = new_novel
            new_ids.append(assigned_id)

        self.session.flush()
        if max_explicit_id is not None:
            EntityResolver(self.session).sync_sequence("novel", "id", max_explicit_id + 1)

        logger.info(f"persist_downloaded_novels: {len(new_ids)} new (out of {len(drafts)} total)")
        return len(new_ids)

    def apply_source_sync(self, draft: NovelDraft, *, update_series_index: bool = False) -> None:
        """Apply a single-row upstream metadata sync without touching ``has_epub``/``file_missing``."""
        resolved_parents = self._resolve_parents([draft])
        tag_resolver = TagAliasResolver(self.session)
        tags_list = [tag_resolver.resolve_set(draft.tags or [])]
        existing_by_id, existing_by_key = self._fetch_existing_novels([draft])

        source = _require_source(draft.source)
        skey = str(draft.source_key) if draft.source_key else None
        existing = existing_by_key.get((source, skey)) if skey else None
        if existing is None and draft.id is not None:
            cand = existing_by_id.get(int(draft.id))
            if cand is not None and str(cand.source) == source:
                existing = cand
        if existing is None:
            raise NotFoundError(f"Novel {draft.id or skey} not found")

        author_id, series_id = resolved_parents[0]
        incoming_tags = tags_list[0]
        create_time = _normalize_create_time(draft.create_time)
        series_index = int(draft.series_index) if draft.series_index is not None else None

        changes: dict[str, Any] = {}
        _set_if_changed(existing, changes, "title", draft.title)
        _set_if_changed(existing, changes, "likes", int(draft.likes))
        _set_if_changed(existing, changes, "views", int(draft.views))
        _set_if_changed(existing, changes, "author_id", author_id)
        _set_if_changed(existing, changes, "series_id", series_id)
        if not bool(existing.body_locked):
            _set_if_changed(existing, changes, "char_count", int(draft.char_count))
            if existing.path is None and draft.path:
                changes["path"] = draft.path
        if create_time is not None:
            _set_if_changed(existing, changes, "create_time", create_time)
        if update_series_index:
            _set_if_changed(existing, changes, "series_index", series_index)
        elif existing.series_index is None and series_index is not None:
            changes["series_index"] = series_index

        for key, value in changes.items():
            setattr(existing, key, value)
        merged_tags = merge_upstream_tags(
            existing.tags,
            incoming_tags,
            existing.removed_tags,
            tag_resolver=tag_resolver,
        )
        if merged_tags is not None:
            existing.tags = merged_tags
        self.session.flush()

    def _resolve_parents(self, drafts: Sequence[NovelDraft]) -> list[tuple[int | None, int | None]]:
        """Resolve author and series FKs via ``EntityResolver`` when source keys are present."""
        resolver = EntityResolver(self.session)
        resolved: list[tuple[int | None, int | None]] = []
        for draft in drafts:
            source = _require_source(draft.source)
            if draft.author_source_key:
                author_id: int | None = resolver.resolve_author(
                    source,
                    str(draft.author_source_key),
                    name=draft.author_name,
                )
            elif draft.author_id is not None and int(draft.author_id) > 0:
                author_id = int(draft.author_id)
            else:
                author_id = None

            if draft.series_source_key:
                series_id: int | None = resolver.resolve_series(
                    source,
                    str(draft.series_source_key),
                    name=draft.series_name,
                    author_id=author_id,
                    overwrite_author=False,
                )
            elif draft.series_id is not None and int(draft.series_id) > 0:
                series_id = int(draft.series_id)
            else:
                series_id = None

            resolved.append((author_id, series_id))
        return resolved

    def _resolve_tag_aliases(self, drafts: Sequence[NovelDraft]) -> list[set[str]]:
        resolver = TagAliasResolver(self.session)
        return [resolver.resolve_set(draft.tags or []) for draft in drafts]

    def _fetch_existing_novels(
        self,
        drafts: Sequence[NovelDraft],
    ) -> tuple[dict[int, models.Novel], dict[tuple[str, str], models.Novel]]:
        by_id: dict[int, models.Novel] = {}
        by_key: dict[tuple[str, str], models.Novel] = {}

        all_ids = [int(d.id) for d in drafts if d.id is not None]
        if all_ids:
            rows = (
                self.session.execute(select(models.Novel).where(models.Novel.id == any_(cast(Any, all_ids))))
                .scalars()
                .all()
            )
            for row in rows:
                by_id[int(row.id)] = row
                by_key[(str(row.source), str(row.source_key))] = row

        pairs = [(_require_source(d.source), str(d.source_key)) for d in drafts if d.source_key]
        if pairs:
            rows = (
                self.session.execute(
                    select(models.Novel).where(
                        tuple_(models.Novel.source, models.Novel.source_key).in_(pairs)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                by_id[int(row.id)] = row
                by_key[(str(row.source), str(row.source_key))] = row

        return by_id, by_key

    def get_parent_ids(self, novel_ids: set[int]) -> tuple[set[int], set[int]]:
        """Return ``(author_ids, series_ids)`` currently stored for *novel_ids*."""
        if not novel_ids:
            return set(), set()
        rows = self.session.execute(
            select(models.Novel.author_id, models.Novel.series_id).where(
                models.Novel.id == any_(cast(Any, list(novel_ids)))
            )
        ).all()
        authors = {aid for aid, _ in rows if aid is not None}
        series = {sid for _, sid in rows if sid is not None}
        return authors, series

    def _cleanup_failed_novels(self, source_key_pairs: list[tuple[str, str]]) -> None:
        if not source_key_pairs:
            return
        for i in range(0, len(source_key_pairs), 5000):
            pair_chunk = source_key_pairs[i : i + 5000]
            self.session.execute(
                _delete(models.FailedNovel).where(
                    tuple_(models.FailedNovel.source, models.FailedNovel.source_key).in_(pair_chunk)
                )
            )

    def delete(self, novel_id: int) -> tuple[bool, str | None]:
        """Delete a novel row and clean its ``failed_novel`` ledger entries."""
        row = self.session.execute(
            _delete(models.Novel)
            .where(models.Novel.id == novel_id)
            .returning(
                models.Novel.path,
                models.Novel.source,
                models.Novel.source_key,
                models.Novel.series_id,
            )
        ).one_or_none()
        if row is None:
            return False, None
        if row.source and row.source_key:
            self.session.execute(
                _delete(models.FailedNovel).where(
                    and_(
                        models.FailedNovel.source == row.source,
                        models.FailedNovel.source_key == row.source_key,
                    )
                )
            )
        engine_delta.record_novel_deletes(self.session, [novel_id])
        if row.series_id is not None:
            engine_delta.record_series_dirty(self.session, [row.series_id])
        self.session.flush()
        return True, row.path

    def toggle_favourite(self, novel_id: int) -> None:
        result = self.session.execute(
            update(models.Novel)
            .where(models.Novel.id == novel_id)
            .values(is_favourite=~models.Novel.is_favourite)
            .returning(models.Novel.is_favourite)
        ).scalar_one_or_none()
        if result is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        engine_delta.record_novel_upserts(self.session, [novel_id])

    def toggle_series_favourite(self, series_id: int) -> bool:
        """Toggle favourite state for every chapter in *series_id*."""
        rows = self.session.execute(
            select(models.Novel.id, models.Novel.is_favourite).where(models.Novel.series_id == series_id)
        ).all()
        if not rows:
            raise NotFoundError(f"Series {series_id} not found")
        target = not any(bool(fav) for _, fav in rows)
        self.session.execute(
            update(models.Novel).where(models.Novel.series_id == series_id).values(is_favourite=target)
        )
        engine_delta.record_novel_upserts(self.session, [int(nid) for nid, _ in rows])
        engine_delta.record_series_dirty(self.session, [series_id])
        self.session.flush()
        return target

    def delete_series(self, series_id: int) -> tuple[int, list[str]]:
        """Delete all chapters + series row for *series_id*; return ``(deleted_count, stored_paths)``."""
        rows = self.session.execute(
            _delete(models.Novel)
            .where(models.Novel.series_id == series_id)
            .returning(
                models.Novel.id,
                models.Novel.path,
                models.Novel.source,
                models.Novel.source_key,
            )
        ).all()
        deleted_ids = [int(row.id) for row in rows]
        source_key_pairs = [(row.source, row.source_key) for row in rows if row.source and row.source_key]
        self._cleanup_failed_novels(source_key_pairs)
        self.session.execute(_delete(models.Series).where(models.Series.series_id == series_id))
        if deleted_ids:
            engine_delta.record_novel_deletes(self.session, deleted_ids)
        engine_delta.record_series_dirty(self.session, [series_id])
        self.session.flush()
        paths = [row.path for row in rows if row.path]
        return len(deleted_ids), paths

    def expand_series_ids(
        self,
        novel_ids: Sequence[int],
        *,
        folded_sources: Collection[str] | None = None,
    ) -> list[int]:
        """Expand *novel_ids* to sibling chapters for series whose source has folding enabled."""
        unique_ids = sorted({int(nid) for nid in novel_ids})
        if not unique_ids:
            return []
        effective_folded = (
            fetch_folded_sources(self.session) if folded_sources is None else frozenset(folded_sources)
        )
        if not effective_folded:
            return unique_ids
        series_ids = [
            int(sid)
            for sid in self.session.execute(
                select(models.Novel.series_id)
                .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
                .where(
                    models.Novel.id == any_(cast(Any, unique_ids)),
                    models.Novel.series_id.isnot(None),
                    func.coalesce(models.Series.source, models.Novel.source).in_(sorted(effective_folded)),
                )
                .distinct()
            )
            .scalars()
            .all()
            if sid is not None
        ]
        if not series_ids:
            return unique_ids
        chapter_ids = [
            int(nid)
            for nid in self.session.execute(
                select(models.Novel.id).where(models.Novel.series_id.in_(series_ids))
            )
            .scalars()
            .all()
        ]
        return sorted(set(unique_ids) | set(chapter_ids))

    def update_epub_flags(
        self,
        novel_ids: list[int],
        *,
        has_epub: bool | None = None,
        file_missing: bool | None = None,
    ) -> None:
        """Batch-update ``has_epub`` and/or ``file_missing`` booleans on *novel_ids*."""
        if not novel_ids:
            return
        values: dict[str, bool] = {}
        if has_epub is not None:
            values["has_epub"] = bool(has_epub)
        if file_missing is not None:
            values["file_missing"] = bool(file_missing)
        if not values:
            return
        self.session.execute(
            update(models.Novel).where(models.Novel.id == any_(cast(Any, novel_ids))).values(**values)
        )
        engine_delta.record_novel_upserts(self.session, novel_ids)

    def update_metadata(self, novel_id: int, values: dict[str, Any]) -> None:
        """Single-row metadata update for card editing."""
        novel = self.session.get(models.Novel, novel_id)
        if novel is None:
            return
        for field, value in values.items():
            setattr(novel, field, value)
        self.session.flush()

    def delete_many(self, novel_ids: list[int]) -> tuple[int, list[str]]:
        """Delete many novels and return ``(deleted_count, stored_paths)``."""
        if not novel_ids:
            return 0, []
        rows = self.session.execute(
            _delete(models.Novel)
            .where(models.Novel.id == any_(cast(Any, novel_ids)))
            .returning(
                models.Novel.id,
                models.Novel.path,
                models.Novel.source,
                models.Novel.source_key,
                models.Novel.series_id,
            )
        ).all()
        deleted_ids = [row.id for row in rows]
        deleted_series_ids = {int(row.series_id) for row in rows if row.series_id is not None}
        deleted_series_sources = {
            int(row.series_id): str(row.source) for row in rows if row.series_id is not None and row.source
        }
        source_key_pairs = [(row.source, row.source_key) for row in rows if row.source and row.source_key]
        self._cleanup_failed_novels(source_key_pairs)
        if deleted_ids:
            engine_delta.record_novel_deletes(self.session, deleted_ids)
        if deleted_series_ids:
            engine_delta.record_series_dirty(
                self.session,
                deleted_series_ids,
                series_sources=deleted_series_sources,
            )
        self.session.flush()
        paths = [row.path for row in rows if row.path]
        return len(deleted_ids), paths

    def _expire_cached_novel_tags(self, novel_ids: Sequence[int]) -> None:
        for nid in novel_ids:
            cached = self.session.identity_map.get((models.Novel, (int(nid),), None))
            if cached is not None:
                self.session.expire(cached, ["tags", "removed_tags"])

    def add_tags_to_novels(self, novel_ids: list[int], tags: set[str]) -> int:
        """Case-insensitively add *tags* to every listed novel and clear matching tombstones."""
        if not novel_ids or not tags:
            return 0
        unique_ids = sorted({int(nid) for nid in novel_ids})
        norm_tags = sorted({normalize_tag(t) for t in tags if t and normalize_tag(t)})
        if not norm_tags:
            return 0

        stmt = sa_text(
            """
            UPDATE novel
            SET
                tags = COALESCE((
                    SELECT array_agg(val ORDER BY val)
                    FROM (
                        SELECT DISTINCT ON (lower(x)) x AS val
                        FROM unnest(array_cat(novel.tags, :tag_names)) AS x
                        ORDER BY lower(x), (x = ANY(:tag_names)) DESC, (x = lower(x)) DESC, x
                    ) sub
                ), '{}'::text[]),
                removed_tags = COALESCE((
                    SELECT array_agg(r ORDER BY r)
                    FROM unnest(novel.removed_tags) AS r
                    WHERE lower(r) <> ALL(:tag_names)
                ), '{}'::text[])
            WHERE novel.id = ANY(:novel_ids)
              AND (
                EXISTS (
                    SELECT 1 FROM unnest(:tag_names) AS tl
                    WHERE NOT EXISTS (
                        SELECT 1 FROM unnest(novel.tags) AS et
                        WHERE lower(et) = tl
                    )
                )
                OR EXISTS (
                    SELECT 1 FROM unnest(novel.removed_tags) AS rt
                    WHERE lower(rt) = ANY(:tag_names)
                )
              )
            RETURNING novel.id
            """
        ).bindparams(
            bindparam("novel_ids", value=unique_ids, type_=ARRAY(BigInteger)),
            bindparam("tag_names", value=norm_tags, type_=ARRAY(Text)),
        )
        changed = [int(nid) for nid in self.session.execute(stmt).scalars().all()]
        if changed:
            self._expire_cached_novel_tags(changed)
            engine_delta.record_novel_upserts(self.session, changed)
        return len(changed)

    def filter_ids_by_source(self, novel_ids: list[int], sources: set[str]) -> list[int]:
        if not novel_ids or not sources:
            return []
        stmt = (
            select(models.Novel.id)
            .where(
                models.Novel.id == any_(cast(Any, novel_ids)),
                models.Novel.source.in_(sorted(sources)),
            )
            .order_by(models.Novel.id)
        )
        return list(self.session.execute(stmt).scalars().all())

    def update_metadata_many(
        self,
        novel_ids: list[int],
        values: dict[str, Any],
        *,
        only_where_null: str | None = None,
    ) -> int:
        """Set-based batch metadata update returning affected row count."""
        if not novel_ids or not values:
            return 0
        for field in values:
            if field not in BATCH_METADATA_COLUMNS:
                raise ValueError(f"不支持的批量元数据字段: {field}")
        if only_where_null is not None and (
            only_where_null not in BATCH_METADATA_COLUMNS or only_where_null not in values
        ):
            raise ValueError(f"only_where_null 必须是 values 里的批量元数据列: {only_where_null}")

        changed_conditions = [
            getattr(models.Novel, field).is_distinct_from(value) for field, value in values.items()
        ]
        conditions = [
            models.Novel.id == any_(cast(Any, novel_ids)),
            or_(*changed_conditions),
        ]
        if only_where_null is not None:
            conditions.append(getattr(models.Novel, only_where_null).is_(None))

        old_series_ids = {
            int(sid)
            for sid in self.session.execute(
                select(models.Novel.series_id)
                .where(*conditions, models.Novel.series_id.isnot(None))
                .distinct()
            )
            .scalars()
            .all()
            if sid is not None
        }

        changed = list(
            self.session.execute(
                update(models.Novel).where(*conditions).values(**values).returning(models.Novel.id)
            )
            .scalars()
            .all()
        )
        if changed:
            engine_delta.record_novel_upserts(self.session, changed)
            dirty_sids = set(old_series_ids)
            if isinstance(values.get("series_id"), int):
                dirty_sids.add(int(values["series_id"]))
            if dirty_sids:
                engine_delta.record_series_dirty(self.session, dirty_sids)
        return len(changed)

    def remove_tags_from_novels(
        self,
        novel_ids: list[int],
        tags: set[str],
        *,
        tombstone_all: bool = False,
    ) -> int:
        """Case-insensitively remove *tags* from every listed novel and record tombstones."""
        if not novel_ids or not tags:
            return 0
        unique_ids = sorted({int(nid) for nid in novel_ids})
        norm_tags = sorted({normalize_tag(t) for t in tags if t and normalize_tag(t)})
        if not norm_tags:
            return 0

        stmt = sa_text(
            """
            UPDATE novel
            SET
                tags = COALESCE((
                    SELECT array_agg(val ORDER BY val)
                    FROM (
                        SELECT DISTINCT ON (lower(et)) et AS val
                        FROM unnest(novel.tags) AS et
                        WHERE lower(et) <> ALL(:tag_lowers)
                        ORDER BY lower(et), (et = lower(et)) DESC, et
                    ) sub
                ), '{}'::text[]),
                removed_tags = COALESCE((
                    SELECT array_agg(rt ORDER BY rt)
                    FROM (
                        SELECT DISTINCT lower(r) AS rt
                        FROM unnest(novel.removed_tags) AS r
                        UNION
                        SELECT DISTINCT lower(et) AS rt
                        FROM unnest(novel.tags) AS et
                        WHERE lower(et) = ANY(:tag_lowers)
                    ) sub
                ), '{}'::text[])
            WHERE novel.id = ANY(:novel_ids)
              AND EXISTS (
                  SELECT 1 FROM unnest(novel.tags) AS et
                  WHERE lower(et) = ANY(:tag_lowers)
              )
            RETURNING novel.id
            """
        ).bindparams(
            bindparam("novel_ids", value=unique_ids, type_=ARRAY(BigInteger)),
            bindparam("tag_lowers", value=norm_tags, type_=ARRAY(Text)),
        )
        changed = [int(nid) for nid in self.session.execute(stmt).scalars().all()]
        if tombstone_all:
            tomb_stmt = sa_text(
                """
                UPDATE novel
                SET removed_tags = COALESCE((
                    SELECT array_agg(rt ORDER BY rt)
                    FROM (
                        SELECT DISTINCT lower(r) AS rt
                        FROM unnest(array_cat(novel.removed_tags, :tag_lowers)) AS r
                    ) sub
                ), '{}'::text[])
                WHERE novel.id = ANY(:novel_ids)
                  AND EXISTS (
                      SELECT 1 FROM unnest(:tag_lowers) AS tl
                      WHERE NOT EXISTS (
                          SELECT 1 FROM unnest(novel.removed_tags) AS rt
                          WHERE lower(rt) = tl
                      )
                  )
                RETURNING novel.id
                """
            ).bindparams(
                bindparam("novel_ids", value=unique_ids, type_=ARRAY(BigInteger)),
                bindparam("tag_lowers", value=norm_tags, type_=ARRAY(Text)),
            )
            tomb_changed = [int(nid) for nid in self.session.execute(tomb_stmt).scalars().all()]
            if tomb_changed:
                self._expire_cached_novel_tags(tomb_changed)
        if changed:
            self._expire_cached_novel_tags(changed)
            engine_delta.record_novel_upserts(self.session, changed)
        return len(changed)


class SQLAlchemyNovelRepository(
    SQLAlchemyNovelReadRepository,
    SQLAlchemyNovelWriteRepository,
):
    """Facade: read + write halves of the novel repository."""
