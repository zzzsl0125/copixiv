"""Novel write repository and combined read+write repository facade."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import and_, any_, func, or_, select, tuple_, update
from sqlalchemy import delete as _delete
from sqlalchemy.orm import Session

from copixiv.core.draft import NovelDraft
from copixiv.core.exceptions import NotFoundError
from copixiv.core.models import SOURCE_PIXIV
from copixiv.core.time import parse_pixiv_time
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.novel_snapshot import fetch_folded_sources
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.log import logger

from .read_repo import SQLAlchemyNovelReadRepository

# Passive metadata-only refreshes skip UPDATE when nothing meaningful changed.
_MIN_PASSIVE_LIKE_DELTA = 5
_NOISE_ONLY_FIELDS = frozenset({"views", "likes"})
_VALID_NOVEL_FIELDS = frozenset(c.name for c in models.Novel.__table__.c)

# ``update_metadata_many`` allowed columns (author + series metadata edit).
BATCH_METADATA_COLUMNS = frozenset(
    {
        "author_id",
        "series_id",
        "series_index",
    }
)


class SQLAlchemyNovelWriteRepository:
    """Write repository for novel upserts, deletes, and tag/metadata mutations."""

    def __init__(self, session: Session):
        self.session = session

    def upsert_novels(self, novels: list[NovelDraft], force_update: list[str] | None = None) -> int:
        """Insert or update novels by ``(source, source_key)`` (or explicit ``id``) and sync tags."""
        if not novels:
            return 0

        novel_dicts: list[dict[str, Any]] = [dict(n.__dict__) for n in novels]
        force_update = list(force_update or [])

        self._resolve_parents(novel_dicts)
        novel_tags_list = self._resolve_tag_aliases(novel_dicts)
        existing_by_id, existing_by_key = self._fetch_existing_novels(novel_dicts)
        new_ids = self._upsert_rows(
            novel_dicts,
            existing_by_id,
            existing_by_key,
            force_update,
            novel_tags_list,
        )
        return len(new_ids)

    def _resolve_parents(self, novels: list[dict[str, Any]]) -> None:
        """Resolve author and series parent rows via :class:`EntityResolver`."""
        resolver = EntityResolver(self.session)
        for n in novels:
            source = str(n.get("source") or SOURCE_PIXIV)
            a_key = n.get("author_source_key")
            a_id = n.get("author_id")
            a_name = n.get("author_name")
            preferred_aid = int(a_id) if a_id is not None and int(a_id) > 0 else None
            if a_key:
                n["author_id"] = resolver.resolve_author(
                    source,
                    str(a_key),
                    name=a_name,
                    preferred_id=preferred_aid,
                )
            elif preferred_aid is not None:
                n["author_id"] = resolver.ensure_author_id(
                    preferred_aid,
                    source=source,
                    source_key=str(preferred_aid),
                    name=a_name,
                )
            else:
                n["author_id"] = None

            s_key = n.get("series_source_key")
            s_id = n.get("series_id")
            s_name = n.get("series_name")
            preferred_sid = int(s_id) if s_id is not None and int(s_id) > 0 else None
            if s_key:
                n["series_id"] = resolver.resolve_series(
                    source,
                    str(s_key),
                    name=s_name,
                    author_id=n["author_id"],
                    preferred_id=preferred_sid,
                    overwrite_author=False,
                )
            elif preferred_sid is not None:
                n["series_id"] = resolver.ensure_series_id(
                    preferred_sid,
                    source=source,
                    source_key=str(preferred_sid),
                    name=s_name,
                    author_id=n["author_id"],
                    overwrite_author=False,
                )
            else:
                n["series_id"] = None

    def _resolve_tag_aliases(self, novels: list[dict[str, Any]]) -> list[set[str]]:
        resolver = TagAliasResolver(self.session)
        out: list[set[str]] = []
        for n in novels:
            raw_tags = n.pop("tags", None) or []
            out.append(resolver.resolve_set(raw_tags))
        return out

    def _fetch_existing_novels(
        self,
        novels: list[dict[str, Any]],
    ) -> tuple[dict[int, models.Novel], dict[tuple[str, str], models.Novel]]:
        by_id: dict[int, models.Novel] = {}
        by_key: dict[tuple[str, str], models.Novel] = {}

        all_ids = [int(n["id"]) for n in novels if n.get("id") is not None]
        if all_ids:
            rows = (
                self.session.execute(select(models.Novel).where(models.Novel.id == any_(cast(Any, all_ids))))
                .scalars()
                .all()
            )
            for row in rows:
                by_id[int(row.id)] = row
                by_key[(str(row.source), str(row.source_key))] = row

        pairs = [
            (str(n.get("source") or SOURCE_PIXIV), str(n["source_key"]))
            for n in novels
            if n.get("source_key")
        ]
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

    def _upsert_rows(
        self,
        novels: list[dict[str, Any]],
        existing_by_id: dict[int, models.Novel],
        existing_by_key: dict[tuple[str, str], models.Novel],
        force_update: list[str],
        novel_tags_list: list[set[str]],
    ) -> list[int]:
        """Insert new or update existing novel rows with merged tags."""
        normalized_force = {
            {"like": "likes", "view": "views", "text": "char_count"}.get(f, f) for f in force_update
        }
        update_fields_set = {
            "likes",
            "views",
            "title",
            "char_count",
            "has_epub",
            "file_missing",
            *normalized_force,
        }

        new_ids: list[int] = []
        max_explicit_id: int | None = None

        for idx, novel in enumerate(novels):
            source = str(novel.get("source") or SOURCE_PIXIV)
            raw_key = novel.get("source_key")
            raw_id = novel.get("id")
            nid = int(raw_id) if raw_id is not None else None
            skey = str(raw_key) if raw_key is not None else (str(nid) if nid is not None else None)

            existing = existing_by_key.get((source, skey)) if skey else None
            if existing is None and nid is not None:
                existing = existing_by_id.get(nid)

            filtered = {k: v for k, v in novel.items() if k in _VALID_NOVEL_FIELDS}
            filtered["source"] = source
            if skey is not None:
                filtered["source_key"] = skey
            if filtered.get("has_epub") is None:
                filtered.pop("has_epub", None)
            if filtered.get("file_missing") is None:
                filtered.pop("file_missing", None)
            if "create_time" in filtered and isinstance(filtered["create_time"], str):
                filtered["create_time"] = parse_pixiv_time(filtered["create_time"])
            if filtered.get("create_time") is None:
                if existing is not None:
                    filtered.pop("create_time", None)
                else:
                    filtered["create_time"] = datetime.now(UTC)

            for int_field in ("id", "author_id", "series_id", "series_index", "likes", "views", "char_count"):
                if int_field in filtered and filtered[int_field] is not None:
                    filtered[int_field] = int(filtered[int_field])

            incoming_tags = novel_tags_list[idx]

            if existing is not None:
                filtered.pop("id", None)
                current_tags = set(existing.tags or [])
                tags_changed = bool(incoming_tags - current_tags)

                pending_changes = {
                    key: value
                    for key, value in filtered.items()
                    if ((getattr(existing, key, None) is None and value) or key in update_fields_set)
                    and getattr(existing, key, None) != value
                }

                if not normalized_force and not tags_changed and set(pending_changes) <= _NOISE_ONLY_FIELDS:
                    like_delta = abs(int(pending_changes.get("likes", existing.likes)) - int(existing.likes))
                    if like_delta < _MIN_PASSIVE_LIKE_DELTA:
                        continue

                for key, value in pending_changes.items():
                    setattr(existing, key, value)
                if tags_changed:
                    existing.tags = sorted(current_tags | incoming_tags)
            else:
                if "id" in filtered and (filtered["id"] is None or int(filtered["id"]) in existing_by_id):
                    filtered.pop("id")
                filtered["tags"] = sorted(incoming_tags)
                if not filtered.get("source_key"):
                    raise ValueError(f"NovelDraft missing source_key for source={source!r}")
                if filtered.get("path") == "":
                    filtered["path"] = None
                new_novel = models.Novel(**filtered)
                self.session.add(new_novel)
                self.session.flush()
                assigned_id = int(new_novel.id)
                if "id" in filtered:
                    max_explicit_id = (
                        assigned_id if max_explicit_id is None else max(max_explicit_id, assigned_id)
                    )
                existing_by_id[assigned_id] = new_novel
                existing_by_key[(source, str(new_novel.source_key))] = new_novel
                new_ids.append(assigned_id)

        self.session.flush()
        if max_explicit_id is not None:
            EntityResolver(self.session).sync_sequence("novel", "id", max_explicit_id + 1)

        logger.info(f"upsert_novels: {len(new_ids)} new (out of {len(novels)} total)")
        return new_ids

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

    def _cleanup_failed_novels(
        self,
        novel_ids: list[int],
        source_key_pairs: list[tuple[str, str]],
    ) -> None:
        if not novel_ids and not source_key_pairs:
            return
        if len(source_key_pairs) <= 5000:
            cond: Any = models.FailedNovel.novel_id == any_(cast(Any, novel_ids))
            if source_key_pairs:
                cond = or_(
                    cond,
                    tuple_(models.FailedNovel.source, models.FailedNovel.source_key).in_(source_key_pairs),
                )
            self.session.execute(_delete(models.FailedNovel).where(cond))
        else:
            self.session.execute(
                _delete(models.FailedNovel).where(models.FailedNovel.novel_id == any_(cast(Any, novel_ids)))
            )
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
        cond: Any = models.FailedNovel.novel_id == novel_id
        if row.source and row.source_key:
            cond = or_(
                cond,
                and_(
                    models.FailedNovel.source == row.source,
                    models.FailedNovel.source_key == row.source_key,
                ),
            )
        self.session.execute(_delete(models.FailedNovel).where(cond))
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
        self._cleanup_failed_novels(deleted_ids, source_key_pairs)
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

    # ---- batch operations ----------------------------------------------------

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
        self._cleanup_failed_novels(deleted_ids, source_key_pairs)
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

    def add_tags_to_novels(self, novel_ids: list[int], tags: set[str]) -> int:
        """Add *tags* to every listed novel."""
        if not novel_ids or not tags:
            return 0
        tag_names = sorted(set(tags))
        expr: Any = models.Novel.tags
        for t in tag_names:
            expr = func.array_append(func.array_remove(expr, t), t)
        changed = list(
            self.session.execute(
                update(models.Novel)
                .where(
                    models.Novel.id == any_(cast(Any, novel_ids)),
                    ~models.Novel.tags.contains(tag_names),
                )
                .values(tags=expr)
                .returning(models.Novel.id)
            )
            .scalars()
            .all()
        )
        if changed:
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

    def remove_tags_from_novels(self, novel_ids: list[int], tags: set[str]) -> int:
        """Remove *tags* from every listed novel."""
        if not novel_ids or not tags:
            return 0
        tag_names = sorted(set(tags))
        expr: Any = models.Novel.tags
        for t in tag_names:
            expr = func.array_remove(expr, t)
        changed = list(
            self.session.execute(
                update(models.Novel)
                .where(
                    models.Novel.id == any_(cast(Any, novel_ids)),
                    models.Novel.tags.overlap(tag_names),
                )
                .values(tags=expr)
                .returning(models.Novel.id)
            )
            .scalars()
            .all()
        )
        if changed:
            engine_delta.record_novel_upserts(self.session, changed)
        return len(changed)


class SQLAlchemyNovelRepository(
    SQLAlchemyNovelReadRepository,
    SQLAlchemyNovelWriteRepository,
):
    """Facade: read + write halves of the novel repository."""
