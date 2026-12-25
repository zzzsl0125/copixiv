"""Editable field policy — single owner of which metadata fields each source may edit.

Fields owned by an upstream source (``title``, ``author_id``, ``series_id``) are
read-only for non-local books so manual edits cannot drift from upstream values.
Users reconcile mismatches via single-novel sync (``POST /api/novels/{id}/sync``).

**Single owner**: this policy is exposed to the frontend via
``NovelBase.editable_fields`` so backend validation and UI controls never drift.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.sources import FALLBACK_EDITABLE_FIELDS
from copixiv.sources.esj import EsjSourcePlugin
from copixiv.sources.local import LocalSourcePlugin
from copixiv.sources.pixiv import PixivSourcePlugin

if TYPE_CHECKING:
    from copixiv.sources.registry import SourceRegistry

# Immutable table built once from built-in plugin manifests.
EDITABLE_FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        SOURCE_LOCAL: LocalSourcePlugin.manifest.editable_fields,
        SOURCE_PIXIV: PixivSourcePlugin().manifest.editable_fields,
        SOURCE_ESJ: EsjSourcePlugin().manifest.editable_fields,
    }
)

# Fields editable only for local books (derived from table, never duplicated).
LOCAL_ONLY_FIELDS: tuple[str, ...] = tuple(
    field for field in EDITABLE_FIELDS[SOURCE_LOCAL] if field not in FALLBACK_EDITABLE_FIELDS
)

FIELD_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "title": "标题",
        "author_id": "作者",
        "series_id": "系列",
    }
)

AUTHOR_LOCAL_ONLY_REASON = "作者仅本地书可编辑（外部书源的作者身份以来源为准，可用「同步」修正）"


def editable_fields(
    source: str | None,
    *,
    registry: SourceRegistry | None = None,
) -> tuple[str, ...]:
    """Return editable fields for *source*; unknown or empty sources fall back conservatively."""
    if not source:
        return FALLBACK_EDITABLE_FIELDS
    if registry is not None:
        return registry.editable_fields(source)
    return EDITABLE_FIELDS.get(source, FALLBACK_EDITABLE_FIELDS)


def is_editable(
    source: str | None,
    field: str,
    *,
    registry: SourceRegistry | None = None,
) -> bool:
    """Return whether *field* may be edited for rows originating from *source*."""
    return field in editable_fields(source, registry=registry)


def rejection_reason(field: str, source: str | None = None) -> str:
    """Return the 400 error message when a read-only metadata field is submitted."""
    if field == "author_id":
        if source:
            return f"作者仅本地书可编辑（{source} 书的作者身份以来源为准，可用「同步」修正）"
        return AUTHOR_LOCAL_ONLY_REASON
    label = FIELD_LABELS.get(field, field)
    src_label = source or "外部"
    return f"{label}仅本地书可编辑（{src_label} 来源会覆盖该字段）"


__all__ = [
    "AUTHOR_LOCAL_ONLY_REASON",
    "EDITABLE_FIELDS",
    "FIELD_LABELS",
    "LOCAL_ONLY_FIELDS",
    "SOURCE_LOCAL",
    "SOURCE_PIXIV",
    "editable_fields",
    "is_editable",
    "rejection_reason",
]
