"""Consolidated tag preference, alias, and suggestion repository."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Literal, cast

from sqlalchemy import delete as _delete
from sqlalchemy import func, select
from sqlalchemy import text as sa_text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from copixiv.core.exceptions import NotFoundError, ValidationError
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

    def get_tag_count_map(self) -> dict[str, int]:
        """Return ``{normalize_tag(name): sum_rc}`` from Rust engine, or ``{}`` when unavailable."""
        return get_normalized_tag_counts(self.session, query_engine=self._query_engine)

    def create_preference(self, pref_data: dict) -> Any:
        data = dict(pref_data)
        raw_tag = normalize_tag(str(data["tag"]))
        if not raw_tag:
            raise ValidationError("标签名称不能为空")
        alias_map = {normalize_tag(src): normalize_tag(tgt) for src, tgt in self.get_alias_map().items()}
        canonical_tag = alias_map.get(raw_tag, raw_tag)
        data["tag"] = canonical_tag
        existing_id = self.session.execute(
            select(models.TagPreference.id)
            .where(func.lower(models.TagPreference.tag) == canonical_tag)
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

    def update_preference(self, pref_id: int, preference: str) -> Any | None:
        """Update a preference's type in-place (preserving tag and firing ORM delta)."""
        pref = self.session.get(models.TagPreference, pref_id)
        if pref is None:
            return None
        pref.preference = preference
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
    # Browse, suggestions & retroactive application
    # ------------------------------------------------------------------

    def list_tags(
        self,
        *,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: Literal["count", "name"] = "count",
    ) -> dict:
        """List live tags with reference counts, preferences, and alias counts."""
        return list_tags(
            self.session,
            q=q,
            limit=limit,
            offset=offset,
            sort=sort,
            query_engine=self._query_engine,
        )

    def suggest_aliases(
        self,
        limit: int = 5,
        offset: int = 0,
        target_tag: str | None = None,
        after_tag: str | None = None,
        exclude_targets: Iterable[str] = (),
    ) -> dict:
        """Suggest alias mappings on-demand from Rust ``tag_counts()`` + DB aliases."""
        return suggest_tag_aliases(
            self.session,
            limit=limit,
            offset=offset,
            target_tag=target_tag,
            after_tag=after_tag,
            exclude_targets=exclude_targets,
            query_engine=self._query_engine,
        )

    def apply_alias_retroactively(self, source: str, target: str) -> int:
        """Replace all occurrences of *source* tag with *target* tag on novels."""
        return apply_alias_retroactively(self.session, source, target)


# ---------------------------------------------------------------------------
# Live tag counts, browse/autocomplete & suggestions
# ---------------------------------------------------------------------------


def _get_ready_engine(
    session: Session,
    query_engine: RustNovelQueryEngine | None = None,
) -> RustNovelQueryEngine | None:
    eng = query_engine if query_engine is not None else session.info.get(engine_delta.SESSION_ENGINE_KEY)
    if eng is None or not eng.ready():
        return None
    engine_delta.sync_engine_if_needed(session, eng)
    return eng


def _require_engine(
    session: Session,
    query_engine: RustNovelQueryEngine | None = None,
) -> RustNovelQueryEngine:
    eng = _get_ready_engine(session, query_engine)
    if eng is None:
        raise RuntimeError("Rust query_engine is not attached or not ready on this session")
    return eng


def get_normalized_tag_counts(
    session: Session,
    *,
    query_engine: RustNovelQueryEngine | None = None,
) -> dict[str, int]:
    """Return ``{normalize_tag(name): sum_rc}`` from Rust engine, or ``{}`` when unavailable."""
    eng = _get_ready_engine(session, query_engine)
    if eng is None:
        return {}
    counts: dict[str, int] = {}
    for _tid, name, rc in eng.tag_counts():
        if rc <= 0 or not name:
            continue
        norm = normalize_tag(name)
        if norm:
            counts[norm] = counts.get(norm, 0) + int(rc)
    return counts


def _display_name_rank(name: str, norm: str, rc: int) -> tuple[int, int, str]:
    if name == norm:
        case_rank = 0
    elif name == name.lower():
        case_rank = 1
    else:
        case_rank = 2
    return (case_rank, -rc, name)


def list_tags(
    session: Session,
    *,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: Literal["count", "name"] = "count",
    query_engine: RustNovelQueryEngine | None = None,
) -> dict:
    """Browse or autocomplete live tags with preferences and alias counts."""
    eng = _get_ready_engine(session, query_engine)
    if eng is None:
        return {"items": [], "total": 0}

    # Aggregate legacy mixed-case / fullwidth tags case-insensitively,
    # preferring the lowercase / normalized display name.
    aggregated_rc: dict[str, int] = {}
    best_display: dict[str, tuple[tuple[int, int, str], str]] = {}
    for _tid, raw_name, rc in eng.tag_counts():
        if rc <= 0 or not raw_name:
            continue
        norm = normalize_tag(raw_name)
        if not norm:
            continue
        int_rc = int(rc)
        aggregated_rc[norm] = aggregated_rc.get(norm, 0) + int_rc
        cand_rank = _display_name_rank(raw_name, norm, int_rc)
        prev = best_display.get(norm)
        if prev is None or cand_rank < prev[0]:
            best_display[norm] = (cand_rank, raw_name)

    if not aggregated_rc:
        return {"items": [], "total": 0}

    pref_rows = session.execute(
        select(models.TagPreference.tag, models.TagPreference.preference).order_by(models.TagPreference.id)
    ).all()
    pref_map: dict[str, str] = {}
    for pref_tag, pref_val in pref_rows:
        norm_tag = normalize_tag(str(pref_tag))
        if not norm_tag:
            continue
        if norm_tag not in pref_map or pref_val == models.TagPreferenceORM.blocked:
            pref_map[norm_tag] = str(pref_val)

    alias_rows = session.execute(
        select(models.TagAlias.target, func.count(models.TagAlias.id)).group_by(models.TagAlias.target)
    ).all()
    alias_counts: dict[str, int] = {}
    for target_name, cnt in alias_rows:
        norm_tgt = normalize_tag(str(target_name))
        if norm_tgt:
            alias_counts[norm_tgt] = alias_counts.get(norm_tgt, 0) + int(cnt)

    norm_q = normalize_tag(q) if q else ""
    entries: list[tuple[str, str, int]] = []
    for norm, total_rc in aggregated_rc.items():
        if norm_q and norm_q not in norm:
            continue
        entries.append((norm, best_display[norm][1], total_rc))

    if norm_q:
        entries.sort(
            key=lambda e: (
                0 if e[0] == norm_q else (1 if e[0].startswith(norm_q) else 2),
                -e[2],
                e[0],
                e[1],
            )
        )
    elif sort == "name":
        entries.sort(key=lambda e: (e[0], e[1]))
    else:
        entries.sort(key=lambda e: (-e[2], e[0], e[1]))

    total = len(entries)
    page = entries[offset : offset + limit]
    items = [
        {
            "name": display_name,
            "reference_count": total_rc,
            "preference": pref_map.get(norm),
            "alias_count": alias_counts.get(norm, 0),
        }
        for norm, display_name, total_rc in page
    ]
    return {"items": items, "total": total}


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
    after_tag: str | None = None,
    exclude_targets: Iterable[str] = (),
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
        after_tag=after_tag,
        exclude_targets=exclude_targets,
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
    if not target_claimed:
        # Prefer blocked over favourite deterministically, then sort_index, then id.
        src_prefs.sort(
            key=lambda p: (
                0 if p.preference == models.TagPreferenceORM.blocked else 1,
                p.sort_index,
                p.id,
            )
        )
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
    unique_sources = list(dict.fromkeys(ns for s in sources if (ns := normalize_tag(s))))
    if not norm_old_target or not norm_target:
        raise ValidationError("标签名称不能为空")
    if not unique_sources:
        raise ValidationError("原标签列表不能为空")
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
    if not existing_old:
        raise NotFoundError(f"Tag alias group '{norm_old_target}' not found")
    tag_repo.delete_aliases_by_ids(row["id"] for row in existing_old)

    existing_target = tag_repo.get_aliases_by_target(norm_target)
    existing_target_by_source = {normalize_tag(row["source"]): row for row in existing_target}

    created_sources = []
    for source in unique_sources:
        if source not in existing_target_by_source:
            tag_repo.create_alias({"source": source, "target": norm_target})
            created_sources.append(source)

    # Preserve norm_old_target -> norm_target so future upstream crawls never resurrect old_target.
    if norm_old_target not in unique_sources and norm_old_target not in existing_target_by_source:
        existing_old_as_source = session.execute(
            select(models.TagAlias.id).where(func.lower(models.TagAlias.source) == norm_old_target).limit(1)
        ).scalar_one_or_none()
        if existing_old_as_source is None:
            tag_repo.create_alias({"source": norm_old_target, "target": norm_target})
            created_sources.append(norm_old_target)

    _apply_aliases_batch_retroactively(session, [*created_sources, norm_old_target], norm_target)
    return tag_repo.get_aliases_by_target(norm_target)
