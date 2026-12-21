"""PyO3 ``copixiv_rs`` adapter for the in-process novel and tag query engine."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from copixiv.core.exceptions import ValidationError
from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.query_engine.port import (
    EngineCountResult,
    EngineCursor,
    EnginePageRowsResult,
    EngineQuery,
)

if TYPE_CHECKING:
    import copixiv_rs


def _rust_module():
    try:
        import copixiv_rs
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "copixiv_rs native extension is not installed. "
            "Build it with `maturin develop --release --manifest-path crates/copixiv_rs/Cargo.toml`."
        ) from exc
    return copixiv_rs


def _to_rust_filter(ext, q: EngineQuery) -> copixiv_rs.QueryFilter:
    return ext.QueryFilter(
        tags=list(q.tags),
        keyword_segments=list(q.keyword_segments),
        int_filters=list(q.int_filters),
        str_filters=list(q.str_filters),
        only_favourite=q.only_favourite,
        only_special_follow=q.only_special_follow,
        min_like=q.min_like,
        min_text=q.min_text,
        exclude_blocked_tags=q.exclude_blocked_tags,
        count_blocked=q.count_blocked,
        restrict_ids=list(q.restrict_ids) if q.restrict_ids is not None else None,
        exclude_ids=list(q.exclude_ids) if q.exclude_ids is not None else None,
    )


class RustNovelQueryEngine:
    """Thread-safe wrapper around ``copixiv_rs.NovelQueryEngine``."""

    def __init__(self) -> None:
        self._ext = _rust_module()
        self._rs = self._ext.NovelQueryEngine()
        self._rebuilder: Any | None = None

    def attach_rebuilder(self, rebuilder: Any | None) -> None:
        """Bind a background rebuild worker managed by ``query_engine.sync``."""
        self._rebuilder = rebuilder

    def is_rebuilding(self) -> bool:
        return bool(self._rebuilder is not None and self._rebuilder.is_busy())

    def wait_for_rebuild(self, timeout: float = 60.0) -> bool:
        """Block until any scheduled/in-flight background rebuild completes."""
        if self._rebuilder is None:
            return True
        return bool(self._rebuilder.wait(timeout=timeout))

    def ready(self) -> bool:
        return self._rs.ready()

    def needs_rebuild(self) -> bool:
        return self._rs.needs_rebuild()

    def mark_needs_rebuild(self) -> None:
        self._rs.mark_needs_rebuild()

    def needs_interner_compaction(self) -> bool:
        return self._rs.needs_interner_compaction()

    def stats(self) -> tuple[int, int, int, bool, int, bool]:
        return self._rs.stats()

    def memory_breakdown(self) -> list[tuple[str, int, int]]:
        return self._rs.memory_breakdown()

    def tag_counts(self) -> list[tuple[int, str, int]]:
        return self._rs.tag_counts()

    def create_staging(self, capacity: int = 0) -> copixiv_rs.StagingEngine:
        return self._ext.StagingEngine(capacity=capacity)

    def swap_from_staging(
        self,
        staging: copixiv_rs.StagingEngine,
        blocked_tags: list[str],
        exclude_blocked_default: bool,
    ) -> None:
        self._rs.swap_from_staging(
            staging,
            blocked_tags,
            exclude_blocked_default,
        )

    def apply_delta(
        self,
        *,
        delete_ids: Sequence[int] = (),
        delete_series_ids: Sequence[int] = (),
        upsert_rows: Iterable[SlimNovelRecord] = (),
        blocked_tags: Sequence[str] | None = None,
        exclude_blocked_default: bool | None = None,
        special_follow_changes: Sequence[tuple[int, bool]] = (),
    ) -> None:
        self._rs.apply_delta(
            delete_ids=list(delete_ids),
            delete_series_ids=list(delete_series_ids),
            upsert_rows=list(upsert_rows),
            blocked_tags=list(blocked_tags) if blocked_tags is not None else None,
            exclude_blocked_default=exclude_blocked_default,
            special_follow_changes=list(special_follow_changes),
        )

    def query_novel_rows(
        self,
        query: EngineQuery,
        *,
        order_by: str,
        descending: bool,
        limit: int,
        cursor: EngineCursor | None = None,
    ) -> EnginePageRowsResult:
        try:
            rows, has_more, rand_tuple = self._rs.query_novel_rows(
                _to_rust_filter(self._ext, query),
                order_by=order_by or "none",
                descending=descending,
                limit=limit,
                cursor_int=cursor.cursor_int if cursor is not None else None,
                cursor_id=cursor.cursor_id if cursor is not None else None,
                random_seed_hex=cursor.random_seed_hex if cursor is not None else None,
                random_h_hex=cursor.random_h_hex if cursor is not None else None,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        rand_cursor = None
        if rand_tuple is not None:
            seed_hex, h_hex, last_tie_id = rand_tuple
            rand_cursor = {"seed": seed_hex, "h": h_hex, "id": last_tie_id}
        return EnginePageRowsResult(
            rows=list(rows),
            has_more=has_more,
            random_cursor=rand_cursor,
        )

    def get_novel_rows_by_ids(self, novel_ids: list[int]) -> list[copixiv_rs.NovelRecord]:
        return list(self._rs.get_novel_rows_by_ids(novel_ids))

    def get_series_rows_by_ids(self, series_ids: list[int]) -> list[copixiv_rs.NovelRecord]:
        return list(self._rs.get_series_rows_by_ids(series_ids))

    def count_novels(self, query: EngineQuery, *, cap: int) -> EngineCountResult:
        matched, truncated = self._rs.count_novels(_to_rust_filter(self._ext, query), cap)
        return EngineCountResult(count=matched, truncated=truncated)

    def has_match(self, query: EngineQuery) -> bool:
        return self._rs.has_match(_to_rust_filter(self._ext, query))

    def list_matching_ids(self, query: EngineQuery) -> list[int]:
        return self._rs.list_matching_ids(_to_rust_filter(self._ext, query))

    def list_matching_keys(self, query: EngineQuery) -> tuple[list[int], list[int]]:
        """Return ``(novel_ids, series_ids)`` matching *query* using typed DocKeys."""
        nids, sids = self._rs.list_matching_keys(_to_rust_filter(self._ext, query))
        return list(nids), list(sids)

    def filter_matching_keys(
        self,
        novel_ids: Sequence[int],
        series_ids: Sequence[int],
        query: EngineQuery,
    ) -> tuple[list[int], list[int]]:
        """Intersect explicit ``(novel_ids, series_ids)`` with *query*."""
        nids, sids = self._rs.filter_matching_keys(
            list(novel_ids),
            list(series_ids),
            _to_rust_filter(self._ext, query),
        )
        return list(nids), list(sids)

    def sort_ids(
        self,
        novel_ids: list[int],
        *,
        order_by: str,
        descending: bool,
    ) -> list[int]:
        try:
            return self._rs.sort_ids(novel_ids, order_by=order_by, descending=descending)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    def sort_keys(
        self,
        novel_ids: Sequence[int],
        series_ids: Sequence[int],
        *,
        order_by: str,
        descending: bool,
    ) -> list[tuple[bool, int]]:
        """Sort explicit ``(novel_ids, series_ids)`` together, returning ``[(is_series, id), ...]``."""
        try:
            return list(
                self._rs.sort_keys(
                    list(novel_ids),
                    list(series_ids),
                    order_by=order_by,
                    descending=descending,
                )
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
