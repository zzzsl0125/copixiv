"""Novel / batch-operation Pydantic schemas — structured query & typed selection contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    computed_field,
    field_validator,
)

from copixiv.core.naming import FormatMode
from copixiv.core.search import OrderBy, OrderDirection, SortableOrderBy
from copixiv.features.novels import field_policy

ViewFilter = Literal["all", "favourites", "special_follow"]


# ---------------------------------------------------------------------------
# Novels
# ---------------------------------------------------------------------------


class NovelBase(BaseModel):
    """Public novel / folded-series card projection returned by list & detail endpoints."""

    id: int
    title: str
    author_id: int | None = None
    author_name: str | None = None
    like: int = 0
    view: int = 0
    text: int = 0
    create_time: datetime | None = None
    has_epub: bool = False
    file_missing: bool = False
    body_locked: bool = False
    tags: list[str] = []
    is_favourite: bool = False
    is_special_follow: bool = False
    series_id: int | None = None
    series_name: str | None = None
    series_index: int | None = None
    source: str
    external_url: str | None = None
    can_sync: bool = False
    is_series: bool = False
    chapter_count: int = 1
    _source_key: str | None = PrivateAttr(default=None)
    model_config = ConfigDict(from_attributes=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def editable_fields(self) -> list[str]:
        """Editable field allow-list derived from ``source``."""
        return list(field_policy.editable_fields(self.source))


class NovelListResponse(BaseModel):
    novels: list[NovelBase]
    cursor: dict | None = None
    has_excluded: bool = False


class NovelCountResponse(BaseModel):
    """``GET /api/novels/count`` — bounded match count."""

    total: int
    truncated: bool = False


# ---------------------------------------------------------------------------
# Metadata editing (PATCH /api/novels/{novel_id} & PATCH /api/novels/series/{series_id})
# ---------------------------------------------------------------------------


def _reject_bool_id(value):
    if isinstance(value, bool):
        raise ValueError("id 必须是整数")
    return value


class NovelUpdateRequest(BaseModel):
    """Partial update body for ``PATCH /api/novels/{novel_id}`` (pure local DB)."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    author_id: int | None = None
    series_id: int | None = None
    series_index: int | None = None
    tags: list[str] | None = None
    create_time: str | None = None

    @field_validator("author_id", "series_id", mode="before")
    @classmethod
    def _reject_bool_ids(cls, value):
        return _reject_bool_id(value)


class SeriesUpdateRequest(BaseModel):
    """Partial update body for ``PATCH /api/novels/series/{series_id}``."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    author_id: int | None = None
    tags: list[str] | None = None

    @field_validator("author_id", mode="before")
    @classmethod
    def _reject_bool_ids(cls, value):
        return _reject_bool_id(value)


# ---------------------------------------------------------------------------
# Structured query / navigation filters
# ---------------------------------------------------------------------------


class NovelFilterParams(BaseModel):
    """Shared structured filter query parameters across list / count / ids / match-ids."""

    view: ViewFilter | None = None
    source: str | None = None
    series_id: int | None = None
    author_id: int | None = None
    tags: list[str] = Field(default_factory=list)
    exclude_tags: list[str] = Field(default_factory=list)
    only_favourite_tags: bool = False
    source_key: str | None = None
    q: str | None = None
    min_like: int | None = None
    min_text: int | None = None
    has_epub: bool | None = None
    exclude_blocked: bool | None = None


class NovelListParams(NovelFilterParams):
    """Query parameters for ``GET /api/novels``."""

    order_by: OrderBy = OrderBy.RANDOM
    order_direction: OrderDirection = OrderDirection.DESC
    cursor: str | None = None
    per_page: int = Field(default=20, ge=1, le=200)
    only_blocked: bool = False


# ---------------------------------------------------------------------------
# Typed selection & batch operations ({ novel_ids, series_ids })
# ---------------------------------------------------------------------------


class SelectionKey(BaseModel):
    """One typed card identity in a mixed novel + folded-series selection."""

    kind: Literal["novel", "series"]
    id: int


class BatchScope(BaseModel):
    """Explicit typed selection applied to a batch operation."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)


class BatchOperationRequest(BaseModel):
    operation: Literal["delete", "add_tags", "remove_tags"]
    scope: BatchScope
    tags: list[str] = Field(default_factory=list)


class BatchOperationResponse(BaseModel):
    matched: int
    affected: int


class BatchMetadataRequest(BaseModel):
    """Batch-edit ``author_id`` / ``series_id`` on editable novels."""

    model_config = ConfigDict(extra="forbid")

    scope: BatchScope
    author_id: int | None = None
    series_id: int | None = None
    apply: bool = False

    @field_validator("author_id", "series_id", mode="before")
    @classmethod
    def _reject_bool_ids(cls, value):
        return _reject_bool_id(value)


class BatchMetadataResponse(BaseModel):
    matched: int
    applicable: int
    skipped: int
    affected: int


class NovelIdsResponse(BaseModel):
    """Matching typed IDs for the 「全选匹配」 bulk-add action."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    total: int


class NovelsByIdsRequest(BaseModel):
    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    items: list[SelectionKey] | None = None


class NovelsByIdsResponse(BaseModel):
    novels: list[NovelBase]


class SortIdsRequest(BaseModel):
    """Order an explicit typed selection by a novel column — 「查看已选」排序."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    order_by: SortableOrderBy
    order_direction: OrderDirection = OrderDirection.DESC


class SortIdsResponse(BaseModel):
    """Sorted typed selection items preserving novel vs. series identity."""

    items: list[SelectionKey] = Field(default_factory=list)
    total: int


class MatchIdsRequest(NovelFilterParams):
    """Intersect a typed selection with the current structured search scope."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)


class MatchIdsResponse(BaseModel):
    matching_novel_ids: list[int] = Field(default_factory=list)
    matching_series_ids: list[int] = Field(default_factory=list)


class BatchExportPreviewRequest(BaseModel):
    """Live preview of the ZIP entry path for selected novels/series."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    format_mode: FormatMode | None = None
    naming_template: str | None = None
    merge_series: bool = True


class BatchExportPreviewResponse(BaseModel):
    path: str | None


class BatchExportRequest(BaseModel):
    """Background-task export (the ZIP is built offline)."""

    novel_ids: list[int] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    format_mode: FormatMode | None = None
    zip_name: str | None = None
    naming_template: str | None = None
    merge_series: bool = True


class BatchExportResponse(BaseModel):
    """Returned immediately by ``POST /api/novels/batch-export``."""

    task_id: int
    matched: int


__all__ = [
    "BatchExportPreviewRequest",
    "BatchExportPreviewResponse",
    "BatchExportRequest",
    "BatchExportResponse",
    "BatchMetadataRequest",
    "BatchMetadataResponse",
    "BatchOperationRequest",
    "BatchOperationResponse",
    "BatchScope",
    "MatchIdsRequest",
    "MatchIdsResponse",
    "NovelBase",
    "NovelCountResponse",
    "NovelFilterParams",
    "NovelIdsResponse",
    "NovelListParams",
    "NovelListResponse",
    "NovelUpdateRequest",
    "NovelsByIdsRequest",
    "NovelsByIdsResponse",
    "SelectionKey",
    "SeriesUpdateRequest",
    "SortIdsRequest",
    "SortIdsResponse",
    "ViewFilter",
]
