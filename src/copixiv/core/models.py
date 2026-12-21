"""Pure domain entities, shared ID rules, and value objects — zero framework coupling."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field

from copixiv.core.exceptions import ValidationError


class NovelSource(StrEnum):
    """Origin of a novel row in ``novel.source``."""

    PIXIV = "pixiv"
    LOCAL = "local"
    ESJ = "esj"


SOURCE_PIXIV = NovelSource.PIXIV.value
SOURCE_LOCAL = NovelSource.LOCAL.value
SOURCE_ESJ = NovelSource.ESJ.value
UNKNOWN_AUTHOR = "未知作者"


class TaskResult(BaseModel):
    """Structured result returned by all background tasks."""

    summary: str = ""
    new_novel_titles: list[str] = Field(default_factory=list)
    failed_ids: list[int] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def new_novel_count(self) -> int:
        """Count of newly persisted novels derived from ``new_novel_titles``."""
        return len(self.new_novel_titles)


def entity_id(raw: Any, label: str) -> int:
    """Validate a strictly positive 64-bit integer entity ID (author or series)."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(f"{label} ID 必须是整数")
    if raw <= 0:
        raise ValidationError(f"{label} ID 必须是正整数")
    if raw > 2**63 - 1:
        raise ValidationError(f"{label} ID 超出取值范围")
    return raw


def positive_pixiv_id(raw: Any, label: str, hint: str) -> int:
    """Validate a positive 64-bit integer Pixiv ID (author or series)."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(f"{label} ID 必须是整数")
    if raw <= 0:
        raise ValidationError(f"{label} ID 必须是正整数（{hint}）")
    if raw > 2**63 - 1:
        raise ValidationError(f"{label} ID 超出取值范围")
    return raw


def author_id(raw: Any) -> int:
    """Validate a positive 64-bit author ID."""
    return entity_id(raw, "作者")


def series_id(raw: Any) -> int:
    """Validate a positive 64-bit series ID."""
    return entity_id(raw, "系列")


__all__ = [
    "NovelSource",
    "SOURCE_ESJ",
    "SOURCE_LOCAL",
    "SOURCE_PIXIV",
    "TaskResult",
    "UNKNOWN_AUTHOR",
    "author_id",
    "entity_id",
    "positive_pixiv_id",
    "series_id",
]
