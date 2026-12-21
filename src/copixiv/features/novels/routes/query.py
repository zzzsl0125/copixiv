"""Novel query endpoints — structured filters, counts, typed ID scoping, and sorting."""

from __future__ import annotations

import json
import re
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from copixiv.core.search import QuerySpec, SearchConditions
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
from copixiv.sources.registry import SourceRegistry

router = APIRouter()

_BARE_EXTERNAL_ID_RE = re.compile(r"^\d{7,}$")


def build_query_conditions(
    params: NovelFilterParams,
    *,
    source_registry: SourceRegistry | None = None,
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

    for raw_tag in params.tags:
        tag = raw_tag.strip()
        if tag:
            conditions.append(("tags", tag))
            recordable.append(("tags", tag))

    clean_source_key = params.source_key.strip() if params.source_key else ""
    if clean_source_key:
        conditions.append(("source_key", clean_source_key))
        recordable.append(("source_key", clean_source_key))

    if params.has_epub is not None:
        conditions.append(("has_epub", "true" if params.has_epub else "false"))

    clean_q = params.q.strip() if params.q else ""
    if clean_q:
        parsed = (
            source_registry.parse_ref(clean_q, preferred_source=clean_source or None)
            if source_registry is not None
            else None
        )
        if parsed is not None:
            if not clean_source:
                conditions.append(("source", parsed.source))
            if parsed.kind == "chapter" and parsed.chapter_key:
                skey = (
                    f"{parsed.series_key}:{parsed.chapter_key}" if parsed.series_key else parsed.chapter_key
                )
            else:
                skey = parsed.series_key
            conditions.append(("source_key", skey))
            recordable.append(("source_key", skey))
        elif _BARE_EXTERNAL_ID_RE.fullmatch(clean_q):
            conditions.append(("source_key", clean_q))
            recordable.append(("source_key", clean_q))
        else:
            conditions.append(("keyword", clean_q))
            recordable.append(("keyword", clean_q))

    return conditions, recordable


def parse_json_param(value: str | None, name: str) -> dict | None:
    """Parse a JSON string query/cursor parameter into a dict."""
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {name} JSON format") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail=f"Invalid {name} JSON format")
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
    conditions, recordable = build_query_conditions(params, source_registry=source_registry)
    cursor_dict = parse_json_param(params.cursor, "cursor")

    spec = QuerySpec(
        conditions=conditions,
        order_by=params.order_by,
        order_direction=params.order_direction,
        cursor=cursor_dict,
        per_page=params.per_page,
        min_like=params.min_like,
        min_text=params.min_text,
        exclude_blocked_tags=params.exclude_blocked,
    )
    with uow.begin(read_only=True):
        repo = SQLAlchemyNovelRepository(uow.session)
        results = repo.get_novels(spec, only_blocked=params.only_blocked)
        repo.hydrate_links(
            results["novels"],
            source_service=source_service,
            source_registry=source_registry,
        )

        if conditions and cursor_dict is None and not params.only_blocked:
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
    source_registry: SourceRegistryDep,
    params: Annotated[NovelFilterParams, Query()],
):
    """Bounded count of visible cards matching structured filters."""
    conditions, _ = build_query_conditions(params, source_registry=source_registry)
    spec = QuerySpec(
        conditions=conditions,
        min_like=params.min_like,
        min_text=params.min_text,
        exclude_blocked_tags=params.exclude_blocked,
    )
    with uow.begin(read_only=True):
        total = SQLAlchemyNovelRepository(uow.session).count_novels(spec)
    return NovelCountResponse(
        total=total.value,
        truncated=total.truncated,
    )


@router.get("/ids", response_model=NovelIdsResponse)
def get_matching_novel_ids(
    uow: UowDep,
    source_registry: SourceRegistryDep,
    params: Annotated[NovelFilterParams, Query()],
):
    """All visible typed ``{novel_ids, series_ids}`` matching the current filters."""
    conditions, _ = build_query_conditions(params, source_registry=source_registry)
    spec = QuerySpec(
        conditions=conditions,
        min_like=params.min_like,
        min_text=params.min_text,
        exclude_blocked_tags=params.exclude_blocked,
    )
    with uow.begin(read_only=True):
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
    source_registry: SourceRegistryDep,
):
    """Intersect a typed selection with the current structured filter scope."""
    conditions, _ = build_query_conditions(body, source_registry=source_registry)
    scope_spec = QuerySpec(
        conditions=conditions,
        min_like=body.min_like,
        min_text=body.min_text,
        exclude_blocked_tags=body.exclude_blocked,
    )
    with uow.begin(read_only=True):
        matched_novels, matched_series = SQLAlchemyNovelRepository(uow.session).filter_keys_in_scope(
            body.novel_ids,
            body.series_ids,
            scope_spec,
        )
    return MatchIdsResponse(
        matching_novel_ids=matched_novels,
        matching_series_ids=matched_series,
    )
