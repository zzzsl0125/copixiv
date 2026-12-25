"""Novel query endpoints — structured filters, counts, typed ID scoping, and sorting."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from copixiv.core.exceptions import ValidationError
from copixiv.core.search import QuerySpec, SearchConditions
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.deps import (
    SessionFactoryDep,
    SourceRegistryDep,
    SourceServiceDep,
    UowDep,
)
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.schemas import (
    MatchIdsRequest,
    MatchIdsResponse,
    NovelCountResponse,
    NovelFilterParams,
    NovelIdsResponse,
    NovelListParams,
    NovelListResponse,
    NovelsByIdsRequest,
    NovelsByIdsResponse,
    SelectionKey,
    SortIdsRequest,
    SortIdsResponse,
)
from copixiv.features.search_history import record_search_history
from copixiv.features.sources.service import SourceService
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.sources.registry import SourceRegistry

router = APIRouter()

_BARE_EXTERNAL_ID_RE = re.compile(r"^\d{7,}$")


def build_query_conditions(
    params: NovelFilterParams,
    *,
    source_registry: SourceRegistry | None = None,
    source_service: SourceService | None = None,
    tag_resolver: TagAliasResolver | None = None,
) -> tuple[SearchConditions, SearchConditions]:
    """Compile structured query parameters into ``(all_conditions, recordable_conditions)``.

    ``q`` is treated as pure free text (never split on ``;``), except when it matches
    a registered external URL / prefixed ref or a bare external ID (7+ digits), in
    which case it resolves cleanly to exact ``source_key`` matching.
    """
    conditions: SearchConditions = []
    recordable: SearchConditions = []

    if params.view == "favourites":
        conditions.append(("is_favourite", "true"))
    elif params.view == "special_follow":
        conditions.append(("is_special_follow", "true"))

    clean_source = params.source.strip() if params.source else ""
    if clean_source:
        conditions.append(("source", clean_source))

    if params.series_id is not None:
        val = str(params.series_id)
        conditions.append(("series_id", val))
        recordable.append(("series_id", val))

    if params.author_id is not None:
        val = str(params.author_id)
        conditions.append(("author_id", val))
        recordable.append(("author_id", val))

    resolved_tags = (
        tag_resolver.resolve_list(params.tags)
        if tag_resolver is not None
        else list(dict.fromkeys(t.strip() for t in params.tags if t.strip()))
    )
    for tag in resolved_tags:
        conditions.append(("tags", tag))
        recordable.append(("tags", tag))

    clean_source_key = params.source_key.strip() if params.source_key else ""
    if clean_source_key:
        conditions.append(("source_key", clean_source_key))
        recordable.append(("source_key", clean_source_key))

    if params.has_epub is not None:
        conditions.append(("has_epub", "1" if params.has_epub else "0"))

    clean_q = params.q.strip() if params.q else ""
    if clean_q:
        if source_service is not None:
            parsed = source_service.parse_ref(clean_q, preferred_source=clean_source or None)
        elif source_registry is not None:
            parsed = source_registry.parse_ref(clean_q, preferred_source=clean_source or None)
        else:
            parsed = None
        if parsed is not None:
            if not clean_source:
                conditions.append(("source", parsed.source))
            skey = parsed.source_key
            conditions.append(("source_key", skey))
            recordable.append(("source_key", skey))
        elif _BARE_EXTERNAL_ID_RE.fullmatch(clean_q):
            conditions.append(("source_key", clean_q))
            recordable.append(("source_key", clean_q))
        else:
            conditions.append(("keyword", clean_q))
            recordable.append(("keyword", clean_q))

    return conditions, recordable


def _resolve_filter_spec(
    session: Session,
    params: NovelFilterParams,
    *,
    source_registry: SourceRegistry | None,
    source_service: SourceService | None = None,
    order_by: str | None = None,
    order_direction: str | None = None,
    cursor: dict | None = None,
    per_page: int | None = None,
) -> tuple[QuerySpec, SearchConditions]:
    tag_resolver = TagAliasResolver(session) if (params.tags or params.exclude_tags) else None
    conditions, recordable = build_query_conditions(
        params,
        source_registry=source_registry,
        source_service=source_service,
        tag_resolver=tag_resolver,
    )

    exclude_tags: list[str] = (
        tag_resolver.resolve_list(params.exclude_tags)
        if (params.exclude_tags and tag_resolver is not None)
        else []
    )

    any_tags: list[str] | None = None
    if params.only_favourite_tags:
        fav_rows = (
            session.execute(
                select(models.TagPreference.tag).where(
                    models.TagPreference.preference == models.TagPreferenceORM.favourite
                )
            )
            .scalars()
            .all()
        )
        any_tags = [str(t).strip() for t in fav_rows if t and str(t).strip()]

    spec_kwargs: dict[str, Any] = {
        "conditions": conditions,
        "min_like": params.min_like,
        "min_text": params.min_text,
        "exclude_tags": exclude_tags,
        "any_tags": any_tags,
        "exclude_blocked_tags": params.exclude_blocked,
    }
    if order_by is not None:
        spec_kwargs["order_by"] = order_by
    if order_direction is not None:
        spec_kwargs["order_direction"] = order_direction
    if cursor is not None:
        spec_kwargs["cursor"] = cursor
    if per_page is not None:
        spec_kwargs["per_page"] = per_page
    return QuerySpec(**spec_kwargs), recordable


def parse_json_param(value: str | None, name: str) -> dict | None:
    """Parse a JSON string query/cursor parameter into a dict."""
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Invalid {name} JSON format") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(f"Invalid {name} JSON format")
    return parsed


@router.get("", response_model=NovelListResponse)
def get_novels(
    background_tasks: BackgroundTasks,
    session_factory: SessionFactoryDep,
    uow: UowDep,
    source_service: SourceServiceDep,
    source_registry: SourceRegistryDep,
    params: Annotated[NovelListParams, Query()],
):
    cursor_dict = parse_json_param(params.cursor, "cursor")

    with uow.begin(read_only=True):
        spec, recordable = _resolve_filter_spec(
            uow.session,
            params,
            source_registry=source_registry,
            source_service=source_service,
            order_by=params.order_by,
            order_direction=params.order_direction,
            cursor=cursor_dict,
            per_page=params.per_page,
        )
        repo = SQLAlchemyNovelRepository(uow.session)
        results = repo.get_novels(spec, only_blocked=params.only_blocked)
        repo.hydrate_links(
            results["novels"],
            source_service=source_service,
            source_registry=source_registry,
        )

        has_active_filter = bool(spec.conditions or spec.exclude_tags or spec.any_tags is not None)
        if has_active_filter and cursor_dict is None and not params.only_blocked:
            results["has_excluded"] = repo.has_excluded_novels(spec)

    if recordable and cursor_dict is None and not params.only_blocked and background_tasks:
        background_tasks.add_task(
            record_search_history,
            recordable,
            lambda: SqlUnitOfWork(session_factory),
        )

    return results


@router.get("/count", response_model=NovelCountResponse)
def count_novels(
    uow: UowDep,
    source_service: SourceServiceDep,
    source_registry: SourceRegistryDep,
    params: Annotated[NovelFilterParams, Query()],
):
    """Bounded count of visible cards matching structured filters."""
    with uow.begin(read_only=True):
        spec, _ = _resolve_filter_spec(
            uow.session,
            params,
            source_registry=source_registry,
            source_service=source_service,
        )
        total = SQLAlchemyNovelRepository(uow.session).count_novels(spec)
    return NovelCountResponse(
        total=total.value,
        truncated=total.truncated,
    )


@router.get("/ids", response_model=NovelIdsResponse)
def get_matching_novel_ids(
    uow: UowDep,
    source_service: SourceServiceDep,
    source_registry: SourceRegistryDep,
    params: Annotated[NovelFilterParams, Query()],
):
    """All visible typed ``{novel_ids, series_ids}`` matching the current filters."""
    with uow.begin(read_only=True):
        spec, _ = _resolve_filter_spec(
            uow.session,
            params,
            source_registry=source_registry,
            source_service=source_service,
        )
        novel_ids, series_ids = SQLAlchemyNovelRepository(uow.session).list_matching_keys(spec)
    return NovelIdsResponse(
        novel_ids=novel_ids,
        series_ids=series_ids,
        total=len(novel_ids) + len(series_ids),
    )


@router.post("/sort-ids", response_model=SortIdsResponse)
def sort_novel_ids(
    body: SortIdsRequest,
    uow: UowDep,
):
    """Order an explicit typed selection by a novel column — 「查看已选」排序."""
    if not body.novel_ids and not body.series_ids:
        return SortIdsResponse(items=[], total=0)
    with uow.begin(read_only=True):
        ordered = SQLAlchemyNovelRepository(uow.session).sort_selection_keys(
            body.novel_ids,
            body.series_ids,
            body.order_by,
            body.order_direction,
        )
    items = [
        SelectionKey(kind="series" if is_series else "novel", id=item_id) for is_series, item_id in ordered
    ]
    return SortIdsResponse(items=items, total=len(items))


@router.post("/by-ids", response_model=NovelsByIdsResponse)
def get_novels_by_ids(
    body: NovelsByIdsRequest,
    uow: UowDep,
    source_service: SourceServiceDep,
    source_registry: SourceRegistryDep,
):
    """Hydrated cards for an explicit typed selection — powers the 「查看已选」view."""
    ordered_items = (
        [(item.kind == "series", int(item.id)) for item in body.items] if body.items is not None else None
    )
    with uow.begin(read_only=True):
        repo = SQLAlchemyNovelRepository(uow.session)
        novels = repo.get_cards_by_keys(
            body.novel_ids,
            body.series_ids,
            items=ordered_items,
        )
        repo.hydrate_links(
            novels,
            source_service=source_service,
            source_registry=source_registry,
        )
    return NovelsByIdsResponse(novels=novels)


@router.post("/match-ids", response_model=MatchIdsResponse)
def match_novel_ids(
    body: MatchIdsRequest,
    uow: UowDep,
    source_service: SourceServiceDep,
    source_registry: SourceRegistryDep,
):
    """Intersect a typed selection with the current structured filter scope."""
    with uow.begin(read_only=True):
        scope_spec, _ = _resolve_filter_spec(
            uow.session,
            body,
            source_registry=source_registry,
            source_service=source_service,
        )
        matched_novels, matched_series = SQLAlchemyNovelRepository(uow.session).filter_keys_in_scope(
            body.novel_ids,
            body.series_ids,
            scope_spec,
        )
    return MatchIdsResponse(
        matching_novel_ids=matched_novels,
        matching_series_ids=matched_series,
    )
