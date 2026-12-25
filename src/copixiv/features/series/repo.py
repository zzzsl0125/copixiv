"""Series repository for CRUD, aggregate queries, and chapter-index repair queries."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import case, func, or_, update
from sqlalchemy import select as _select
from sqlalchemy.orm import Session

from copixiv.core.models import SOURCE_PIXIV
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.base import model_to_dict

_SIGNED_INT_RE = re.compile(r"^-?\d+$")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _parse_signed_int64(text: str) -> int | None:
    if not text or not _SIGNED_INT_RE.fullmatch(text):
        return None
    value = int(text)
    return value if _INT64_MIN <= value <= _INT64_MAX else None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLAlchemySeriesRepository:
    """Repository for series CRUD and statistics."""

    DRAFT_COLUMNS = (
        "id",
        "source_key",
        "author_id",
        "series_index",
    )

    def __init__(self, session: Session):
        self.session = session

    def get_by_id(self, series_id: int) -> dict | None:
        series = self.session.get(models.Series, series_id)
        if series is None:
            return None
        return model_to_dict(series)

    def get_by_source_key(self, source: str, source_key: str) -> dict | None:
        """Look up a series row strictly by ``(source, source_key)``."""
        series = self.session.execute(
            _select(models.Series).where(
                models.Series.source == source,
                models.Series.source_key == source_key,
            )
        ).scalar_one_or_none()
        if series is None:
            return None
        return model_to_dict(series)

    def get_ids_by_source_keys(self, source: str, source_keys: Iterable[str]) -> dict[str, int]:
        """Return ``{source_key: series_id}`` for existing series under *source*."""
        unique = sorted({str(k) for k in source_keys if k})
        if not unique:
            return {}
        rows = self.session.execute(
            _select(models.Series.source_key, models.Series.series_id).where(
                models.Series.source == source,
                models.Series.source_key.in_(unique),
            )
        ).all()
        return {str(skey): int(sid) for skey, sid in rows if skey}

    def get_source_keys_by_ids(self, series_ids: Iterable[int]) -> dict[int, str]:
        """Return ``{series_id: source_key}`` for existing series in *series_ids*."""
        unique = sorted({int(sid) for sid in series_ids})
        if not unique:
            return {}
        rows = self.session.execute(
            _select(models.Series.series_id, models.Series.source_key).where(
                models.Series.series_id.in_(unique)
            )
        ).all()
        return {int(sid): str(skey) for sid, skey in rows if skey}

    def update_series_name(self, series_id: int, name: str) -> None:
        """Write ``series.series_name`` if distinct from the current value."""
        updated = self.session.execute(
            update(models.Series)
            .where(
                models.Series.series_id == series_id,
                models.Series.series_name.is_distinct_from(name),
            )
            .values(series_name=name)
            .returning(models.Series.series_id)
        ).scalar_one_or_none()
        if updated is not None:
            novel_ids = [
                int(nid)
                for nid in self.session.execute(
                    _select(models.Novel.id).where(models.Novel.series_id == series_id)
                )
                .scalars()
                .all()
            ]
            if novel_ids:
                engine_delta.record_novel_upserts(self.session, novel_ids)
            engine_delta.record_series_dirty(self.session, [series_id])

    def update_series_indices(self, updates: Mapping[int, int | None]) -> None:
        """Update ``series_index`` in bulk by primary key for existing novels."""
        if not updates:
            return
        self.session.execute(
            update(models.Novel),
            [{"id": nid, "series_index": idx} for nid, idx in updates.items()],
        )
        engine_delta.record_novel_upserts(self.session, updates.keys())

    def count_novels_by_series(self, series_id: int) -> int:
        """Return how many novels currently point to *series_id*."""
        return int(
            self.session.execute(
                _select(func.count()).select_from(models.Novel).where(models.Novel.series_id == series_id)
            ).scalar_one()
        )

    def single_book_series_missing_index(self) -> list[int]:
        """Rows that are the only volume of their Pixiv series and have no index."""
        return list(
            self.session.execute(
                _select(models.Novel.id)
                .join(models.Series, models.Series.series_id == models.Novel.series_id)
                .where(
                    models.Novel.source == SOURCE_PIXIV,
                    models.Series.source == SOURCE_PIXIV,
                    models.Novel.series_id.isnot(None),
                    models.Novel.series_index.is_(None),
                    models.Series.index_sync_retired_at.is_(None),
                    ~models.Novel.series_id.in_(
                        _select(models.Novel.series_id)
                        .where(models.Novel.series_id.isnot(None), models.Novel.source == SOURCE_PIXIV)
                        .group_by(models.Novel.series_id)
                        .having(func.count(models.Novel.id) > 1)
                    ),
                )
            )
            .scalars()
            .all()
        )

    def series_with_empty_index(self) -> list[int]:
        """Pixiv series with at least one chapter number missing."""
        return [
            int(sid)
            for sid in self.session.execute(
                _select(models.Novel.series_id)
                .join(models.Series, models.Series.series_id == models.Novel.series_id)
                .where(
                    models.Novel.source == SOURCE_PIXIV,
                    models.Series.source == SOURCE_PIXIV,
                    models.Novel.series_id.isnot(None),
                    models.Novel.series_index.is_(None),
                    models.Series.index_sync_retired_at.is_(None),
                )
                .distinct()
            )
            .scalars()
            .all()
            if sid is not None
        ]

    @classmethod
    def _draft_columns(cls) -> list:
        return [getattr(models.Novel, name) for name in cls.DRAFT_COLUMNS]

    def novels_of_series(self, series_id: int) -> list[dict]:
        """Return column dicts for novels belonging to *series_id*, ordered by id."""
        return [
            dict(row._mapping)
            for row in self.session.execute(
                _select(*self._draft_columns())
                .where(models.Novel.series_id == series_id)
                .order_by(models.Novel.id)
            ).all()
        ]

    def search_series(
        self,
        q: str = "",
        *,
        source: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search series by exact ID, ``source_key``, or name substring."""
        capped_limit = max(1, min(int(limit), 50))
        cleaned = (q or "").strip()
        parsed_id = _parse_signed_int64(cleaned)
        novel_count_expr = func.count(models.Novel.id).label("novel_count")

        stmt = (
            _select(
                models.Series.series_id,
                models.Series.series_name,
                models.Series.source,
                models.Series.source_key,
                models.Series.author_id,
                novel_count_expr,
            )
            .outerjoin(models.Novel, models.Novel.series_id == models.Series.series_id)
            .group_by(
                models.Series.series_id,
                models.Series.series_name,
                models.Series.source,
                models.Series.source_key,
                models.Series.author_id,
            )
        )

        if source is not None:
            cleaned_source = source.strip()
            if cleaned_source:
                stmt = stmt.where(models.Series.source == cleaned_source)

        if cleaned:
            pattern = f"%{_escape_like(cleaned)}%"
            name_match = models.Series.series_name.ilike(pattern, escape="\\")
            key_match = models.Series.source_key.ilike(pattern, escape="\\")
            predicates: list[Any] = [name_match, key_match]
            if parsed_id is not None:
                predicates.append(models.Series.series_id == parsed_id)
            stmt = stmt.where(or_(*predicates))

        order_by: list[Any] = []
        if cleaned:
            exact_clauses: list[Any] = [func.lower(models.Series.source_key) == cleaned.lower()]
            if parsed_id is not None:
                exact_clauses.append(models.Series.series_id == parsed_id)
            order_by.append(case((or_(*exact_clauses), 0), else_=1))
        order_by.extend([novel_count_expr.desc(), models.Series.series_id.asc()])

        rows = self.session.execute(stmt.order_by(*order_by).limit(capped_limit)).all()
        return [
            {
                "series_id": int(row.series_id),
                "series_name": row.series_name,
                "source": str(row.source),
                "source_key": str(row.source_key or ""),
                "author_id": int(row.author_id) if row.author_id is not None else None,
                "novel_count": int(row.novel_count or 0),
            }
            for row in rows
        ]

    def get_search_item(self, series_id: int) -> dict[str, Any] | None:
        """Return a single :class:`SeriesSearchItem` dict for *series_id*."""
        series = self.session.get(models.Series, series_id)
        if series is None:
            return None
        return {
            "series_id": int(series.series_id),
            "series_name": series.series_name,
            "source": str(series.source),
            "source_key": str(series.source_key or ""),
            "author_id": int(series.author_id) if series.author_id is not None else None,
            "novel_count": self.count_novels_by_series(series_id),
        }
