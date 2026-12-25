"""Author repository."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, tuple_
from sqlalchemy import delete as _delete
from sqlalchemy import select as _select
from sqlalchemy import update as _update
from sqlalchemy.orm import Session

from copixiv.core.exceptions import NotFoundError
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.base import model_to_dict

_AUTHOR_UPDATE_COOLDOWN = timedelta(hours=23)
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


class SQLAlchemyAuthorRepository:
    """Repository for author CRUD and statistics."""

    def __init__(self, session: Session):
        self.session = session

    def get_by_id(self, author_id: int) -> dict | None:
        author = self.session.get(models.Author, author_id)
        if author is None:
            return None
        return model_to_dict(author)

    def get_by_source_key(self, source: str, source_key: str) -> dict | None:
        """Look up an author row strictly by ``(source, source_key)``."""
        author = self.session.execute(
            _select(models.Author).where(
                models.Author.source == source,
                models.Author.source_key == source_key,
            )
        ).scalar_one_or_none()
        if author is None:
            return None
        return model_to_dict(author)

    def get_names_by_source_keys(self, source: str, source_keys: set[str]) -> dict[str, str]:
        """Batch lookup: return ``{source_key: author_name}`` for known non-NULL names."""
        keys = {str(k) for k in source_keys if k}
        if not keys:
            return {}
        rows = self.session.execute(
            _select(models.Author.source_key, models.Author.author_name).where(
                models.Author.source == source,
                models.Author.source_key.in_(keys),
                models.Author.author_name.isnot(None),
            )
        ).fetchall()
        return {str(row.source_key): row.author_name for row in rows}

    def count_novels_by_author(self, author_id: int) -> int:
        """How many novels in the library currently point at *author_id*.

        Used by the editor's author-id preview: "库内已有 12 本" is how the
        user confirms the id they typed is the author they meant (the ``author``
        row's own ``novel_count`` is an aggregate refreshed by the ingest
        pipeline, not a live count).  Served by ``ix_novel_author_id``.
        """
        return int(
            self.session.execute(
                _select(func.count()).select_from(models.Novel).where(models.Novel.author_id == author_id)
            ).scalar_one()
        )

    def was_updated_today_by_source_key(
        self,
        source: str,
        source_key: str,
        *,
        cooldown_hours: int | None = None,
    ) -> bool:
        """Check update cooldown strictly by ``(source, source_key)``."""
        if cooldown_hours is not None and cooldown_hours <= 0:
            return False
        author = self.session.execute(
            _select(models.Author).where(
                models.Author.source == source,
                models.Author.source_key == source_key,
            )
        ).scalar_one_or_none()
        if author and author.last_update:
            window = (
                timedelta(hours=cooldown_hours) if cooldown_hours is not None else _AUTHOR_UPDATE_COOLDOWN
            )
            return (datetime.now(UTC) - author.last_update) < window
        return False

    def list_by_source_and_name(self, source: str, author_name: str) -> list[models.Author]:
        """Return authors matching *(source, author_name)* case-insensitively."""
        cleaned = (author_name or "").strip().lower()
        if not cleaned:
            return []
        stmt = (
            _select(models.Author)
            .where(
                models.Author.source == source,
                models.Author.author_name.isnot(None),
                func.lower(func.trim(models.Author.author_name)) == cleaned,
            )
            .order_by(models.Author.author_id.asc())
        )
        return list(self.session.execute(stmt).scalars().all())

    def find_updated_names_within(
        self,
        source: str,
        author_names: Sequence[str],
        cooldown_hours: int,
    ) -> set[str]:
        """Return normalized lowercase author names under *source* updated within *cooldown_hours*."""
        if cooldown_hours <= 0:
            return set()
        normalized = list(
            dict.fromkeys(cleaned for raw in author_names if (cleaned := (raw or "").strip().lower()))
        )
        if not normalized:
            return set()
        cutoff = datetime.now(UTC) - timedelta(hours=cooldown_hours)
        norm_col = func.lower(func.trim(models.Author.author_name))
        stmt = (
            _select(norm_col)
            .where(
                models.Author.source == source,
                models.Author.author_name.isnot(None),
                models.Author.last_update.isnot(None),
                models.Author.last_update >= cutoff,
                norm_col.in_(normalized),
            )
            .distinct()
        )
        return {str(name) for name in self.session.execute(stmt).scalars().all() if name}

    def find_names_with_last_update(
        self,
        source: str,
        author_names: Sequence[str],
    ) -> set[str]:
        """Return normalized lowercase author names under *source* that have a recorded ``last_update``."""
        normalized = list(
            dict.fromkeys(cleaned for raw in author_names if (cleaned := (raw or "").strip().lower()))
        )
        if not normalized:
            return set()
        norm_col = func.lower(func.trim(models.Author.author_name))
        stmt = (
            _select(norm_col)
            .where(
                models.Author.source == source,
                models.Author.author_name.isnot(None),
                models.Author.last_update.isnot(None),
                norm_col.in_(normalized),
            )
            .distinct()
        )
        return {str(name) for name in self.session.execute(stmt).scalars().all() if name}

    def was_any_updated_within(
        self,
        source: str,
        author_name: str,
        cooldown_hours: int,
    ) -> bool:
        """Return whether any matching author row for *(source, author_name)* is inside cooldown."""
        return bool(self.find_updated_names_within(source, (author_name,), cooldown_hours))

    def touch_last_update_by_source_name(self, source: str, author_name: str) -> None:
        """Update ``last_update`` for all author rows matching *(source, author_name)*."""
        cleaned = (author_name or "").strip().lower()
        if not cleaned:
            return
        self.session.execute(
            _update(models.Author)
            .where(
                models.Author.source == source,
                models.Author.author_name.isnot(None),
                func.lower(func.trim(models.Author.author_name)) == cleaned,
            )
            .values(last_update=datetime.now(UTC))
        )

    def update_author_name(self, author_id: int, name: str) -> None:
        """Write *name* to the author row and mark linked novels/series dirty."""
        updated = self.session.execute(
            _update(models.Author)
            .where(
                models.Author.author_id == author_id,
                models.Author.author_name.is_distinct_from(name),
            )
            .values(author_name=name)
            .returning(models.Author.author_id)
        ).scalar_one_or_none()
        if updated is None:
            return
        novel_ids = [
            int(nid)
            for nid in self.session.execute(
                _select(models.Novel.id).where(models.Novel.author_id == author_id)
            )
            .scalars()
            .all()
        ]
        if novel_ids:
            engine_delta.record_novel_upserts(self.session, novel_ids)
        owned_series_ids = [
            int(sid)
            for sid in self.session.execute(
                _select(models.Series.series_id).where(models.Series.author_id == author_id)
            )
            .scalars()
            .all()
        ]
        if owned_series_ids:
            engine_delta.record_series_dirty(self.session, owned_series_ids)

    def update_author_name_by_source_key(self, source: str, source_key: str, name: str) -> None:
        """Update ``author_name`` for ``(source, source_key)`` and mark linked rows dirty."""
        aid = self.session.execute(
            _select(models.Author.author_id).where(
                models.Author.source == source,
                models.Author.source_key == source_key,
            )
        ).scalar_one_or_none()
        if aid is not None:
            self.update_author_name(int(aid), name)

    def update_last_update(self, author_id: int) -> None:
        self.session.execute(
            _update(models.Author)
            .where(models.Author.author_id == author_id)
            .values(last_update=datetime.now(UTC))
        )

    def delete_author_and_data(self, author_id: int) -> list[str]:
        rows = self.session.execute(
            _select(
                models.Novel.id,
                models.Novel.path,
                models.Novel.series_id,
                models.Novel.source,
                models.Novel.source_key,
            ).where(models.Novel.author_id == author_id)
        ).all()
        novel_ids = [r[0] for r in rows]
        paths = [r[1] for r in rows if r[1]]
        affected_series_ids = {r[2] for r in rows if r[2] is not None}
        source_key_pairs = [(r[3], r[4]) for r in rows if r[3] and r[4]]

        owned_series_ids = set(
            self.session.execute(_select(models.Series.series_id).where(models.Series.author_id == author_id))
            .scalars()
            .all()
        )

        if novel_ids:
            # failed_novel has no FK to novel; clear ledger rows by (source, source_key).
            if source_key_pairs:
                self.session.execute(
                    _delete(models.FailedNovel).where(
                        tuple_(models.FailedNovel.source, models.FailedNovel.source_key).in_(source_key_pairs)
                    )
                )
            self.session.execute(_delete(models.Novel).where(models.Novel.id.in_(novel_ids)))
            engine_delta.record_novel_deletes(self.session, novel_ids)
            self.session.flush()
        engine_delta.record_authors_dirty(self.session, [author_id])

        check_series = affected_series_ids | owned_series_ids
        if check_series:
            series_sources = {
                int(sid): str(src)
                for sid, src in self.session.execute(
                    _select(models.Series.series_id, models.Series.source).where(
                        models.Series.series_id.in_(check_series)
                    )
                ).all()
                if src
            }
            engine_delta.record_series_dirty(
                self.session,
                check_series,
                series_sources=series_sources,
            )
            non_empty_series = set(
                self.session.execute(
                    _select(models.Novel.series_id).where(models.Novel.series_id.in_(check_series)).distinct()
                )
                .scalars()
                .all()
            )
            empty_series = check_series - non_empty_series
            if empty_series:
                self.session.execute(_delete(models.Series).where(models.Series.series_id.in_(empty_series)))
        else:
            non_empty_series = set()

        self.session.execute(_delete(models.Author).where(models.Author.author_id == author_id))
        if non_empty_series:
            remaining_author_subq = (
                _select(func.max(models.Novel.author_id))
                .where(models.Novel.series_id == models.Series.series_id)
                .scalar_subquery()
            )
            self.session.execute(
                _update(models.Series)
                .where(
                    models.Series.series_id.in_(non_empty_series),
                    models.Series.author_id.is_(None),
                )
                .values(author_id=remaining_author_subq)
            )
        return paths

    def get_special_follow_author_ids(self) -> list[int]:
        return list(
            self.session.execute(
                _select(models.Author.author_id).where(models.Author.is_special_follow.is_(True))
            )
            .scalars()
            .all()
        )

    def get_special_follow_authors_by_source(self) -> dict[str, list[str]]:
        """Return ``{source: [source_key, ...]}`` for specially-followed authors."""
        rows = self.session.execute(
            _select(models.Author.source, models.Author.source_key)
            .where(models.Author.is_special_follow.is_(True))
            .order_by(models.Author.source, models.Author.author_id)
        ).all()
        grouped: dict[str, list[str]] = {}
        for source, source_key in rows:
            if source and source_key:
                grouped.setdefault(str(source), []).append(str(source_key))
        return grouped

    def get_special_follow_targets(self, source: str) -> tuple[list[str], list[str]]:
        """Return ``(author_names, existing_book_keys)`` for specially-followed authors of *source*."""
        author_rows = self.session.execute(
            _select(models.Author.author_id, models.Author.author_name)
            .where(
                models.Author.source == source,
                models.Author.is_special_follow.is_(True),
            )
            .order_by(models.Author.author_id.asc())
        ).all()
        if not author_rows:
            return [], []

        author_ids = [int(row.author_id) for row in author_rows]
        author_names: list[str] = []
        seen_names: set[str] = set()
        for _, raw_name in author_rows:
            cleaned = (raw_name or "").strip()
            lowered = cleaned.lower()
            if cleaned and lowered not in seen_names:
                seen_names.add(lowered)
                author_names.append(cleaned)

        book_keys: list[str] = []
        seen_books: set[str] = set()
        series_rows = (
            self.session.execute(
                _select(models.Series.source_key)
                .where(
                    models.Series.source == source,
                    models.Series.author_id.in_(author_ids),
                )
                .order_by(models.Series.series_id.desc())
            )
            .scalars()
            .all()
        )
        for raw_key in series_rows:
            cleaned_key = (raw_key or "").strip()
            if cleaned_key and cleaned_key not in seen_books:
                seen_books.add(cleaned_key)
                book_keys.append(cleaned_key)

        return author_names, book_keys

    def toggle_special_follow(self, author_id: int) -> None:
        result = self.session.execute(
            _update(models.Author)
            .where(models.Author.author_id == author_id)
            .values(is_special_follow=~models.Author.is_special_follow)
            .returning(models.Author.is_special_follow)
        ).scalar_one_or_none()
        if result is None:
            raise NotFoundError(f"Author {author_id} not found")
        engine_delta.record_authors_dirty(self.session, [author_id])

    def search_authors(
        self,
        q: str = "",
        *,
        source: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search authors by exact ID, ``source_key``, or name substring."""
        capped_limit = max(1, min(int(limit), 50))
        cleaned = (q or "").strip()
        parsed_id = _parse_signed_int64(cleaned)
        novel_count_expr = func.count(models.Novel.id).label("novel_count")

        stmt = (
            _select(
                models.Author.author_id,
                models.Author.author_name,
                models.Author.source,
                models.Author.source_key,
                novel_count_expr,
            )
            .outerjoin(models.Novel, models.Novel.author_id == models.Author.author_id)
            .group_by(
                models.Author.author_id,
                models.Author.author_name,
                models.Author.source,
                models.Author.source_key,
            )
        )

        if source is not None:
            cleaned_source = source.strip()
            if cleaned_source:
                stmt = stmt.where(models.Author.source == cleaned_source)

        if cleaned:
            pattern = f"%{_escape_like(cleaned)}%"
            name_match = models.Author.author_name.ilike(pattern, escape="\\")
            key_match = models.Author.source_key.ilike(pattern, escape="\\")
            predicates: list[Any] = [name_match, key_match]
            if parsed_id is not None:
                predicates.append(models.Author.author_id == parsed_id)
            stmt = stmt.where(or_(*predicates))

        order_by: list[Any] = []
        if cleaned:
            exact_clauses: list[Any] = [func.lower(models.Author.source_key) == cleaned.lower()]
            if parsed_id is not None:
                exact_clauses.append(models.Author.author_id == parsed_id)
            order_by.append(case((or_(*exact_clauses), 0), else_=1))
        order_by.extend([novel_count_expr.desc(), models.Author.author_id.asc()])

        rows = self.session.execute(stmt.order_by(*order_by).limit(capped_limit)).all()
        return [
            {
                "author_id": int(row.author_id),
                "author_name": row.author_name,
                "source": str(row.source),
                "source_key": str(row.source_key or ""),
                "novel_count": int(row.novel_count or 0),
            }
            for row in rows
        ]

    def get_search_item(self, author_id: int) -> dict[str, Any] | None:
        """Return a single :class:`AuthorSearchItem` dict for *author_id*."""
        author = self.session.get(models.Author, author_id)
        if author is None:
            return None
        return {
            "author_id": int(author.author_id),
            "author_name": author.author_name,
            "source": str(author.source),
            "source_key": str(author.source_key or ""),
            "novel_count": self.count_novels_by_author(author_id),
        }
