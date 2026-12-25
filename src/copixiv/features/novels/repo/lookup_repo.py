"""Direct PostgreSQL lookups for novels, series bundles, folded cards, and sweeps."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, cast

from sqlalchemy import any_, func, or_, select
from sqlalchemy.orm import Session

from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.core.time import datetime_to_us
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.novel_snapshot import fold_series_rows
from copixiv.features.novels.schemas import NovelBase
from copixiv.query_engine.adapter import RustNovelQueryEngine

from .mapping import (
    StoredNovel,
    _novel_from_orm,
    _novel_from_record,
    _novel_with_names_select,
    hydrate_novel_links,
)


class SQLAlchemyNovelLookupRepository:
    """Direct PostgreSQL lookups shared by the novel read repository."""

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

    def hydrate_links(
        self,
        novels: Sequence[NovelBase | StoredNovel],
        *,
        source_service: Any | None = None,
        source_registry: Any | None = None,
    ) -> None:
        """Populate ``external_url`` and ``can_sync`` on materialized novels."""
        hydrate_novel_links(
            self.session,
            novels,
            source_service=source_service,
            source_registry=source_registry,
        )

    def get_by_id(self, novel_id: int) -> StoredNovel | None:
        row = self.session.execute(
            _novel_with_names_select().where(models.Novel.id == novel_id)
        ).one_or_none()
        if row is None:
            return None
        obj, author_name, series_name, is_sf = row
        return _novel_from_orm(
            obj,
            author_name=author_name,
            series_name=series_name,
            is_special_follow=bool(is_sf),
        )

    def get_existing_by_source_keys(
        self,
        source: str,
        source_keys: Iterable[str],
    ) -> dict[str, StoredNovel]:
        """Return ``{source_key: StoredNovel}`` for existing novels in *source*."""
        keys = sorted({str(k) for k in source_keys if k})
        if not keys:
            return {}
        rows = self.session.execute(
            _novel_with_names_select().where(
                models.Novel.source == source,
                models.Novel.source_key == any_(cast(Any, keys)),
            )
        ).all()
        return {
            str(obj.source_key): _novel_from_orm(
                obj,
                author_name=author_name,
                series_name=series_name,
                is_special_follow=bool(is_sf),
            )
            for obj, author_name, series_name, is_sf in rows
        }

    def get_series_paths_by_source_keys(
        self,
        source: str,
        series_keys: Iterable[str],
    ) -> dict[str, list[str]]:
        """Return ``{series_source_key: [path, ...]}`` for resolving existing series directories."""
        keys = sorted({str(k) for k in series_keys if k})
        if not keys:
            return {}
        rows = self.session.execute(
            select(models.Series.source_key, models.Novel.path)
            .select_from(models.Novel)
            .join(models.Series, models.Series.series_id == models.Novel.series_id)
            .where(
                models.Series.source == source,
                models.Series.source_key == any_(cast(Any, keys)),
                models.Novel.path.isnot(None),
            )
        ).all()
        grouped: dict[str, list[str]] = {}
        for skey, path in rows:
            if skey and path:
                grouped.setdefault(str(skey), []).append(path)
        return grouped

    def get_ids_missing_series_index(self, novel_ids: set[int]) -> set[int]:
        """Return *novel_ids* whose stored ``series_index`` is NULL (excluding retired series)."""
        if not novel_ids:
            return set()
        stmt = (
            select(models.Novel.id)
            .select_from(models.Novel)
            .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
            .where(
                models.Novel.id.in_(novel_ids),
                models.Novel.series_index.is_(None),
                or_(
                    models.Novel.series_id.is_(None),
                    models.Series.index_sync_retired_at.is_(None),
                ),
            )
        )
        return set(self.session.execute(stmt).scalars().all())

    def list_novel_ids_by_series(self, series_ids: Sequence[int]) -> list[int]:
        """Return every novel ID belonging to any series in *series_ids*."""
        unique_sids = sorted({int(sid) for sid in series_ids})
        if not unique_sids:
            return []
        rows = (
            self.session.execute(
                select(models.Novel.id).where(models.Novel.series_id == any_(cast(Any, unique_sids)))
            )
            .scalars()
            .all()
        )
        return sorted(int(nid) for nid in rows)

    def get_series_chapters(self, series_id: int) -> list[StoredNovel]:
        """Return all chapters of *series_id* ordered by chapter index then ID."""
        rows = self.session.execute(
            _novel_with_names_select()
            .where(models.Novel.series_id == series_id)
            .order_by(
                models.Novel.series_index.asc().nulls_last(),
                models.Novel.id.asc(),
            )
        ).all()
        return [
            _novel_from_orm(
                obj,
                author_name=author_name,
                series_name=series_name,
                is_special_follow=bool(is_sf),
            )
            for obj, author_name, series_name, is_sf in rows
        ]

    def get_series_book_bundle(self, series_id: int) -> tuple[dict[str, Any] | None, list[StoredNovel]]:
        """Return ``(series_meta, ordered_chapters)`` for *series_id*."""
        srow = self.session.execute(
            select(models.Series, models.Author.author_name)
            .outerjoin(models.Author, models.Author.author_id == models.Series.author_id)
            .where(models.Series.series_id == series_id)
        ).one_or_none()
        series_meta: dict[str, Any] | None = None
        if srow is not None:
            s_obj, author_name = srow
            series_meta = {
                "series_id": int(s_obj.series_id),
                "series_name": s_obj.series_name,
                "source": str(s_obj.source),
                "source_key": str(s_obj.source_key) if s_obj.source_key else None,
                "author_id": int(s_obj.author_id) if s_obj.author_id is not None else None,
                "author_name": author_name,
            }
        chapters = self.get_series_chapters(series_id)
        return series_meta, chapters

    def get_series_book_bundles(
        self,
        series_ids: Sequence[int],
    ) -> dict[int, tuple[dict[str, Any] | None, list[StoredNovel]]]:
        """Batch-fetch ``{series_id: (series_meta, ordered_chapters)}`` in 2 queries."""
        unique_sids = list(dict.fromkeys(int(sid) for sid in series_ids))
        if not unique_sids:
            return {}

        srows = self.session.execute(
            select(models.Series, models.Author.author_name)
            .outerjoin(models.Author, models.Author.author_id == models.Series.author_id)
            .where(models.Series.series_id == any_(cast(Any, unique_sids)))
        ).all()
        meta_by_sid: dict[int, dict[str, Any]] = {}
        for s_obj, author_name in srows:
            sid = int(s_obj.series_id)
            meta_by_sid[sid] = {
                "series_id": sid,
                "series_name": s_obj.series_name,
                "source": str(s_obj.source),
                "source_key": str(s_obj.source_key) if s_obj.source_key else None,
                "author_id": int(s_obj.author_id) if s_obj.author_id is not None else None,
                "author_name": author_name,
            }

        crows = self.session.execute(
            _novel_with_names_select()
            .where(models.Novel.series_id == any_(cast(Any, unique_sids)))
            .order_by(
                models.Novel.series_id.asc(),
                models.Novel.series_index.asc().nulls_last(),
                models.Novel.id.asc(),
            )
        ).all()
        chapters_by_sid: dict[int, list[StoredNovel]] = {sid: [] for sid in unique_sids}
        for obj, author_name, series_name, is_sf in crows:
            if obj.series_id is not None:
                chapters_by_sid.setdefault(int(obj.series_id), []).append(
                    _novel_from_orm(
                        obj,
                        author_name=author_name,
                        series_name=series_name,
                        is_special_follow=bool(is_sf),
                    )
                )

        return {sid: (meta_by_sid.get(sid), chapters_by_sid.get(sid, [])) for sid in unique_sids}

    def get_series_sources(self, series_ids: Iterable[int]) -> dict[int, str]:
        """Return ``{series_id: source}`` for each existing series in *series_ids*."""
        unique_sids = sorted({int(sid) for sid in series_ids})
        if not unique_sids:
            return {}
        rows = self.session.execute(
            select(models.Series.series_id, models.Series.source).where(
                models.Series.series_id == any_(cast(Any, unique_sids))
            )
        ).all()
        return {int(sid): str(src) for sid, src in rows}

    def get_folded_series_cards_by_ids(self, series_ids: Sequence[int]) -> dict[int, NovelBase]:
        """Return folded ``NovelBase`` cards for *series_ids* in two batch PostgreSQL queries."""
        unique_sids = list(dict.fromkeys(int(sid) for sid in series_ids))
        if not unique_sids:
            return {}

        srows = self.session.execute(
            select(
                models.Series.series_id,
                models.Series.series_name,
                models.Series.author_id,
                models.Author.author_name,
                func.coalesce(models.Author.is_special_follow, False),
                models.Series.source_key,
            )
            .select_from(models.Series)
            .outerjoin(models.Author, models.Author.author_id == models.Series.author_id)
            .where(models.Series.series_id == any_(cast(Any, unique_sids)))
        ).all()
        series_meta: dict[int, tuple[Any, ...]] = {int(r[0]): r for r in srows}

        rows = self.session.execute(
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
            .outerjoin(models.Author, models.Author.author_id == models.Novel.author_id)
            .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
            .where(models.Novel.series_id == any_(cast(Any, unique_sids)))
            .order_by(models.Novel.series_id, models.Novel.id)
        ).all()

        chapters_by_sid: dict[int, list[SlimNovelRecord]] = {}
        for r in rows:
            if r[4] is None:
                continue
            sid = int(r[4])
            chapters_by_sid.setdefault(sid, []).append(
                SlimNovelRecord(
                    id=int(r[0]),
                    title=r[1],
                    author_id=r[2],
                    author_name=r[3],
                    series_id=r[4],
                    series_name=r[5],
                    series_index=r[6],
                    text=int(r[7]),
                    like=int(r[8]),
                    view=int(r[9]),
                    has_epub=bool(r[10]),
                    file_missing=bool(r[11]),
                    body_locked=bool(r[18]),
                    create_time_us=int(datetime_to_us(r[12]) or 0),
                    source=str(r[13]),
                    source_key=str(r[14] or ""),
                    is_favourite=bool(r[15]),
                    is_special_follow=bool(r[16]),
                    tags=list(r[17]) if r[17] else [],
                    chapter_count=1,
                    is_series=False,
                )
            )

        out: dict[int, NovelBase] = {}
        for sid in unique_sids:
            chapters = chapters_by_sid.get(sid)
            if not chapters:
                continue
            srow = series_meta.get(sid)
            folded = fold_series_rows(
                sid,
                chapters,
                series_name=srow[1] if srow is not None else None,
                series_author_id=srow[2] if srow is not None else None,
                series_author_name=srow[3] if srow is not None else None,
                series_author_sf=bool(srow[4]) if srow is not None else None,
                series_source_key=str(srow[5]) if srow is not None and srow[5] else None,
            )
            out[sid] = _novel_from_record(folded)
        return out

    def get_folded_series_card(self, series_id: int) -> NovelBase | None:
        """Return the folded ``NovelBase`` card for *series_id* directly from PostgreSQL."""
        return self.get_folded_series_cards_by_ids([series_id]).get(int(series_id))

    def get_novels_by_ids(self, novel_ids: list[int]) -> list[StoredNovel]:
        """Return stored novel projections for the given IDs, in caller order."""
        if not novel_ids:
            return []
        rows = self.session.execute(_novel_with_names_select().where(models.Novel.id.in_(novel_ids))).all()
        novels = [
            _novel_from_orm(
                obj,
                author_name=author_name,
                series_name=series_name,
                is_special_follow=bool(is_sf),
            )
            for obj, author_name, series_name, is_sf in rows
        ]
        by_id = {n.id: n for n in novels}
        return [by_id[nid] for nid in novel_ids if nid in by_id]

    def get_latest_novel_by_ids(self, novel_ids: list[int]) -> StoredNovel | None:
        """Return the highest-ID stored novel among *novel_ids*."""
        if not novel_ids:
            return None
        row = self.session.execute(
            _novel_with_names_select()
            .where(models.Novel.id.in_(novel_ids))
            .order_by(models.Novel.id.desc())
            .limit(1)
        ).one_or_none()
        if row is None:
            return None
        obj, author_name, series_name, is_sf = row
        return _novel_from_orm(
            obj,
            author_name=author_name,
            series_name=series_name,
            is_special_follow=bool(is_sf),
        )

    def list_all_ids(self) -> set[int]:
        """Return every novel ID currently stored in PostgreSQL."""
        rows = self.session.execute(select(models.Novel.id)).scalars().all()
        return {int(nid) for nid in rows}

    def list_all_id_paths(self) -> list[tuple[int, str | None]]:
        """Return ``(id, path)`` for every novel currently stored in PostgreSQL."""
        rows = self.session.execute(select(models.Novel.id, models.Novel.path)).all()
        return [(int(nid), path) for nid, path in rows]

    def iter_epub_sweep_page(
        self, after_id: int | None, limit: int
    ) -> list[tuple[int, str | None, bool, bool]]:
        """Return one keyset page of ``(id, path, has_epub, file_missing)`` ordered by ``id``."""
        stmt = select(
            models.Novel.id,
            models.Novel.path,
            models.Novel.has_epub,
            models.Novel.file_missing,
        )
        if after_id is not None:
            stmt = stmt.where(models.Novel.id > after_id)
        return [
            (int(nid), path, bool(has_e), bool(missing))
            for nid, path, has_e, missing in self.session.execute(
                stmt.order_by(models.Novel.id).limit(limit)
            ).fetchall()
        ]
