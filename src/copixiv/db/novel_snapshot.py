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
]


@dataclass(frozen=True)
class SnapshotDeltaPayload:
    delete_ids: list[int]
    upsert_rows: list[SlimNovelRecord]
    blocked_tags: list[str] | None
    exclude_blocked_default: bool | None
    special_follow_changes: list[tuple[int, bool]]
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
            models.Novel.source_key,
            models.Novel.is_favourite,
            func.coalesce(models.Author.is_special_follow, False),
            models.Novel.tags,
            models.Novel.body_locked,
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
            models.Novel.source_key,
            models.Novel.is_favourite,
            func.coalesce(models.Author.is_special_follow, False),
            models.Novel.tags,
            models.Novel.body_locked,
            models.Series.author_id,
            series_author.author_name,
            func.coalesce(series_author.is_special_follow, False),
            models.Series.source_key,
            func.coalesce(models.Series.source, models.Novel.source),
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


def _row_to_record(row) -> SlimNovelRecord:
    ct_us = datetime_to_us(row[12])
    return SlimNovelRecord(
        id=int(row[0]),
        title=row[1],
        author_id=row[2],
        author_name=row[3],
        series_id=row[4],
        series_name=row[5],
        series_index=row[6],
        text=int(row[7]),
        like=int(row[8]),
        view=int(row[9]),
        has_epub=bool(row[10]),
        file_missing=bool(row[11]),
        body_locked=bool(row[18]),
        create_time_us=int(ct_us) if ct_us is not None else 0,
        source=str(row[13]),
        source_key=str(row[14] or ""),
        is_favourite=bool(row[15]),
        is_special_follow=bool(row[16]),
        tags=list(row[17]) if row[17] else [],
        chapter_count=1,
        is_series=False,
    )


def fold_series_rows(
    series_id: int,
    chapters: Sequence[SlimNovelRecord],
    *,
    series_name: str | None = None,
    series_author_id: int | None = None,
    series_author_name: str | None = None,
    series_author_sf: bool | None = None,
    series_source: str | None = None,
    series_source_key: str | None = None,
) -> SlimNovelRecord:
    """Fold ordered/unordered chapter records of *series_id* into one logical series record."""
    if not chapters:
        raise ValueError(f"fold_series_rows requires at least one chapter (series_id={series_id})")

    rep = max(chapters, key=lambda r: r.id)
    first_ch_series_name = next((ch.series_name for ch in chapters if ch.series_name), None)
    book_series_name = (series_name or "").strip() or first_ch_series_name or None
    book_title = book_series_name or rep.title

    if series_author_id is not None:
        author_id: int | None = int(series_author_id)
        author_name = (
            (series_author_name or "").strip()
            or rep.author_name
            or next((ch.author_name for ch in chapters if ch.author_name), None)
        )
        is_sf = bool(series_author_sf)
    else:
        author_ch = (
            rep
            if rep.author_id is not None
            else next((ch for ch in chapters if ch.author_id is not None), rep)
        )
        author_id = author_ch.author_id
        author_name = author_ch.author_name
        is_sf = bool(author_ch.is_special_follow)

    total_text = min(sum(max(0, int(ch.text)) for ch in chapters), _I32_MAX)
    max_like = max(int(ch.like) for ch in chapters)
    max_view = max(int(ch.view) for ch in chapters)
    agg_has_epub = any(ch.has_epub for ch in chapters)
    agg_file_missing = all(ch.file_missing for ch in chapters)
    agg_body_locked = any(ch.body_locked for ch in chapters)
    max_create_time_us = max(ch.create_time_us for ch in chapters)
    any_fav = any(ch.is_favourite for ch in chapters)
    union_tags = sorted({tag for ch in chapters for tag in ch.tags})

    return SlimNovelRecord(
        id=rep.id,
        title=book_title,
        author_id=author_id,
        author_name=author_name,
        series_id=series_id,
        series_name=book_series_name,
        series_index=None,
        text=total_text,
        like=max_like,
        view=max_view,
        has_epub=agg_has_epub,
        file_missing=agg_file_missing,
        body_locked=agg_body_locked,
        create_time_us=max_create_time_us,
        source=(series_source or "").strip() or rep.source,
        source_key=(series_source_key or "").strip(),
        is_favourite=any_fav,
        is_special_follow=is_sf,
        tags=union_tags,
        chapter_count=len(chapters),
        is_series=True,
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
    group_meta: tuple[str | None, int | None, str | None, bool, str | None, str | None] = (
        None,
        None,
        None,
        False,
        None,
        None,
    )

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
                series_source_key=group_meta[4],
                series_source=group_meta[5],
            )
            group_rows.clear()
        if not group_rows:
            current_sid = sid
            group_meta = (
                row[5],
                row[19],
                row[20],
                bool(row[21]),
                str(row[22]) if row[22] else None,
                str(row[23]) if row[23] else None,
            )
        group_rows.append(_row_to_record(row))

    if current_sid is not None and group_rows:
        yield fold_series_rows(
            current_sid,
            group_rows,
            series_name=group_meta[0],
            series_author_id=group_meta[1],
            series_author_name=group_meta[2],
            series_author_sf=group_meta[3],
            series_source_key=group_meta[4],
            series_source=group_meta[5],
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
        batch = [_row_to_record(row) for row in partition]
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
        out.extend((_row_to_record(row), str(row[19])) for row in rows)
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
    ) -> tuple[list[str], bool]:
        """Stream all novels and block metadata under one consistent PG snapshot."""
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
            return blocked_tags, exclude_default

    def fetch_delta_payload(
        self,
        pending: Any,
    ) -> SnapshotDeltaPayload:
        with self._snapshot_session() as session:
            folded_sources = fetch_folded_sources(session, self._default_fold_sources)
            dirty_nids: set[int] = {int(nid) for nid in pending.novel_ids}
            dirty_sids: set[int] = {int(sid) for sid in getattr(pending, "series_ids", ())}
            known_series_sources: dict[int, str] = {
                int(sid): str(src) for sid, src in getattr(pending, "series_sources", {}).items() if src
            }

            # Expand Author.author_name changes into affected novels & series.
            author_name_ids = sorted({int(aid) for aid in getattr(pending, "author_name_changed_ids", ())})
            if author_name_ids:
                for nid in (
                    session.execute(
                        select(models.Novel.id).where(models.Novel.author_id.in_(author_name_ids))
                    )
                    .scalars()
                    .all()
                ):
                    dirty_nids.add(int(nid))
                for sid, src in session.execute(
                    select(models.Series.series_id, models.Series.source).where(
                        models.Series.author_id.in_(author_name_ids)
                    )
                ).all():
                    dirty_sids.add(int(sid))
                    if src:
                        known_series_sources[int(sid)] = str(src)

            # Expand Series.series_name changes for unfolded sources into affected chapters.
            series_name_ids = sorted({int(sid) for sid in getattr(pending, "series_name_changed_ids", ())})
            if series_name_ids:
                s_map = _fetch_series_sources_by_ids(session, series_name_ids)
                unfolded_renamed = [
                    sid
                    for sid in series_name_ids
                    if (s_map.get(sid) or known_series_sources.get(sid)) not in folded_sources
                ]
                if unfolded_renamed:
                    for nid in (
                        session.execute(
                            select(models.Novel.id).where(models.Novel.series_id.in_(unfolded_renamed))
                        )
                        .scalars()
                        .all()
                    ):
                        dirty_nids.add(int(nid))

            unique_nids = sorted(dirty_nids)
            fetched_rows = (
                _fetch_novel_rows_with_series_source_by_ids(session, unique_nids) if unique_nids else []
            )

            individual_upserts: list[SlimNovelRecord] = []
            folded_affected_sids: set[int] = set()
            for row, series_source in fetched_rows:
                if row.series_id is not None and series_source in folded_sources:
                    folded_affected_sids.add(int(row.series_id))
                else:
                    individual_upserts.append(row)

            pending_sids = sorted(dirty_sids)
            series_source_map = _fetch_series_sources_by_ids(session, pending_sids) if pending_sids else {}
            deleted_folded_sids: set[int] = set()
            for sid in pending_sids:
                db_src = series_source_map.get(sid)
                if db_src is not None:
                    if db_src in folded_sources:
                        folded_affected_sids.add(sid)
                else:
                    # Series row no longer exists in PG. Never emit delete_series_ids for
                    # sources known to be unfolded (or when no sources are folded at all).
                    captured_src = known_series_sources.get(sid)
                    if captured_src is not None:
                        if captured_src in folded_sources:
                            deleted_folded_sids.add(sid)
                    elif folded_sources:
                        deleted_folded_sids.add(sid)

            sorted_folded_sids = sorted(folded_affected_sids)
            series_upserts = (
                _fetch_folded_series_rows(session, sorted_folded_sids) if sorted_folded_sids else []
            )
            upserted_sids = {int(r.series_id) for r in series_upserts if r.series_id is not None}
            # Folded series that still have chapters are updated in-place via DocKey::Series(sid);
            # only emit delete_series_ids when a folded series was deleted or lost its last chapter.
            delete_series_ids = sorted(deleted_folded_sids | (folded_affected_sids - upserted_sids))

            upsert_rows = individual_upserts + series_upserts
            upserted_individual_ids = {row.id for row in individual_upserts}
            delete_ids = [nid for nid in unique_nids if nid not in upserted_individual_ids]

            sf_changes = (
                _fetch_author_sf_flags(session, sorted(pending.author_ids)) if pending.author_ids else []
            )
            blocked_tags = _fetch_blocked_tag_names(session) if pending.blocked_tags_dirty else None
            exclude_default = (
                _fetch_exclude_blocked_default(session) if pending.exclude_setting_dirty else None
            )
            return SnapshotDeltaPayload(
                delete_ids=delete_ids,
                delete_series_ids=delete_series_ids,
                upsert_rows=upsert_rows,
                blocked_tags=blocked_tags,
                exclude_blocked_default=exclude_default,
                special_follow_changes=sf_changes,
            )

    def attach_runtime(
        self,
        engine: Any,
        hook: Callable[[Any], None],
        *,
        on_detach: Callable[[], None] | None = None,
    ) -> None:
        engine_delta.attach_engine_runtime(
            self._session_factory,
            engine,
            hook,
            on_detach=on_detach,
        )

    def detach_runtime(self) -> None:
        engine_delta.detach_engine_runtime(self._session_factory)
