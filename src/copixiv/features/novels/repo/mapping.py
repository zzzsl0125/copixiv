"""Value objects, field constants, and ORM/Rust mappers for novel read repositories."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import any_, func, select
from sqlalchemy.orm import Session

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_LOCAL
from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.core.sources import SourceCapability, SourceRuntimeConfig
from copixiv.core.time import datetime_to_us, us_to_datetime
from copixiv.db import models
from copixiv.features.novels.schemas import NovelBase

if TYPE_CHECKING:
    import copixiv_rs

COUNT_CAP = 5000

_INT_FILTER_COLS = frozenset(
    {
        "id",
        "author_id",
        "series_id",
        "like",
        "view",
        "text",
        "series_index",
        "has_epub",
    }
)
_STR_FILTER_COLS = frozenset(
    {
        "title",
        "author_name",
        "series_name",
        "source",
        "source_key",
    }
)
_FILTERABLE_NOVEL_FIELDS = _INT_FILTER_COLS | _STR_FILTER_COLS
_SORTABLE_NOVEL_FIELDS = _INT_FILTER_COLS | frozenset(
    {
        "create_time",
        "title",
        "author_name",
        "series_name",
        "random",
    }
)
_VALID_CONDITION_FIELDS = _FILTERABLE_NOVEL_FIELDS | frozenset(
    {
        "tags",
        "exclude_tags",
        "keyword",
        "is_favourite",
        "is_special_follow",
    }
)

_ASCII_LOWER_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)
_MASK64 = (1 << 64) - 1


@dataclass(frozen=True)
class NovelCount:
    """Bounded count result: ``value`` paired with truncation flag."""

    value: int
    truncated: bool = False


@dataclass(slots=True)
class StoredNovel:
    """Stored novel row materialized from PostgreSQL with joined author/series names."""

    id: int
    title: str
    author_id: int | None = None
    author_name: str | None = None
    path: str | None = None
    likes: int = 0
    views: int = 0
    char_count: int = 0
    series_id: int | None = None
    series_name: str | None = None
    series_index: int | None = None
    create_time: datetime | None = None
    has_epub: bool = False
    file_missing: bool = False
    body_locked: bool = False
    source: str = ""
    source_key: str = ""
    external_url: str | None = None
    can_sync: bool = False
    tags: list[str] = field(default_factory=list)
    is_favourite: bool = False
    is_special_follow: bool = False

    # Aliases match NovelBase JSON field names when FastAPI validates from_attributes.
    @property
    def like(self) -> int:
        return self.likes

    @property
    def view(self) -> int:
        return self.views

    @property
    def text(self) -> int:
        return self.char_count


def _parse_query_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValidationError(f"Invalid integer for {label}: {raw!r}")
    try:
        return int(raw)
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"Invalid integer for {label}: {raw!r}") from exc


def _parse_cursor_val(order_by: str, raw: Any) -> Any:
    if raw is None:
        if order_by == "create_time":
            return None
        raise ValidationError(f"Cursor missing non-null value for {order_by}")
    if order_by in _INT_FILTER_COLS:
        return _parse_query_int(raw, f"cursor.{order_by}")
    if order_by == "create_time":
        if isinstance(raw, datetime):
            return raw
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValidationError(f"Invalid datetime cursor for {order_by}: {raw!r}") from exc
        raise ValidationError(f"Invalid datetime cursor for {order_by}: {raw!r}")
    if not isinstance(raw, str):
        raise ValidationError(f"Invalid string cursor for {order_by}: {raw!r}")
    return raw


def _ascii_lower(text: str) -> str:
    return text.translate(_ASCII_LOWER_TRANS)


def _splitmix64(x: int) -> int:
    x = (x + 0x9E37_79B9_7F4A_7C15) & _MASK64
    x = ((x ^ (x >> 30)) * 0xBF58_476D_1CE4_E5B9) & _MASK64
    x = ((x ^ (x >> 27)) * 0x94D0_49BB_1331_11EB) & _MASK64
    return x ^ (x >> 31)


def _compare_field_tie(va: Any, aid: int, vb: Any, bid: int, *, descending: bool) -> int:
    """Compare two sort keys matching Rust's ``CanonNumKey`` NULL and tie-break order."""
    if (va is None) != (vb is None):
        if descending:
            return -1 if va is None else 1
        return 1 if va is None else -1
    if va is not None and va != vb:
        if descending:
            return -1 if va > vb else 1
        return -1 if va < vb else 1
    if aid == bid:
        return 0
    if descending:
        return -1 if aid > bid else 1
    return -1 if aid < bid else 1


def _chapter_id_sort_key(
    series_index: int | None, novel_id: int, *, descending: bool
) -> tuple[bool, int, int]:
    """Series chapter order: ``series_index ASC NULLS LAST, id ASC`` (mirrored for DESC)."""
    idx = int(series_index) if series_index is not None else 0
    if descending:
        return (series_index is None, -idx, -novel_id)
    return (series_index is None, idx, novel_id)


def _slim_sort_value(obj: Any, order_by: str) -> Any:
    if order_by == "id":
        return int(obj.id)
    if order_by == "create_time":
        val = getattr(obj, "create_time", None)
        if val is not None:
            return datetime_to_us(val)
        return getattr(obj, "create_time_us", None)
    return getattr(obj, order_by, None)


def _categorize_conditions(conditions) -> tuple[set[str], set[str], set[str], dict[str, str]]:
    """Split an ordered condition list into ``(tags, exclude_tags, keywords, field_filters)``."""
    tags: set[str] = set()
    exclude_tags: set[str] = set()
    keywords: set[str] = set()
    field_filters: dict[str, str] = {}
    for qtype, value in conditions:
        if not isinstance(value, str) or value.strip() == "":
            continue
        if qtype == "tags":
            tags.add(value)
        elif qtype == "exclude_tags":
            exclude_tags.add(value)
        elif qtype == "keyword":
            keywords.add(value)
        else:
            field_filters[qtype] = value
    return tags, exclude_tags, keywords, field_filters


def _novel_from_record(rec: copixiv_rs.NovelRecord | SlimNovelRecord) -> NovelBase:
    """Materialize a card-projection :class:`NovelBase` from a Rust or slim record."""
    card = NovelBase.model_construct(
        id=rec.id,
        title=rec.title,
        author_id=rec.author_id,
        author_name=rec.author_name,
        like=rec.like,
        view=rec.view,
        text=rec.text,
        create_time=us_to_datetime(rec.create_time_us),
        has_epub=bool(rec.has_epub),
        file_missing=bool(rec.file_missing),
        body_locked=bool(getattr(rec, "body_locked", False)),
        tags=list(rec.tags),
        is_favourite=rec.is_favourite,
        is_special_follow=rec.is_special_follow,
        series_id=rec.series_id,
        series_name=rec.series_name,
        series_index=rec.series_index,
        source=str(rec.source),
        external_url=None,
        can_sync=False,
        is_series=bool(getattr(rec, "is_series", False)),
        chapter_count=int(getattr(rec, "chapter_count", 1)),
    )
    card._source_key = str(getattr(rec, "source_key", "") or "")
    return card


def _novel_with_names_select():
    return (
        select(
            models.Novel,
            models.Author.author_name,
            models.Series.series_name,
            func.coalesce(models.Author.is_special_follow, False),
        )
        .select_from(models.Novel)
        .outerjoin(models.Author, models.Author.author_id == models.Novel.author_id)
        .outerjoin(models.Series, models.Series.series_id == models.Novel.series_id)
    )


def _novel_base_from_orm(
    obj: models.Novel,
    *,
    author_name: str | None = None,
    series_name: str | None = None,
    is_special_follow: bool = False,
) -> NovelBase:
    """Convert an ORM ``Novel`` row into an un-folded chapter :class:`NovelBase`."""
    card = NovelBase.model_construct(
        id=int(obj.id),
        title=obj.title,
        author_id=obj.author_id,
        author_name=author_name,
        like=int(obj.likes),
        view=int(obj.views),
        text=int(obj.char_count),
        create_time=obj.create_time,
        has_epub=bool(obj.has_epub),
        file_missing=bool(obj.file_missing),
        body_locked=bool(obj.body_locked),
        tags=list(obj.tags) if obj.tags else [],
        is_favourite=bool(obj.is_favourite),
        is_special_follow=bool(is_special_follow),
        series_id=obj.series_id,
        series_name=series_name,
        series_index=obj.series_index,
        source=str(obj.source),
        external_url=None,
        can_sync=False,
        is_series=False,
        chapter_count=1,
    )
    card._source_key = str(obj.source_key or "")
    return card


def _novel_from_orm(
    obj: models.Novel,
    *,
    author_name: str | None = None,
    series_name: str | None = None,
    is_special_follow: bool = False,
) -> StoredNovel:
    """Convert an ORM ``Novel`` row into a lightweight :class:`StoredNovel`."""
    return StoredNovel(
        id=int(obj.id),
        title=obj.title,
        author_id=obj.author_id,
        author_name=author_name,
        path=obj.path,
        likes=int(obj.likes),
        views=int(obj.views),
        char_count=int(obj.char_count),
        series_id=obj.series_id,
        series_name=series_name,
        series_index=obj.series_index,
        create_time=obj.create_time,
        has_epub=bool(obj.has_epub),
        file_missing=bool(obj.file_missing),
        body_locked=bool(obj.body_locked),
        source=str(obj.source),
        source_key=str(obj.source_key or ""),
        tags=list(obj.tags) if obj.tags else [],
        is_favourite=bool(obj.is_favourite),
        is_special_follow=bool(is_special_follow),
    )


def _embedded_source_key(novel: NovelBase | StoredNovel) -> str | None:
    if isinstance(novel, StoredNovel):
        return novel.source_key
    return getattr(novel, "_source_key", None)


def hydrate_novel_links(
    session: Session,
    novels: Sequence[NovelBase | StoredNovel],
    *,
    source_service: Any | None = None,
    source_registry: Any | None = None,
) -> None:
    """Populate ``external_url`` and ``can_sync`` on materialized novels in-place."""
    if not novels:
        return

    from copixiv.sources import build_default_source_registry

    registry = (
        source_service.registry
        if source_service is not None and getattr(source_service, "registry", None) is not None
        else (source_registry or build_default_source_registry())
    )

    fallback_novel_ids = sorted(
        {
            int(novel.id)
            for novel in novels
            if _embedded_source_key(novel) is None
            and not (getattr(novel, "is_series", False) and novel.series_id is not None)
            and str(novel.source) != SOURCE_LOCAL
        }
    )
    novel_source_keys: dict[int, str] = {}
    if fallback_novel_ids:
        rows = session.execute(
            select(models.Novel.id, models.Novel.source_key).where(
                models.Novel.id == any_(cast(Any, fallback_novel_ids))
            )
        ).all()
        novel_source_keys = {int(nid): str(skey) for nid, skey in rows if skey}

    fallback_series_ids = sorted(
        {
            int(novel.series_id)
            for novel in novels
            if _embedded_source_key(novel) is None
            and getattr(novel, "is_series", False)
            and novel.series_id is not None
            and str(novel.source) != SOURCE_LOCAL
        }
    )
    series_source_keys: dict[int, str] = {}
    if fallback_series_ids:
        srows = session.execute(
            select(models.Series.series_id, models.Series.source_key).where(
                models.Series.series_id == any_(cast(Any, fallback_series_ids))
            )
        ).all()
        series_source_keys = {int(sid): str(skey) for sid, skey in srows if skey}

    runtime_cache: dict[str, SourceRuntimeConfig] = {}
    for novel in novels:
        src = str(novel.source)
        if src not in runtime_cache:
            if source_service is not None:
                runtime_cache[src] = source_service.get_runtime_config(src)
            else:
                runtime_cache[src] = SourceRuntimeConfig(
                    source=src,
                    enabled=registry.get(src) is not None,
                )
        runtime = runtime_cache[src]

        embedded = _embedded_source_key(novel)
        is_series_card = bool(getattr(novel, "is_series", False) and novel.series_id is not None)
        if src == SOURCE_LOCAL:
            novel.external_url = None
        elif is_series_card and novel.series_id is not None:
            skey: str | None = (
                embedded if embedded is not None else series_source_keys.get(int(novel.series_id))
            )
            novel.external_url = registry.build_external_url(src, "series", skey, runtime) if skey else None
        else:
            skey = embedded if embedded is not None else novel_source_keys.get(int(novel.id))
            novel.external_url = registry.build_external_url(src, "novel", skey, runtime) if skey else None

        novel.can_sync = bool(
            registry.has_capability(src, SourceCapability.SYNC_NOVEL)
            and (source_service is None or source_service.is_enabled(src))
        )
