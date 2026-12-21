"""Slim PostgreSQL snapshot/delta projection helpers for the in-memory query engine.

Stays inside ``copixiv.db`` so SQLAlchemy queries live strictly in the data layer.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine, distinct, func, or_, select
from sqlalchemy.orm import Session, aliased

from copixiv.core.search import EXCLUDE_BLOCKED_SETTING_KEY, resolve_exclude_blocked
from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.core.sources import DEFAULT_FOLD_SERIES_SOURCES, FOLD_SERIES_SETTING_KEY
from copixiv.core.time import datetime_to_us
from copixiv.db import delta as engine_delta
from copixiv.db import models

_I32_MAX = 2_147_483_647

__all__ = [
    "PgSnapshotStore",
    "SnapshotDeltaPayload",
    "fetch_folded_sources",
    "fold_series_rows",
    "pack_epub_flags",
    "unpack_epub_flags",
]


def pack_epub_flags(has_epub: bool, file_missing: bool) -> int:
    """Bit-pack ``(has_epub, file_missing)`` into Rust's Step-1 slot-10 int field."""
    return (1 if has_epub else 0) | (2 if file_missing else 0)


def unpack_epub_flags(bits: int) -> tuple[bool, bool]:
    """Unpack Rust's Step-1 slot-10 int field into ``(has_epub, file_missing)``."""
    v = int(bits)
    return bool(v & 1), bool(v & 2)


@dataclass(frozen=True)
class SnapshotDeltaPayload:
    delete_ids: list[int]
    upsert_rows: list[SlimNovelRecord]
    blocked_tags: list[str] | None
    exclude_blocked_default: bool | None
    special_follow_changes: list[tuple[int, bool]]
    aliased_tags: list[str] | None
    delete_series_ids: list[int] = field(default_factory=list)


def _slim_novel_select():
    return (
        select(
            models.Novel.id,
            models.Novel.title,
            models.Novel.author_id,
            models.Author.author_name,
            models.Novel.series_id,
            models.Series.series_name,
            models.Novel.series_index,
            models.Novel.char_count,
            models.Novel.likes,
            models.Novel.views,
            models.Novel.has_epub,
            models.Novel.file_missing,
            models.Novel.create_time,
            models.Novel.source,
            models.Novel.is_favourite,
            func.coalesce(models.Author.is_special_follow, False),
            models.Novel.tags,
        )
        .select_from(models.Novel)
        .outerjoin(
            models.Author,
            models.Author.author_id == models.Novel.author_id,
        )
        .outerjoin(
            models.Series,
            models.Series.series_id == models.Novel.series_id,
        )
    )


def _slim_novel_with_series_source_select():
    return _slim_novel_select().add_columns(func.coalesce(models.Series.source, models.Novel.source))


def fetch_folded_sources(
    session: Session,
    default_fold_sources: frozenset[str] = DEFAULT_FOLD_SERIES_SOURCES,
) -> frozenset[str]:
    """Return the set of source keys currently configured with ``fold_series=True``."""
    folded = set(default_fold_sources)
    rows = session.execute(select(models.SourceConfig.source, models.SourceConfig.config)).all()
    for src, cfg in rows:
        if isinstance(cfg, Mapping) and FOLD_SERIES_SETTING_KEY in cfg:
            val = cfg[FOLD_SERIES_SETTING_KEY]
            if isinstance(val, bool):
                if val:
                    folded.add(str(src))
                else:
                    folded.discard(str(src))
    return frozenset(folded)


def _series_slim_select():
    series_author = aliased(models.Author)
    return (
        select(
            models.Novel.id,
            models.Novel.title,
            models.Novel.author_id,
            models.Author.author_name,
            models.Novel.series_id,
            models.Series.series_name,
            models.Novel.series_index,
            models.Novel.char_count,
            models.Novel.likes,
            models.Novel.views,
            models.Novel.has_epub,
            models.Novel.file_missing,
            models.Novel.create_time,
            models.Novel.source,
            models.Novel.is_favourite,
            func.coalesce(models.Author.is_special_follow, False),
            models.Novel.tags,
            models.Series.series_name,
            models.Series.author_id,
            series_author.author_name,
            func.coalesce(series_author.is_special_follow, False),
        )
        .select_from(models.Novel)
        .outerjoin(
            models.Author,
            models.Author.author_id == models.Novel.author_id,
        )
        .outerjoin(
            models.Series,
            models.Series.series_id == models.Novel.series_id,
        )
        .outerjoin(
            series_author,
            series_author.author_id == models.Series.author_id,
        )
    )


def _row_to_tuple(row) -> SlimNovelRecord:
    return SlimNovelRecord(
        int(row[0]),
        row[1],
        row[2],
        row[3],
        row[4],
        row[5],
        row[6],
        int(row[7]),
        int(row[8]),
        int(row[9]),
        pack_epub_flags(bool(row[10]), bool(row[11])),
        datetime_to_us(row[12]),
        row[13],
        bool(row[14]),
        bool(row[15]),
        list(row[16]) if row[16] else [],
        1,
        False,
    )


def fold_series_rows(
    series_id: int,
    chapters: Sequence[SlimNovelRecord],
    *,
    series_name: str | None = None,
    series_author_id: int | None = None,
    series_author_name: str | None = None,
    series_author_sf: bool | None = None,
) -> SlimNovelRecord:
    """Fold ordered/unordered chapter slim tuples of *series_id* into one logical book tuple."""
    if not chapters:
        raise ValueError(f"fold_series_rows requires at least one chapter (series_id={series_id})")

    rep = max(chapters, key=lambda r: r[0])
    first_ch_series_name = next((ch[5] for ch in chapters if ch[5]), None)
    book_series_name = (series_name or "").strip() or first_ch_series_name or None
    book_title = book_series_name or rep[1]

    if series_author_id is not None:
        author_id: int | None = int(series_author_id)
        author_name = (
            (series_author_name or "").strip() or rep[3] or next((ch[3] for ch in chapters if ch[3]), None)
        )
        is_sf = bool(series_author_sf)
    else:
        author_ch = rep if rep[2] is not None else next((ch for ch in chapters if ch[2] is not None), rep)
        author_id = author_ch[2]
        author_name = author_ch[3]
        is_sf = bool(author_ch[14])

    total_text = min(sum(max(0, int(ch[7])) for ch in chapters), _I32_MAX)
    max_like = max(int(ch[8]) for ch in chapters)
    max_view = max(int(ch[9]) for ch in chapters)

    unpacked = [unpack_epub_flags(int(ch[10])) for ch in chapters]
    agg_has_epub = any(has_e for has_e, _missing in unpacked)
    agg_file_missing = all(missing for _has_e, missing in unpacked)

    max_create_time_us = max((ch[11] for ch in chapters if ch[11] is not None), default=None)
    any_fav = any(bool(ch[13]) for ch in chapters)
    union_tags = sorted({tag for ch in chapters for tag in ch[15]})

    return SlimNovelRecord(
        rep[0],
        book_title,
        author_id,
        author_name,
        series_id,
        book_series_name,
        None,
        total_text,
        max_like,
        max_view,
        pack_epub_flags(agg_has_epub, agg_file_missing),
        max_create_time_us,
        rep[12],
        any_fav,
        is_sf,
        union_tags,
        len(chapters),
        True,
    )


def _fetch_total_novel_count(session: Session, folded_sources: frozenset[str]) -> int:
    if not folded_sources:
        return int(session.execute(select(func.count()).select_from(models.Novel)).scalar() or 0)

    folded_list = sorted(folded_sources)
    series_source_expr = func.coalesce(models.Series.source, models.Novel.source)
    unfolded = int(
        session.execute(
            select(func.count())
            .select_from(models.Novel)
            .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
            .where(or_(models.Novel.series_id.is_(None), ~series_source_expr.in_(folded_list)))
        ).scalar()
        or 0
    )
    series_count = int(
        session.execute(
            select(func.count(distinct(models.Novel.series_id)))
            .select_from(models.Novel)
            .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
            .where(models.Novel.series_id.isnot(None), series_source_expr.in_(folded_list))
        ).scalar()
        or 0
    )
    return unfolded + series_count


def _iter_folded_series_rows(rows: Iterable[Any]) -> Iterator[SlimNovelRecord]:
    """Group pre-ordered ``_series_slim_select`` rows by ``series_id`` and yield folded records."""
    current_sid: int | None = None
    group_rows: list[SlimNovelRecord] = []
    group_meta: tuple[str | None, int | None, str | None, bool] = (None, None, None, False)

    for row in rows:
        sid = int(row[4])
        if current_sid is not None and sid != current_sid:
            yield fold_series_rows(
                current_sid,
                group_rows,
                series_name=group_meta[0],
                series_author_id=group_meta[1],
                series_author_name=group_meta[2],
                series_author_sf=group_meta[3],
            )
            group_rows.clear()
        if not group_rows:
            current_sid = sid
            group_meta = (row[17], row[18], row[19], bool(row[20]))
        group_rows.append(_row_to_tuple(row))

    if current_sid is not None and group_rows:
        yield fold_series_rows(
            current_sid,
            group_rows,
            series_name=group_meta[0],
            series_author_id=group_meta[1],
            series_author_name=group_meta[2],
            series_author_sf=group_meta[3],
        )


def _iter_all_novel_row_batches(
    session: Session,
    folded_sources: frozenset[str],
    batch_size: int = 2_000,
) -> Iterator[list[SlimNovelRecord]]:
    """Stream unfolded novels + folded series books in consistent batches."""
    if not folded_sources:
        unfolded_stmt = (
            _slim_novel_select()
            .order_by(models.Novel.id)
            .execution_options(stream_results=True, yield_per=batch_size)
        )
    else:
        folded_list = sorted(folded_sources)
        series_source_expr = func.coalesce(models.Series.source, models.Novel.source)
        unfolded_stmt = (
            _slim_novel_select()
            .where(or_(models.Novel.series_id.is_(None), ~series_source_expr.in_(folded_list)))
            .order_by(models.Novel.id)
            .execution_options(stream_results=True, yield_per=batch_size)
        )

    unfolded_res = session.execute(unfolded_stmt)
    for partition in unfolded_res.partitions(batch_size):
        batch = [_row_to_tuple(row) for row in partition]
        if batch:
            yield batch

    if not folded_sources:
        return

    folded_list = sorted(folded_sources)
    series_source_expr = func.coalesce(models.Series.source, models.Novel.source)
    series_stmt = (
        _series_slim_select()
        .where(models.Novel.series_id.isnot(None), series_source_expr.in_(folded_list))
        .order_by(models.Novel.series_id, models.Novel.id)
        .execution_options(stream_results=True, yield_per=batch_size)
    )
    series_res = session.execute(series_stmt)
    series_row_stream = (row for partition in series_res.partitions(batch_size) for row in partition)
    folded_buf: list[SlimNovelRecord] = []
    for folded in _iter_folded_series_rows(series_row_stream):
        folded_buf.append(folded)
        if len(folded_buf) >= batch_size:
            yield folded_buf
            folded_buf = []
    if folded_buf:
        yield folded_buf


def _fetch_novel_rows_with_series_source_by_ids(
    session: Session,
    novel_ids: Sequence[int],
    chunk_size: int = 5_000,
) -> list[tuple[SlimNovelRecord, str]]:
    """Fetch slim rows paired with owning series/novel source for a list of novel IDs."""
    if not novel_ids:
        return []
    out: list[tuple[SlimNovelRecord, str]] = []
    base = _slim_novel_with_series_source_select()
    for i in range(0, len(novel_ids), chunk_size):
        chunk = list(novel_ids[i : i + chunk_size])
        rows = session.execute(base.where(models.Novel.id.in_(chunk))).fetchall()
        out.extend((_row_to_tuple(row), str(row[17])) for row in rows)
    return out


def _fetch_series_sources_by_ids(
    session: Session,
    series_ids: Sequence[int],
    chunk_size: int = 2_000,
) -> dict[int, str]:
    """Return ``{series_id: source}`` for existing series in *series_ids*."""
    if not series_ids:
        return {}
    out: dict[int, str] = {}
    for i in range(0, len(series_ids), chunk_size):
        chunk = list(series_ids[i : i + chunk_size])
        rows = session.execute(
            select(models.Series.series_id, models.Series.source).where(models.Series.series_id.in_(chunk))
        ).all()
        for sid, src in rows:
            out[int(sid)] = str(src)
    return out


def _fetch_folded_series_rows(
    session: Session,
    series_ids: Sequence[int],
    chunk_size: int = 2_000,
) -> list[SlimNovelRecord]:
    """Fetch and fold chapters for each existing series in *series_ids*."""
    if not series_ids:
        return []
    out: list[SlimNovelRecord] = []
    base = _series_slim_select()
    for i in range(0, len(series_ids), chunk_size):
        chunk = list(series_ids[i : i + chunk_size])
        rows = session.execute(
            base.where(models.Novel.series_id.in_(chunk)).order_by(models.Novel.series_id, models.Novel.id)
        ).fetchall()
        out.extend(_iter_folded_series_rows(rows))
    return out


def _fetch_blocked_tag_names(session: Session) -> list[str]:
    rows = session.execute(
        select(models.TagPreference.tag).where(
            models.TagPreference.preference == models.TagPreferenceORM.blocked
        )
    ).scalars()
    return list(rows)


def _fetch_exclude_blocked_default(session: Session) -> bool:
    row = session.execute(
        select(models.Setting).where(models.Setting.key == EXCLUDE_BLOCKED_SETTING_KEY)
    ).scalar_one_or_none()
    return resolve_exclude_blocked(None, row.value if row is not None else None)


def _fetch_author_sf_flags(
    session: Session,
    author_ids: Sequence[int],
    chunk_size: int = 2_000,
) -> list[tuple[int, bool]]:
    unique = sorted({int(aid) for aid in author_ids})
    if not unique:
        return []
    sf_map: dict[int, bool] = {}
    for i in range(0, len(unique), chunk_size):
        chunk = unique[i : i + chunk_size]
        rows = session.execute(
            select(models.Author.author_id, models.Author.is_special_follow).where(
                models.Author.author_id.in_(chunk)
            )
        ).all()
        for aid, sf in rows:
            sf_map[int(aid)] = bool(sf)
    return [(aid, sf_map.get(aid, False)) for aid in unique]


def _fetch_aliased_tags(session: Session) -> list[str]:
    rows = session.execute(select(models.TagAlias.source, models.TagAlias.target)).all()
    names: set[str] = set()
    for src, tgt in rows:
        names.add(str(src))
        names.add(str(tgt))
    return sorted(names)


class PgSnapshotStore:
    """SQLAlchemy snapshot/delta store passed to ``copixiv.query_engine.sync``."""

    def __init__(
        self,
        session_factory: Any,
        *,
        default_fold_sources: frozenset[str] = DEFAULT_FOLD_SERIES_SOURCES,
    ) -> None:
        self._session_factory = session_factory
        self._default_fold_sources = frozenset(default_fold_sources)

    @contextmanager
    def _snapshot_session(self) -> Iterator[Session]:
        with self._session_factory() as session:
            bind = self._session_factory.kw.get("bind")
            if isinstance(bind, Engine) and bind.dialect.name == "postgresql":
                session.connection(
                    execution_options={
                        "isolation_level": "REPEATABLE READ",
                        "postgresql_readonly": True,
                    }
                )
            yield session

    def stream_snapshot(
        self,
        consume_total: Callable[[int], None],
        consume_batch: Callable[[list[SlimNovelRecord]], None],
        batch_size: int = 2_000,
    ) -> tuple[list[str], bool, list[str]]:
        """Stream all novels, metadata, and aliased tag names under one consistent snapshot."""
        with self._snapshot_session() as session:
            folded_sources = fetch_folded_sources(session, self._default_fold_sources)
            consume_total(_fetch_total_novel_count(session, folded_sources))
            for batch in _iter_all_novel_row_batches(
                session,
                folded_sources,
                batch_size=batch_size,
            ):
                consume_batch(batch)
            blocked_tags = _fetch_blocked_tag_names(session)
            exclude_default = _fetch_exclude_blocked_default(session)
            aliased_tags = _fetch_aliased_tags(session)
            return blocked_tags, exclude_default, aliased_tags

    def fetch_delta_payload(
        self,
        pending: Any,
    ) -> SnapshotDeltaPayload:
        with self._snapshot_session() as session:
            folded_sources = fetch_folded_sources(session, self._default_fold_sources)
            unique_nids = sorted(pending.novel_ids)
            fetched_rows = (
                _fetch_novel_rows_with_series_source_by_ids(session, unique_nids) if unique_nids else []
            )

            individual_upserts: list[SlimNovelRecord] = []
            folded_affected_sids: set[int] = set()
            for row, series_source in fetched_rows:
                if row[4] is not None and series_source in folded_sources:
                    folded_affected_sids.add(int(row[4]))
                else:
                    individual_upserts.append(row)

            pending_sids = sorted({int(sid) for sid in getattr(pending, "series_ids", ())})
            series_source_map = _fetch_series_sources_by_ids(session, pending_sids) if pending_sids else {}
            delete_series_ids: set[int] = set(folded_affected_sids)
            for sid in pending_sids:
                src = series_source_map.get(sid)
                if src is None:
                    delete_series_ids.add(sid)
                elif src in folded_sources:
                    folded_affected_sids.add(sid)
                    delete_series_ids.add(sid)

            sorted_folded_sids = sorted(folded_affected_sids)
            sorted_delete_sids = sorted(delete_series_ids)
            series_upserts = (
                _fetch_folded_series_rows(session, sorted_folded_sids) if sorted_folded_sids else []
            )
            upsert_rows = individual_upserts + series_upserts
            upserted_ids = {row[0] for row in upsert_rows}
            delete_ids = [nid for nid in unique_nids if nid not in upserted_ids]

            sf_changes = (
                _fetch_author_sf_flags(session, sorted(pending.author_ids)) if pending.author_ids else []
            )
            blocked_tags = _fetch_blocked_tag_names(session) if pending.blocked_tags_dirty else None
            exclude_default = (
                _fetch_exclude_blocked_default(session) if pending.exclude_setting_dirty else None
            )
            aliased_tags = _fetch_aliased_tags(session) if pending.aliases_dirty else None
            return SnapshotDeltaPayload(
                delete_ids=delete_ids,
                delete_series_ids=sorted_delete_sids,
                upsert_rows=upsert_rows,
                blocked_tags=blocked_tags,
                exclude_blocked_default=exclude_default,
                special_follow_changes=sf_changes,
                aliased_tags=aliased_tags,
            )

    def attach_runtime(
        self,
        engine: Any,
        hook: Callable[[Any], None],
    ) -> None:
        engine_delta.attach_engine_runtime(self._session_factory, engine, hook)

    def detach_runtime(self) -> None:
        engine_delta.detach_engine_runtime(self._session_factory)
