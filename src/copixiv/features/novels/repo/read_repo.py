"""Novel read repository backed by the in-process Rust query engine + PG lookups."""

from __future__ import annotations

import functools
import secrets
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import any_, exists, func, select

from copixiv.core.exceptions import ValidationError
from copixiv.core.search import (
    EXCLUDE_BLOCKED_SETTING_KEY,
    QuerySpec,
    normalize_search_segments,
    resolve_exclude_blocked,
)
from copixiv.core.time import datetime_to_us
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.features.novels.schemas import NovelBase
from copixiv.query_engine.adapter import RustNovelQueryEngine
from copixiv.query_engine.port import EngineCursor, EngineQuery

from .lookup_repo import SQLAlchemyNovelLookupRepository
from .mapping import (
    _INT_FILTER_COLS,
    _MASK64,
    _SORTABLE_NOVEL_FIELDS,
    _VALID_CONDITION_FIELDS,
    COUNT_CAP,
    NovelCount,
    StoredNovel,
    _ascii_lower,
    _categorize_conditions,
    _chapter_id_sort_key,
    _compare_field_tie,
    _novel_base_from_orm,
    _novel_from_record,
    _novel_with_names_select,
    _parse_cursor_val,
    _parse_query_int,
    _slim_sort_value,
    _splitmix64,
)

_ParsedConditions = tuple[
    list[str],
    list[str],
    list[str] | None,
    list[str],
    list[tuple[str, int]],
    list[tuple[str, str]],
    bool,
    bool,
]


def _is_empty_any_tags(parsed: _ParsedConditions) -> bool:
    return parsed[2] is not None and len(parsed[2]) == 0


def _series_chapter_base_select(*columns: Any):
    return (
        select(*columns)
        .select_from(models.Novel)
        .outerjoin(models.Author, models.Author.author_id == models.Novel.author_id)
        .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
    )


def _row_matches_keywords(
    title: str,
    author_name: str | None,
    series_name: str | None,
    tags: Sequence[str] | None,
    low_segments: list[str],
) -> bool:
    if not low_segments:
        return True
    fields = [
        _ascii_lower(title),
        _ascii_lower(author_name or ""),
        _ascii_lower(series_name or ""),
        *(_ascii_lower(t) for t in (tags or ())),
    ]
    return all(any(seg in f for f in fields) for seg in low_segments)


class SQLAlchemyNovelReadRepository(SQLAlchemyNovelLookupRepository):
    """Read-only repository for novel queries, sorting, counting, and scope filtering."""

    def _require_engine(self) -> RustNovelQueryEngine:
        eng = self._query_engine
        if eng is None or not eng.ready():
            raise RuntimeError("Rust query_engine is not attached or not ready on this session")
        engine_delta.sync_engine_if_needed(self.session, eng)
        return eng

    @staticmethod
    def _validate_order_direction(order_direction: str) -> None:
        if order_direction.upper() not in ("ASC", "DESC"):
            raise ValidationError(f"Invalid order_direction: {order_direction} (expected ASC/DESC)")

    @staticmethod
    def _parse_spec_conditions(spec: QuerySpec) -> _ParsedConditions:
        for q_type, _qvalue in spec.conditions:
            if q_type not in _VALID_CONDITION_FIELDS:
                raise ValidationError(f"Invalid query field: {q_type}")
        tags, cond_exclude_tags, keywords, field_filters = _categorize_conditions(spec.conditions)
        int_filters: list[tuple[str, int]] = []
        str_filters: list[tuple[str, str]] = []
        only_fav = False
        only_sf = False
        for qtype, value in field_filters.items():
            if qtype == "is_favourite":
                only_fav = True
                continue
            if qtype == "is_special_follow":
                only_sf = True
                continue
            if value == "":
                continue
            if qtype in _INT_FILTER_COLS:
                if qtype == "has_epub" and isinstance(value, str):
                    lowered = value.strip().lower()
                    if lowered == "true":
                        int_filters.append((qtype, 1))
                        continue
                    if lowered == "false":
                        int_filters.append((qtype, 0))
                        continue
                int_filters.append((qtype, _parse_query_int(value, qtype)))
            else:
                str_filters.append((qtype, value))
        kw_segments: list[str] = []
        for kw in keywords:
            kw_segments.extend(normalize_search_segments(kw))
        merged_exclude_tags = list(
            dict.fromkeys(
                t.strip()
                for t in (*cond_exclude_tags, *(spec.exclude_tags or ()))
                if isinstance(t, str) and t.strip()
            )
        )
        cleaned_any_tags: list[str] | None = (
            list(dict.fromkeys(t.strip() for t in spec.any_tags if isinstance(t, str) and t.strip()))
            if spec.any_tags is not None
            else None
        )
        return (
            list(tags),
            merged_exclude_tags,
            cleaned_any_tags,
            kw_segments,
            int_filters,
            str_filters,
            only_fav,
            only_sf,
        )

    @staticmethod
    def _extract_explicit_series_id(parsed: _ParsedConditions) -> int | None:
        _, _, _, _, int_filters, _, _, _ = parsed
        for qtype, val in int_filters:
            if qtype == "series_id":
                return val
        return None

    def _compile_engine_query(
        self,
        spec: QuerySpec,
        *,
        parsed: _ParsedConditions | None = None,
        count_blocked: bool = False,
        restrict_ids: list[int] | None = None,
    ) -> EngineQuery:
        effective_parsed = parsed if parsed is not None else self._parse_spec_conditions(spec)
        tags, exclude_tags, any_tags, kw_segments, int_filters, str_filters, only_fav, only_sf = (
            effective_parsed
        )

        # Redirect explicit id/source_key searches for non-representative chapters to their folded series.
        has_series_filter = any(k == "series_id" for k, _ in int_filters)
        if not has_series_filter and self._query_engine is not None and self._query_engine.ready():
            redirected: list[tuple[str, int]] = []
            for k, val in int_filters:
                if k == "id" and not self._query_engine.get_novel_rows_by_ids([val]):
                    sid = self.session.execute(
                        select(models.Novel.series_id).where(models.Novel.id == val)
                    ).scalar_one_or_none()
                    if sid is not None:
                        redirected.append(("series_id", int(sid)))
                        has_series_filter = True
                        continue
                redirected.append((k, val))
            int_filters = redirected

            if not has_series_filter:
                skey_val = next((fv for fk, fv in str_filters if fk == "source_key"), None)
                if skey_val:
                    probe_filters = [(fk, fv) for fk, fv in str_filters if fk in ("source", "source_key")]
                    probe = EngineQuery(str_filters=tuple(probe_filters), exclude_blocked_tags=False)
                    if self._query_engine.count_novels(probe, cap=1).count == 0:
                        stmt = select(models.Novel.series_id).where(models.Novel.source_key == skey_val)
                        src_val = next((fv for fk, fv in str_filters if fk == "source"), None)
                        if src_val:
                            stmt = stmt.where(models.Novel.source == src_val)
                        sid = self.session.execute(stmt.limit(1)).scalar_one_or_none()
                        if sid is not None:
                            str_filters = [(fk, fv) for fk, fv in str_filters if fk != "source_key"]
                            int_filters = [*int_filters, ("series_id", int(sid))]

        return EngineQuery(
            tags=tuple(tags),
            keyword_segments=tuple(kw_segments),
            int_filters=tuple(int_filters),
            str_filters=tuple(str_filters),
            only_favourite=only_fav,
            only_special_follow=only_sf,
            min_like=spec.min_like,
            min_text=spec.min_text,
            exclude_blocked_tags=spec.exclude_blocked_tags,
            count_blocked=count_blocked,
            restrict_ids=tuple(restrict_ids) if restrict_ids is not None else None,
            exclude_ids=tuple(spec.exclude_ids) if spec.exclude_ids else None,
            exclude_tags=tuple(exclude_tags),
            any_tags=tuple(any_tags) if any_tags is not None else (),
        )

    @staticmethod
    def _validate_cursor_id(cursor: dict | None) -> int | None:
        if not cursor:
            return None
        if not isinstance(cursor, dict):
            raise ValidationError("Invalid cursor format")
        if "id" not in cursor:
            raise ValidationError("Cursor missing 'id'")
        return _parse_query_int(cursor["id"], "cursor.id")

    @staticmethod
    def _validate_random_cursor(cursor: dict) -> tuple[str, str]:
        if "seed" not in cursor or "h" not in cursor:
            raise ValidationError("Cursor missing 'seed'/'h' for random ordering")
        return str(cursor["seed"]), str(cursor["h"])

    @staticmethod
    def _validate_field_cursor_val(cursor: dict, order_by: str) -> Any:
        if order_by not in _SORTABLE_NOVEL_FIELDS:
            raise ValidationError(f"Invalid order_by for cursor pagination: {order_by}")
        if order_by not in cursor:
            raise ValidationError(f"Cursor missing '{order_by}'")
        return _parse_cursor_val(order_by, cursor[order_by])

    @classmethod
    def _compile_engine_cursor(
        cls,
        cursor: dict | None,
        order_by: str,
    ) -> EngineCursor | None:
        cursor_id = cls._validate_cursor_id(cursor)
        if cursor_id is None or cursor is None:
            return None
        if order_by == "random":
            seed_hex, h_hex = cls._validate_random_cursor(cursor)
            return EngineCursor(
                cursor_id=cursor_id,
                random_seed_hex=seed_hex,
                random_h_hex=h_hex,
            )
        if order_by not in _SORTABLE_NOVEL_FIELDS:
            raise ValidationError(f"Invalid order_by for cursor pagination: {order_by}")
        if order_by == "id":
            return EngineCursor(cursor_id=cursor_id, cursor_int=cursor_id)
        raw_val = cls._validate_field_cursor_val(cursor, order_by)
        if order_by == "create_time":
            return EngineCursor(
                cursor_id=cursor_id,
                cursor_int=datetime_to_us(raw_val) if raw_val is not None else None,
            )
        if order_by in _INT_FILTER_COLS:
            return EngineCursor(cursor_id=cursor_id, cursor_int=int(raw_val))
        raise ValidationError(f"Invalid order_by for cursor pagination: {order_by}")

    def sort_selection_keys(
        self,
        novel_ids: Sequence[int],
        series_ids: Sequence[int],
        order_by: str = "like",
        order_direction: str = "DESC",
    ) -> list[tuple[bool, int]]:
        """Sort explicit ``(novel_ids, series_ids)`` together, returning ``[(is_series, id), ...]``."""
        unique_nids = list(dict.fromkeys(int(nid) for nid in novel_ids))
        unique_sids = list(dict.fromkeys(int(sid) for sid in series_ids))
        if not unique_nids and not unique_sids:
            return []
        if order_by not in ("id", "like", "view", "text", "create_time"):
            return [(True, sid) for sid in unique_sids] + [(False, nid) for nid in unique_nids]

        descending = order_direction.upper() == "DESC"
        eng = self._require_engine()
        rust_novels = eng.get_novel_rows_by_ids(unique_nids) if unique_nids else []
        rust_series = eng.get_series_rows_by_ids(unique_sids) if unique_sids else []
        if len(rust_novels) == len(unique_nids) and len(rust_series) == len(unique_sids):
            return eng.sort_keys(unique_nids, unique_sids, order_by=order_by, descending=descending)

        sort_vals: dict[tuple[bool, int], tuple[Any, int]] = {}
        for rec in rust_novels:
            sort_vals[(False, int(rec.id))] = (_slim_sort_value(rec, order_by), int(rec.id))
        for rec in rust_series:
            if rec.series_id is not None:
                sort_vals[(True, int(rec.series_id))] = (_slim_sort_value(rec, order_by), int(rec.id))

        missing_nids = [nid for nid in unique_nids if (False, nid) not in sort_vals]
        if missing_nids:
            cols: dict[str, Any] = {
                "id": models.Novel.id,
                "like": models.Novel.likes,
                "view": models.Novel.views,
                "text": models.Novel.char_count,
                "create_time": models.Novel.create_time,
            }
            rows = self.session.execute(
                select(models.Novel.id, cols[order_by]).where(
                    models.Novel.id == any_(cast(Any, missing_nids))
                )
            ).all()
            for nid, raw_val in rows:
                nid_int = int(nid)
                if order_by == "id":
                    val: Any = nid_int
                elif order_by == "create_time":
                    val = datetime_to_us(raw_val) if raw_val is not None else None
                else:
                    val = raw_val
                sort_vals[(False, nid_int)] = (val, nid_int)

        missing_sids = [sid for sid in unique_sids if (True, sid) not in sort_vals]
        if missing_sids:
            for sid, card in self.get_folded_series_cards_by_ids(missing_sids).items():
                if order_by == "create_time":
                    val = datetime_to_us(card.create_time) if card.create_time is not None else None
                else:
                    val = getattr(card, order_by, card.id)
                sort_vals[(True, sid)] = (val, int(card.id))

        keys: list[tuple[bool, int]] = [
            *[(True, sid) for sid in unique_sids if (True, sid) in sort_vals],
            *[(False, nid) for nid in unique_nids if (False, nid) in sort_vals],
        ]

        def _cmp_keys(a: tuple[bool, int], b: tuple[bool, int]) -> int:
            va, ta = sort_vals[a]
            vb, tb = sort_vals[b]
            return _compare_field_tie(va, ta, vb, tb, descending=descending)

        keys.sort(key=functools.cmp_to_key(_cmp_keys))
        return keys

    def _build_series_chapter_stmt(
        self,
        spec: QuerySpec,
        series_id: int,
        parsed: _ParsedConditions,
        base_stmt: Any,
        *,
        only_blocked: bool = False,
        restrict_ids: list[int] | None = None,
    ) -> tuple[Any, list[str]] | None:
        """Apply explicit-series PG chapter filters onto *base_stmt*; return ``None`` when trivially empty."""
        tags, exclude_tags, any_tags, kw_segments, int_filters, str_filters, only_fav, only_sf = parsed

        if any_tags is not None and not any_tags:
            return None

        setting_row = self.session.execute(
            select(models.Setting.value).where(models.Setting.key == EXCLUDE_BLOCKED_SETTING_KEY)
        ).scalar_one_or_none()
        exclude_active = resolve_exclude_blocked(spec.exclude_blocked_tags, setting_row)
        blocked_lower = sorted(
            {
                str(t).lower()
                for t in self.session.execute(
                    select(models.TagPreference.tag).where(
                        models.TagPreference.preference == models.TagPreferenceORM.blocked
                    )
                )
                .scalars()
                .all()
                if t
            }
        )

        if only_blocked and (not exclude_active or not blocked_lower):
            return None

        stmt = base_stmt.where(models.Novel.series_id == series_id)
        if restrict_ids is not None:
            if not restrict_ids:
                return None
            stmt = stmt.where(models.Novel.id == any_(cast(Any, list(restrict_ids))))
        if spec.exclude_ids:
            stmt = stmt.where(~(models.Novel.id == any_(cast(Any, list(spec.exclude_ids)))))
        if only_fav:
            stmt = stmt.where(models.Novel.is_favourite.is_(True))
        if only_sf:
            stmt = stmt.where(models.Author.is_special_follow.is_(True))
        if spec.min_like is not None and spec.min_like > 0:
            stmt = stmt.where(models.Novel.likes >= spec.min_like)
        if spec.min_text is not None and spec.min_text > 0:
            stmt = stmt.where(models.Novel.char_count >= spec.min_text)

        int_col_map: dict[str, Any] = {
            "id": models.Novel.id,
            "author_id": models.Novel.author_id,
            "series_id": models.Novel.series_id,
            "series_index": models.Novel.series_index,
            "like": models.Novel.likes,
            "view": models.Novel.views,
            "text": models.Novel.char_count,
        }
        for field_name, val in int_filters:
            if field_name == "has_epub":
                if val not in (0, 1):
                    return None
                stmt = stmt.where(models.Novel.has_epub.is_(val == 1))
            elif field_name == "series_id":
                if val != series_id:
                    return None
            else:
                stmt = stmt.where(int_col_map[field_name] == val)

        str_col_map: dict[str, Any] = {
            "title": models.Novel.title,
            "author_name": models.Author.author_name,
            "series_name": models.Series.series_name,
            "source": models.Novel.source,
            "source_key": models.Novel.source_key,
        }
        for field_name, str_val in str_filters:
            stmt = stmt.where(str_col_map[field_name] == str_val)

        for tag in tags:
            t_col = func.unnest(models.Novel.tags).column_valued("t")
            stmt = stmt.where(exists(select(1).where(func.lower(t_col) == tag.lower())))

        if any_tags:
            any_lower = sorted({t.lower() for t in any_tags})
            any_col = func.unnest(models.Novel.tags).column_valued("t")
            stmt = stmt.where(exists(select(1).where(func.lower(any_col) == any_(cast(Any, any_lower)))))

        if exclude_tags:
            excl_lower = sorted({t.lower() for t in exclude_tags})
            ex_col = func.unnest(models.Novel.tags).column_valued("t")
            stmt = stmt.where(~exists(select(1).where(func.lower(ex_col) == any_(cast(Any, excl_lower)))))

        if blocked_lower:
            b_col = func.unnest(models.Novel.tags).column_valued("t")
            has_blocked_expr = exists(select(1).where(func.lower(b_col) == any_(cast(Any, blocked_lower))))
            if only_blocked:
                stmt = stmt.where(has_blocked_expr)
            elif exclude_active:
                stmt = stmt.where(~has_blocked_expr)

        low_segments = [_ascii_lower(seg) for seg in dict.fromkeys(kw_segments) if seg]
        return stmt, low_segments

    def _query_series_chapters_pg(
        self,
        spec: QuerySpec,
        series_id: int,
        *,
        parsed: _ParsedConditions | None = None,
        only_blocked: bool = False,
        restrict_ids: list[int] | None = None,
    ) -> list[NovelBase]:
        """Return filtered individual chapter cards for *series_id* via PostgreSQL."""
        effective_parsed = parsed if parsed is not None else self._parse_spec_conditions(spec)
        built = self._build_series_chapter_stmt(
            spec,
            series_id,
            effective_parsed,
            _novel_with_names_select(),
            only_blocked=only_blocked,
            restrict_ids=restrict_ids,
        )
        if built is None:
            return []
        stmt, low_segments = built
        rows = self.session.execute(stmt).all()
        matched: list[NovelBase] = []
        for obj, author_name, series_name, is_sf in rows:
            if not _row_matches_keywords(obj.title, author_name, series_name, obj.tags, low_segments):
                continue
            matched.append(
                _novel_base_from_orm(
                    obj,
                    author_name=author_name,
                    series_name=series_name,
                    is_special_follow=bool(is_sf),
                )
            )
        return matched

    def _count_series_chapters_pg(
        self,
        spec: QuerySpec,
        series_id: int,
        parsed: _ParsedConditions,
    ) -> NovelCount:
        """Count matching chapters for *series_id* without hydrating ``NovelBase`` cards."""
        _, _, _, kw_segments, _, _, _, _ = parsed
        has_kw = any(kw_segments)
        base_stmt = (
            _series_chapter_base_select(
                models.Novel.title,
                models.Author.author_name,
                models.Series.series_name,
                models.Novel.tags,
            )
            if has_kw
            else _series_chapter_base_select(models.Novel.id)
        )
        built = self._build_series_chapter_stmt(spec, series_id, parsed, base_stmt)
        if built is None:
            return NovelCount(0, truncated=False)
        stmt, low_segments = built
        if not low_segments:
            subq = stmt.limit(COUNT_CAP + 1).subquery()
            total = int(self.session.execute(select(func.count()).select_from(subq)).scalar() or 0)
            return NovelCount(min(total, COUNT_CAP), truncated=total > COUNT_CAP)
        total = 0
        for title, author_name, series_name, tags in self.session.execute(stmt):
            if _row_matches_keywords(title, author_name, series_name, tags, low_segments):
                total += 1
                if total > COUNT_CAP:
                    return NovelCount(COUNT_CAP, truncated=True)
        return NovelCount(total, truncated=False)

    def _has_series_chapter_pg(
        self,
        spec: QuerySpec,
        series_id: int,
        parsed: _ParsedConditions,
        *,
        only_blocked: bool = False,
    ) -> bool:
        """Check whether at least one chapter matches *spec* without hydrating ``NovelBase`` cards."""
        _, _, _, kw_segments, _, _, _, _ = parsed
        has_kw = any(kw_segments)
        base_stmt = (
            _series_chapter_base_select(
                models.Novel.title,
                models.Author.author_name,
                models.Series.series_name,
                models.Novel.tags,
            )
            if has_kw
            else _series_chapter_base_select(models.Novel.id)
        )
        built = self._build_series_chapter_stmt(
            spec,
            series_id,
            parsed,
            base_stmt,
            only_blocked=only_blocked,
        )
        if built is None:
            return False
        stmt, low_segments = built
        if not low_segments:
            return self.session.execute(stmt.limit(1)).first() is not None
        return any(
            _row_matches_keywords(title, author_name, series_name, tags, low_segments)
            for title, author_name, series_name, tags in self.session.execute(stmt)
        )

    def _paginate_series_chapters(
        self,
        matched: list[NovelBase],
        spec: QuerySpec,
    ) -> dict[str, Any]:
        order_by = spec.order_by or "id"
        descending = spec.order_direction.upper() == "DESC"
        cursor = spec.cursor

        cursor_id = self._validate_cursor_id(cursor)

        if order_by == "random":
            if cursor is not None and cursor_id is not None:
                seed_hex, h_hex = self._validate_random_cursor(cursor)
                try:
                    seed = int(seed_hex, 16)
                    cursor_pair: tuple[int, int] | None = (int(h_hex, 16), cursor_id)
                except ValueError as exc:
                    raise ValidationError("Invalid random cursor hex") from exc
            else:
                seed = secrets.randbits(64)
                cursor_pair = None
            ranked = sorted(
                ((_splitmix64((c.id & _MASK64) ^ seed), c.id, c) for c in matched),
                key=lambda item: (item[0], item[1]),
            )
            if cursor_pair is not None:
                ranked = [item for item in ranked if (item[0], item[1]) > cursor_pair]
            has_more = len(ranked) > spec.per_page
            page_items = ranked[: spec.per_page]
            novels = [item[2] for item in page_items]
            cursor_out: dict[str, Any] | None = None
            if has_more and page_items:
                last_h, last_id, _ = page_items[-1]
                cursor_out = {"seed": f"{seed:016x}", "h": f"{last_h:016x}", "id": last_id}
            return {"novels": novels, "cursor": cursor_out}

        if order_by == "id":
            ordered = sorted(
                matched,
                key=lambda c: _chapter_id_sort_key(c.series_index, c.id, descending=descending),
            )
            if cursor_id is not None and cursor is not None:
                if "series_index" in cursor:
                    raw_idx = cursor["series_index"]
                    cursor_idx = (
                        _parse_query_int(raw_idx, "cursor.series_index") if raw_idx is not None else None
                    )
                else:
                    matched_by_id = {c.id: c.series_index for c in matched}
                    if cursor_id in matched_by_id:
                        cursor_idx = matched_by_id[cursor_id]
                    else:
                        cursor_idx = self.session.execute(
                            select(models.Novel.series_index).where(models.Novel.id == cursor_id)
                        ).scalar_one_or_none()
                cursor_key = _chapter_id_sort_key(cursor_idx, cursor_id, descending=descending)
                ordered = [
                    c
                    for c in ordered
                    if _chapter_id_sort_key(c.series_index, c.id, descending=descending) > cursor_key
                ]
            has_more = len(ordered) > spec.per_page
            novels = ordered[: spec.per_page]
            cursor_out = None
            if has_more and novels:
                last = novels[-1]
                cursor_out = {"id": last.id, "series_index": last.series_index}
            return {"novels": novels, "cursor": cursor_out}

        if order_by not in _SORTABLE_NOVEL_FIELDS:
            raise ValidationError(f"Invalid order_by for cursor pagination: {order_by}")

        def _field_val(c: NovelBase) -> Any:
            if order_by == "create_time":
                return datetime_to_us(c.create_time)
            return getattr(c, order_by, None)

        def _cmp_cards(a: NovelBase, b: NovelBase) -> int:
            return _compare_field_tie(_field_val(a), a.id, _field_val(b), b.id, descending=descending)

        ordered = sorted(matched, key=functools.cmp_to_key(_cmp_cards))
        if cursor_id is not None and cursor is not None:
            raw_val = self._validate_field_cursor_val(cursor, order_by)
            cval = (
                (datetime_to_us(raw_val) if raw_val is not None else None)
                if order_by == "create_time"
                else raw_val
            )
            ordered = [
                c
                for c in ordered
                if _compare_field_tie(_field_val(c), c.id, cval, cursor_id, descending=descending) > 0
            ]
        has_more = len(ordered) > spec.per_page
        novels = ordered[: spec.per_page]
        cursor_out = None
        if has_more and novels:
            last = novels[-1]
            cursor_out = {"id": last.id, order_by: getattr(last, order_by, None)}
        return {"novels": novels, "cursor": cursor_out}

    def get_novels(self, spec: QuerySpec, *, only_blocked: bool = False) -> dict:
        """Retrieve a paginated, filtered list of novels per *spec*."""
        if spec.order_by and spec.order_by not in _SORTABLE_NOVEL_FIELDS:
            raise ValidationError(f"Invalid order_by field: {spec.order_by}")
        self._validate_order_direction(spec.order_direction)

        parsed = self._parse_spec_conditions(spec)
        if _is_empty_any_tags(parsed):
            self._compile_engine_cursor(spec.cursor, spec.order_by or "id")
            return {"novels": [], "cursor": None}
        explicit_sid = self._extract_explicit_series_id(parsed)
        if explicit_sid is not None:
            matched = self._query_series_chapters_pg(
                spec,
                explicit_sid,
                parsed=parsed,
                only_blocked=only_blocked,
            )
            return self._paginate_series_chapters(matched, spec)

        eng = self._require_engine()
        query = self._compile_engine_query(spec, parsed=parsed, count_blocked=only_blocked)
        order_by = spec.order_by or "id"
        parsed_cursor = self._compile_engine_cursor(spec.cursor, order_by)
        descending = spec.order_direction.upper() == "DESC"
        page = eng.query_novel_rows(
            query,
            order_by=order_by,
            descending=descending,
            limit=spec.per_page,
            cursor=parsed_cursor,
        )
        novels = [_novel_from_record(rec) for rec in page.rows]
        cursor_out: dict[str, Any] | None = None
        if page.has_more and novels:
            if order_by == "random":
                cursor_out = page.random_cursor
            else:
                last = novels[-1]
                cursor_out = {"id": last.id, order_by: getattr(last, order_by, None)}
        return {"novels": novels, "cursor": cursor_out}

    def count_novels(self, spec: QuerySpec) -> NovelCount:
        """Count visible novels matching *spec* (bounded by ``COUNT_CAP``)."""
        self._validate_order_direction(spec.order_direction)
        parsed = self._parse_spec_conditions(spec)
        if _is_empty_any_tags(parsed):
            return NovelCount(0, truncated=False)
        explicit_sid = self._extract_explicit_series_id(parsed)
        if explicit_sid is not None:
            return self._count_series_chapters_pg(spec, explicit_sid, parsed)
        eng = self._require_engine()
        res = eng.count_novels(self._compile_engine_query(spec, parsed=parsed), cap=COUNT_CAP)
        return NovelCount(res.count, truncated=res.truncated)

    def has_excluded_novels(self, spec: QuerySpec) -> bool:
        """Whether any novel matching *spec* carries blocked tags."""
        parsed = self._parse_spec_conditions(spec)
        if _is_empty_any_tags(parsed):
            return False
        explicit_sid = self._extract_explicit_series_id(parsed)
        if explicit_sid is not None:
            return self._has_series_chapter_pg(spec, explicit_sid, parsed, only_blocked=True)
        eng = self._require_engine()
        return eng.has_match(self._compile_engine_query(spec, parsed=parsed, count_blocked=True))

    def list_matching_keys(self, spec: QuerySpec) -> tuple[list[int], list[int]]:
        """Return visible ``(novel_ids, series_ids)`` matching *spec*, unpaginated."""
        parsed = self._parse_spec_conditions(spec)
        if _is_empty_any_tags(parsed):
            return [], []
        explicit_sid = self._extract_explicit_series_id(parsed)
        if explicit_sid is not None:
            return sorted(c.id for c in self._query_series_chapters_pg(spec, explicit_sid, parsed=parsed)), []
        eng = self._require_engine()
        return eng.list_matching_keys(self._compile_engine_query(spec, parsed=parsed))

    def filter_keys_in_scope(
        self,
        novel_ids: Sequence[int],
        series_ids: Sequence[int],
        spec: QuerySpec,
    ) -> tuple[list[int], list[int]]:
        """Intersect explicit ``(novel_ids, series_ids)`` with *spec*."""
        if not novel_ids and not series_ids:
            return [], []
        parsed = self._parse_spec_conditions(spec)
        if _is_empty_any_tags(parsed):
            return [], []
        explicit_sid = self._extract_explicit_series_id(parsed)
        if explicit_sid is not None:
            matched_novels = (
                sorted(
                    c.id
                    for c in self._query_series_chapters_pg(
                        spec,
                        explicit_sid,
                        parsed=parsed,
                        restrict_ids=list(novel_ids),
                    )
                )
                if novel_ids
                else []
            )
            return matched_novels, []
        eng = self._require_engine()
        return eng.filter_matching_keys(
            novel_ids, series_ids, self._compile_engine_query(spec, parsed=parsed)
        )

    def get_novel_cards_by_ids(self, novel_ids: list[int]) -> list[NovelBase]:
        """Return card-projection novel models for the given IDs, in caller order."""
        if not novel_ids:
            return []
        eng = self._require_engine()
        by_id: dict[int, NovelBase] = {
            rec.id: _novel_from_record(rec) for rec in eng.get_novel_rows_by_ids(novel_ids)
        }
        missing_ids = list(dict.fromkeys(int(nid) for nid in novel_ids if int(nid) not in by_id))
        if missing_ids:
            rows = self.session.execute(
                _novel_with_names_select().where(models.Novel.id == any_(cast(Any, missing_ids)))
            ).all()
            for obj, author_name, series_name, is_sf in rows:
                by_id[int(obj.id)] = _novel_base_from_orm(
                    obj,
                    author_name=author_name,
                    series_name=series_name,
                    is_special_follow=bool(is_sf),
                )
        return [by_id[int(nid)] for nid in novel_ids if int(nid) in by_id]

    def get_cards_by_keys(
        self,
        novel_ids: Sequence[int] = (),
        series_ids: Sequence[int] = (),
        *,
        items: Sequence[tuple[bool, int]] | None = None,
    ) -> list[NovelBase]:
        """Return cards for explicit ``(novel_ids, series_ids)`` or ordered ``[(is_series, id)]``."""
        if items is not None:
            req_nids = [int(item_id) for is_s, item_id in items if not is_s]
            req_sids = [int(item_id) for is_s, item_id in items if is_s]
        else:
            req_nids = [int(nid) for nid in novel_ids]
            req_sids = [int(sid) for sid in series_ids]

        eng = self._require_engine()
        novels_by_id: dict[int, NovelBase] = {}
        if req_nids:
            for card in self.get_novel_cards_by_ids(list(dict.fromkeys(req_nids))):
                novels_by_id[int(card.id)] = card

        series_by_id: dict[int, NovelBase] = {}
        if req_sids:
            unique_sids = list(dict.fromkeys(req_sids))
            for rec in eng.get_series_rows_by_ids(unique_sids):
                if rec.series_id is not None:
                    series_by_id[int(rec.series_id)] = _novel_from_record(rec)
            missing_sids = [sid for sid in unique_sids if sid not in series_by_id]
            if missing_sids:
                series_by_id.update(self.get_folded_series_cards_by_ids(missing_sids))

        if items is not None:
            out: list[NovelBase] = []
            for is_series, item_id in items:
                lookup = series_by_id if is_series else novels_by_id
                found = lookup.get(int(item_id))
                if found is not None:
                    out.append(found)
            return out

        out = [series_by_id[sid] for sid in req_sids if sid in series_by_id]
        out.extend(novels_by_id[nid] for nid in req_nids if nid in novels_by_id)
        return out


__all__ = [
    "COUNT_CAP",
    "NovelCount",
    "SQLAlchemyNovelReadRepository",
    "StoredNovel",
]
