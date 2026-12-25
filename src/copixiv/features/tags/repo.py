"""Consolidated tag preference, alias, and suggestion repository."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, cast

from sqlalchemy import delete as _delete
from sqlalchemy import func, select
from sqlalchemy import text as sa_text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from copixiv.core.exceptions import ValidationError
from copixiv.core.text import normalize_tag
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.base import delete_by_id, reorder_rows
from copixiv.features.tags.suggestions import suggest_tag_aliases_from_counts
from copixiv.query_engine.adapter import RustNovelQueryEngine


class SQLAlchemyTagRepository:
    """Repository for tag preferences, aliases, and suggestions."""

    def __init__(
        self,
        session: Session,
        *,
        query_engine: RustNovelQueryEngine | None = None,
    ):
        self.session = session
        self._query_engine: RustNovelQueryEngine | None = (
            query_engine if query_engine is not None else session.info.get(engine_delta.SESSION_ENGINE_KEY)
        )

    # ------------------------------------------------------------------
    # Tag preferences (favourite / blocked)
    # ------------------------------------------------------------------

    def get_preferences(self) -> Sequence[Any]:
        stmt = select(models.TagPreference).order_by(
            models.TagPreference.sort_index,
            models.TagPreference.id,
        )
        return list(self.session.execute(stmt).scalars().all())

    def create_preference(self, pref_data: dict) -> Any:
        data = dict(pref_data)
        raw_tag = normalize_tag(str(data["tag"]))
        if not raw_tag:
            raise ValidationError("标签名称不能为空")
        alias_map = {normalize_tag(src): tgt for src, tgt in self.get_alias_map().items()}
        canonical_tag = alias_map.get(raw_tag, raw_tag)
        data["tag"] = canonical_tag
        existing_id = self.session.execute(
            select(models.TagPreference.id)
            .where(func.lower(models.TagPreference.tag) == canonical_tag.lower())
            .limit(1)
        ).scalar_one_or_none()
        if existing_id is not None:
            raise ValidationError("该标签偏好已存在")

        if data.get("sort_index") is None:
            data["sort_index"] = int(
                self.session.execute(
                    select(func.coalesce(func.max(models.TagPreference.sort_index), -1) + 1)
                ).scalar_one()
            )
        pref = models.TagPreference(**data)
        self.session.add(pref)
        self.session.flush()
        return pref

    def delete_preference(self, pref_id: int) -> bool:
        return delete_by_id(self.session, models.TagPreference, pref_id)

    def reorder_preferences(self, ids: list[int]) -> int:
        return reorder_rows(self.session, models.TagPreference, "sort_index", ids)

    # ------------------------------------------------------------------
    # Tag aliases
    # ------------------------------------------------------------------

    def get_aliases(self) -> Sequence[dict]:
        """Return all tag aliases with source/target as tag names."""
        rows = self.session.execute(
            select(
                models.TagAlias.id,
                models.TagAlias.source,
                models.TagAlias.target,
            ).order_by(models.TagAlias.id)
        ).all()
        return [{"id": row[0], "source": row[1], "target": row[2]} for row in rows]

    def get_alias_map(self) -> dict[str, str]:
        """Return ``{source_tag_name: target_tag_name}`` for all aliases."""
        rows = self.session.execute(select(models.TagAlias.source, models.TagAlias.target)).all()
        return {src: tgt for src, tgt in rows}

    def get_aliases_by_target(self, target_name: str) -> list[dict]:
        """Return all alias rows targeting *target_name* (case-insensitive)."""
        norm_target = normalize_tag(target_name)
        rows = self.session.execute(
            select(
                models.TagAlias.id,
                models.TagAlias.source,
                models.TagAlias.target,
            )
            .where(func.lower(models.TagAlias.target) == norm_target)
            .order_by(models.TagAlias.id)
        ).all()
        return [{"id": row[0], "source": row[1], "target": row[2]} for row in rows]

    def create_alias(self, alias_data: dict) -> dict:
        """Create a tag alias enforcing single-hop and acyclic invariants (case-insensitive)."""
        source_name = normalize_tag(alias_data["source"])
        target_name = normalize_tag(alias_data["target"])
        if not source_name or not target_name:
            raise ValidationError("标签名称不能为空")
        if source_name == target_name:
            raise ValidationError("原标签不能和目标标签相同")

        existing_reverse = self.session.execute(
            select(models.TagAlias.target).where(func.lower(models.TagAlias.source) == target_name)
        ).scalar_one_or_none()
        if existing_reverse is not None:
            if normalize_tag(existing_reverse) == source_name:
                raise ValidationError(f"不能在 '{source_name}' 和 '{target_name}' 之间创建循环别名")
            raise ValidationError(f"目标标签 '{target_name}' 已作为别名指向其他标签（不支持多级别名）")

        incoming_source = self.session.execute(
            select(models.TagAlias.id).where(func.lower(models.TagAlias.target) == source_name).limit(1)
        ).scalar_one_or_none()
        if incoming_source is not None:
            raise ValidationError(f"原标签 '{source_name}' 已被其他别名作为目标标签（不支持多级别名）")

        alias = models.TagAlias(source=source_name, target=target_name)
        self.session.add(alias)
        self.session.flush()

        return {
            "id": alias.id,
            "source": source_name,
            "target": target_name,
        }

    def delete_aliases_by_ids(self, alias_ids: Iterable[int]) -> int:
        """Delete multiple aliases by ID."""
        ids = sorted(set(alias_ids))
        if not ids:
            return 0
        deleted = cast(
            CursorResult[Any],
            self.session.execute(_delete(models.TagAlias).where(models.TagAlias.id.in_(ids))),
        ).rowcount
        self.session.flush()
        return int(deleted or 0)

    def delete_aliases_by_target(self, target_name: str) -> int:
        """Delete all aliases pointing to *target_name* (case-insensitive)."""
        norm_target = normalize_tag(target_name)
        deleted = cast(
            CursorResult[Any],
            self.session.execute(
                _delete(models.TagAlias).where(func.lower(models.TagAlias.target) == norm_target)
            ),
        ).rowcount
        self.session.flush()
        return int(deleted or 0)

    # ------------------------------------------------------------------
    # Suggestions & retroactive application
    # ------------------------------------------------------------------

    def suggest_aliases(
        self,
        limit: int = 5,
        offset: int = 0,
        target_tag: str | None = None,
    ) -> dict:
        """Suggest alias mappings on-demand from Rust ``tag_counts()`` + DB aliases."""
        return suggest_tag_aliases(
            self.session,
            limit=limit,
            offset=offset,
            target_tag=target_tag,
            query_engine=self._query_engine,
        )

    def apply_alias_retroactively(self, source: str, target: str) -> int:
        """Replace all occurrences of *source* tag with *target* tag on novels."""
        return apply_alias_retroactively(self.session, source, target)


# ---------------------------------------------------------------------------
# Tag alias suggestions (on-demand Python over Rust tag_counts)
# ---------------------------------------------------------------------------


def _require_engine(
    session: Session,
    query_engine: RustNovelQueryEngine | None = None,
) -> RustNovelQueryEngine:
    eng = query_engine if query_engine is not None else session.info.get(engine_delta.SESSION_ENGINE_KEY)
    if eng is None or not eng.ready():
        raise RuntimeError("Rust query_engine is not attached or not ready on this session")
    engine_delta.sync_engine_if_needed(session, eng)
    return eng


def _fetch_aliased_tag_names(session: Session) -> set[str]:
    rows = session.execute(select(models.TagAlias.source, models.TagAlias.target)).all()
    names: set[str] = set()
    for src, tgt in rows:
        names.add(str(src))
        names.add(str(tgt))
    return names


def suggest_tag_aliases(
    session: Session,
    *,
    limit: int = 5,
    offset: int = 0,
    target_tag: str | None = None,
    query_engine: RustNovelQueryEngine | None = None,
) -> dict:
    """Suggest tag alias groupings on-demand from Rust ``tag_counts()`` + DB ``tag_alias``."""
    eng = _require_engine(session, query_engine)
    tag_counts = eng.tag_counts()
    aliased_tags = _fetch_aliased_tag_names(session)
    return suggest_tag_aliases_from_counts(
        tag_counts,
        aliased_tags,
        limit=limit,
        offset=int(offset or 0),
        target_tag=target_tag,
    )


# ---------------------------------------------------------------------------
# Retroactive alias application & group management
# ---------------------------------------------------------------------------


def _migrate_tag_preferences(session: Session, sources: Sequence[str], target: str) -> None:
    """Move or merge any ``tag_preference`` rows matching *sources* onto *target*."""
    norm_sources = {normalize_tag(s) for s in sources if normalize_tag(s)}
    norm_target = normalize_tag(target)
    norm_sources.discard(norm_target)
    if not norm_sources or not norm_target:
        return

    src_prefs = list(
        session.execute(
            select(models.TagPreference).where(func.lower(models.TagPreference.tag).in_(norm_sources))
        )
        .scalars()
        .all()
    )
    if not src_prefs:
        return

    existing_target = session.execute(
        select(models.TagPreference.id).where(func.lower(models.TagPreference.tag) == norm_target).limit(1)
    ).scalar_one_or_none()

    target_claimed = existing_target is not None
    for pref in src_prefs:
        if target_claimed:
            session.delete(pref)
        else:
            pref.tag = norm_target
            target_claimed = True
    session.flush()


def _apply_aliases_batch_retroactively(session: Session, sources: Sequence[str], target: str) -> int:
    """Replace all occurrences of any tag in *sources* with *target* across novels (case-insensitive)."""
    norm_target = normalize_tag(target)
    norm_sources = list(dict.fromkeys(ns for s in sources if (ns := normalize_tag(s)) and ns != norm_target))
    if not norm_sources or not norm_target:
        return 0

    changed_ids = list(
        session.execute(
            sa_text(
                """
                UPDATE novel
                SET tags = ARRAY(
                    SELECT DISTINCT CASE
                        WHEN lower(x) = ANY(:sources) THEN :target
                        ELSE x
                    END
                    FROM unnest(tags) AS x
                )
                WHERE EXISTS (
                    SELECT 1
                    FROM unnest(tags) AS t
                    WHERE lower(t) = ANY(:sources)
                )
                RETURNING id
                """
            ),
            {"sources": norm_sources, "target": norm_target},
        )
        .scalars()
        .all()
    )
    if changed_ids:
        engine_delta.record_novel_upserts(session, changed_ids)
    _migrate_tag_preferences(session, norm_sources, norm_target)
    return len(changed_ids)


def apply_alias_retroactively(session: Session, source: str, target: str) -> int:
    """Replace all occurrences of *source* tag with *target* tag across novels."""
    return _apply_aliases_batch_retroactively(session, [source], target)


def create_and_apply_alias(session: Session, source: str, target: str) -> dict:
    """Create a tag alias record and retroactively rewrite existing novels."""
    alias = SQLAlchemyTagRepository(session).create_alias({"source": source, "target": target})
    apply_alias_retroactively(session, alias["source"], alias["target"])
    return alias


def create_and_apply_aliases_batch(
    session: Session,
    sources: list[str],
    target: str,
) -> list[dict]:
    """Create multiple ``source -> target`` aliases and backfill novels in one batched UPDATE."""
    norm_target = normalize_tag(target)
    unique_sources = list(dict.fromkeys(normalize_tag(s) for s in sources))
    if norm_target in unique_sources:
        raise ValidationError("原标签不能和目标标签相同")
    tag_repo = SQLAlchemyTagRepository(session)
    aliases = [tag_repo.create_alias({"source": source, "target": norm_target}) for source in unique_sources]
    _apply_aliases_batch_retroactively(session, unique_sources, norm_target)
    return aliases


def replace_alias_group(
    session: Session,
    old_target: str,
    target: str,
    sources: list[str],
) -> list[dict]:
    """Atomically replace/rename an alias group and backfill novels on target rename."""
    tag_repo = SQLAlchemyTagRepository(session)
    norm_old_target = normalize_tag(old_target)
    norm_target = normalize_tag(target)
    unique_sources = list(dict.fromkeys(normalize_tag(s) for s in sources))
    if norm_target in unique_sources:
        raise ValidationError("原标签不能和目标标签相同")

    if norm_old_target == norm_target:
        existing = tag_repo.get_aliases_by_target(norm_target)
        existing_by_source = {normalize_tag(row["source"]): row for row in existing}
        new_sources_set = set(unique_sources)
        to_remove_ids = [row["id"] for src, row in existing_by_source.items() if src not in new_sources_set]
        if to_remove_ids:
            tag_repo.delete_aliases_by_ids(to_remove_ids)
        result: list[dict] = []
        created_sources: list[str] = []
        for source in unique_sources:
            if source in existing_by_source:
                result.append(
                    {"id": existing_by_source[source]["id"], "source": source, "target": norm_target}
                )
            else:
                result.append(tag_repo.create_alias({"source": source, "target": norm_target}))
                created_sources.append(source)
        if created_sources:
            _apply_aliases_batch_retroactively(session, created_sources, norm_target)
        return result

    existing_old = tag_repo.get_aliases_by_target(norm_old_target)
    if existing_old:
        tag_repo.delete_aliases_by_ids(row["id"] for row in existing_old)

    existing_target = tag_repo.get_aliases_by_target(norm_target)
    existing_target_by_source = {normalize_tag(row["source"]): row for row in existing_target}

    result = []
    created_sources = []
    for source in unique_sources:
        if source in existing_target_by_source:
            result.append(
                {"id": existing_target_by_source[source]["id"], "source": source, "target": norm_target}
            )
        else:
            result.append(tag_repo.create_alias({"source": source, "target": norm_target}))
            created_sources.append(source)

    _apply_aliases_batch_retroactively(session, [*created_sources, norm_old_target], norm_target)
    return result
