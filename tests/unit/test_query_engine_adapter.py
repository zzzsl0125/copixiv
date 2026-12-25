"""Unit tests for the in-process Rust query engine adapter."""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta, timezone

import pytest

from copixiv.core.search import normalize_search_segments
from copixiv.core.snapshot_types import SlimNovelRecord
from copixiv.core.time import datetime_to_us, us_to_datetime
from copixiv.features.tags.suggestions import suggest_tag_aliases_from_counts
from copixiv.query_engine.adapter import RustNovelQueryEngine
from copixiv.query_engine.port import EngineCursor, EngineQuery


def _row(
    novel_id: int,
    *,
    title: str = "Untitled",
    author_id: int | None = 1,
    author_name: str | None = "Author",
    series_id: int | None = None,
    series_name: str | None = None,
    series_index: int | None = None,
    text: int = 1000,
    like: int = 10,
    view: int = 100,
    has_epub: bool = False,
    file_missing: bool = False,
    create_time_us: int = 1_700_000_000_000_000,
    source: str = "pixiv",
    source_key: str | None = None,
    is_favourite: bool = False,
    is_special_follow: bool = False,
    tags: list[str] | None = None,
    chapter_count: int = 1,
    is_series: bool = False,
) -> SlimNovelRecord:
    return SlimNovelRecord(
        id=novel_id,
        title=title,
        author_id=author_id,
        author_name=author_name,
        series_id=series_id,
        series_name=series_name,
        series_index=series_index,
        text=text,
        like=like,
        view=view,
        has_epub=has_epub,
        file_missing=file_missing,
        create_time_us=create_time_us,
        source=source,
        source_key=source_key if source_key is not None else str(novel_id),
        is_favourite=is_favourite,
        is_special_follow=is_special_follow,
        tags=tags or [],
        chapter_count=chapter_count,
        is_series=is_series,
    )


def _build_engine(
    rows: list[SlimNovelRecord],
    *,
    blocked_tags: list[str] | None = None,
    exclude_default: bool = True,
) -> RustNovelQueryEngine:
    engine = RustNovelQueryEngine()
    staging = engine.create_staging(capacity=len(rows))
    staging.push_batch(rows)
    engine.swap_from_staging(
        staging,
        blocked_tags or [],
        exclude_default,
    )
    return engine


def test_datetime_to_us_precision_and_timezone_normalization():
    utc_dt = datetime(2025, 1, 13, 15, 0, 0, 123456, tzinfo=UTC)
    us = datetime_to_us(utc_dt)
    assert us == 1736780400 * 1_000_000 + 123456
    assert us_to_datetime(us) == utc_dt
    plus8 = datetime(2025, 1, 13, 23, 0, 0, 123456, tzinfo=timezone(timedelta(hours=8)))
    assert datetime_to_us(plus8) == us
    naive_utc = datetime(2025, 1, 13, 15, 0, 0, 123456)
    assert datetime_to_us(naive_utc) == us
    assert us_to_datetime(datetime_to_us(datetime(1969, 12, 31, 23, 59, 59, 500000, tzinfo=UTC))) == (
        datetime(1969, 12, 31, 23, 59, 59, 500000, tzinfo=UTC)
    )
    assert datetime_to_us(None) is None
    assert us_to_datetime(None) is None


def test_ascii_only_case_fold_cjk_and_empty_segments():
    assert normalize_search_segments("--- !!!") == []
    assert normalize_search_segments("Hello  Ñ\t原神") == ["Hello", "Ñ", "原神"]

    rows = [
        _row(1, title="Hello Ñ Hero", author_name="Bob", tags=["原神", "A"]),
        _row(2, title="hello ñ hero", author_name="Zed", tags=["原神"]),
        _row(3, title="Star", author_name="Bob", series_name="Arc", tags=["R-18"]),
    ]
    eng = _build_engine(rows)

    # C-locale parity: ASCII case folds, non-ASCII 'Ñ' stays exact.
    assert eng.list_matching_keys(EngineQuery(keyword_segments=("hello", "Ñ")))[0] == [1]
    assert eng.list_matching_keys(EngineQuery(keyword_segments=("HERO",)))[0] == [1, 2]
    assert eng.list_matching_keys(EngineQuery(keyword_segments=("原",)))[0] == [1, 2]
    # 1-byte ASCII query
    assert eng.list_matching_keys(EngineQuery(keyword_segments=("a",)))[0] == [1, 3]
    # Joined fields match series_name + tags together
    assert eng.list_matching_keys(EngineQuery(keyword_segments=("bob", "arc", "r-18")))[0] == [3]
    # Case-insensitive exact tag filter
    assert eng.list_matching_keys(EngineQuery(tags=("r-18",)))[0] == [3]


def test_id_create_time_sort_order_source_key_and_js_safe_random_cursor():
    rows = [
        _row(
            100,
            title="Pixiv100",
            like=20,
            create_time_us=1000,
            has_epub=True,
            source="pixiv",
            source_key="100",
        ),
        _row(
            200,
            title="Local200",
            like=10,
            create_time_us=3000,
            file_missing=True,
            source="local",
            source_key="local-200",
        ),
        _row(250, title="Pixiv250", like=20, create_time_us=3000, source="pixiv", source_key="250"),
        _row(300, title="Pixiv300", like=50, create_time_us=5000, source="pixiv", source_key="300"),
    ]
    eng = _build_engine(rows)
    q = EngineQuery()

    assert [r.id for r in eng.query_novel_rows(q, order_by="id", descending=True, limit=10).rows] == [
        300,
        250,
        200,
        100,
    ]
    assert [r.id for r in eng.query_novel_rows(q, order_by="id", descending=False, limit=10).rows] == [
        100,
        200,
        250,
        300,
    ]

    assert [
        r.id
        for r in eng.query_novel_rows(
            q,
            order_by="create_time",
            descending=True,
            limit=10,
        ).rows
    ] == [300, 250, 200, 100]
    assert [
        r.id
        for r in eng.query_novel_rows(
            q,
            order_by="create_time",
            descending=False,
            limit=10,
        ).rows
    ] == [100, 200, 250, 300]

    assert [
        r.id
        for r in eng.query_novel_rows(
            q,
            order_by="create_time",
            descending=True,
            limit=10,
            cursor=EngineCursor(cursor_id=250, cursor_int=3000),
        ).rows
    ] == [200, 100]
    assert [
        r.id
        for r in eng.query_novel_rows(
            q,
            order_by="create_time",
            descending=False,
            limit=10,
            cursor=EngineCursor(cursor_id=200, cursor_int=3000),
        ).rows
    ] == [250, 300]

    # Exact source_key filter & boolean has_epub filter
    assert eng.list_matching_keys(EngineQuery(str_filters=(("source_key", "local-200"),)))[0] == [200]
    assert eng.list_matching_keys(EngineQuery(int_filters=(("has_epub", 1),)))[0] == [100]
    assert eng.list_matching_keys(EngineQuery(int_filters=(("has_epub", 0),)))[0] == [200, 250, 300]

    # Stateless true-random walk produces hex cursors (JS safe) and covers all 4 rows cleanly.
    seen: list[int] = []
    cur: EngineCursor | None = None
    while True:
        page = eng.query_novel_rows(q, order_by="random", descending=True, limit=2, cursor=cur)
        seen.extend(r.id for r in page.rows)
        if not page.has_more:
            assert page.random_cursor is None
            break
        rc = page.random_cursor
        assert rc is not None
        assert isinstance(rc["seed"], str)
        assert len(rc["seed"]) == 16
        assert isinstance(rc["h"], str)
        assert len(rc["h"]) == 16
        assert isinstance(rc["id"], int)
        cur = EngineCursor(
            cursor_id=rc["id"],
            random_seed_hex=rc["seed"],
            random_h_hex=rc["h"],
        )
    assert len(seen) == 4
    assert set(seen) == {100, 200, 250, 300}

    # Direct row lookup by IDs preserves caller order & attributes.
    by_ids = eng.get_novel_rows_by_ids([200, 999, 100])
    assert [
        (r.id, r.title, r.source, r.source_key, r.has_epub, r.file_missing, r.create_time_us) for r in by_ids
    ] == [
        (200, "Local200", "local", "local-200", False, True, 3000),
        (100, "Pixiv100", "pixiv", "100", True, False, 1000),
    ]


def test_tag_counts_suggestions_rebuild_flag_and_memory_breakdown():
    eng = RustNovelQueryEngine()
    stg = eng.create_staging(capacity=2)
    stg.push_batch(
        [
            _row(1, title="Book 1", tags=["百合", "日常"]),
            _row(2, title="Book 2", tags=["百合", "百合漫画"]),
        ]
    )
    eng.swap_from_staging(stg, [], True)
    assert eng.needs_rebuild() is False

    res = suggest_tag_aliases_from_counts(eng.tag_counts(), [], limit=5, offset=0, target_tag="百合")
    assert res["next_cursor"] is None
    assert len(res["items"]) == 1
    assert res["items"][0]["target"]["reference_count"] == 2
    assert res["items"][0]["target"]["id"] > 0
    assert [(c["name"], c["reference_count"]) for c in res["items"][0]["candidates"]] == [("百合漫画", 1)]

    breakdown = eng.memory_breakdown()
    names = {name for name, _, _ in breakdown}
    assert "postings_slab" in names
    assert "source_key_arena" in names
    assert "tag_index" not in names

    eng.mark_needs_rebuild()
    assert eng.needs_rebuild() is True


def test_lazy_rust_import_allows_pure_python_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    import copixiv.query_engine as query_engine_pkg

    orig_adapter = sys.modules["copixiv.query_engine.adapter"]
    monkeypatch.setitem(sys.modules, "copixiv_rs", None)
    monkeypatch.delitem(sys.modules, "copixiv.query_engine.adapter", raising=False)
    monkeypatch.delitem(sys.modules, "copixiv.export_openapi", raising=False)
    monkeypatch.setattr(query_engine_pkg, "adapter", orig_adapter)

    reloaded_adapter = importlib.import_module("copixiv.query_engine.adapter")
    importlib.import_module("copixiv.export_openapi")

    with pytest.raises(ModuleNotFoundError, match="maturin develop"):
        reloaded_adapter.RustNovelQueryEngine()


def test_series_dockey_roundtrips_in_place_and_keeps_random_cursor_stable():
    unfolded_ch = _row(101, series_id=10, series_name="Unfolded", chapter_count=1, is_series=False)
    folded_book = _row(
        202,
        source="esj",
        source_key="20",
        series_id=20,
        series_name="Folded",
        chapter_count=1,
        is_series=True,
    )
    eng = _build_engine([unfolded_ch, folded_book])

    # get_novel_rows_by_ids only returns DocKey::Novel rows; folded series live under get_series_rows_by_ids.
    initial_novels = {r.id: r for r in eng.get_novel_rows_by_ids([101, 202])}
    assert set(initial_novels) == {101}
    assert initial_novels[101].series_id == 10
    assert initial_novels[101].is_series is False
    initial_series = eng.get_series_rows_by_ids([20])
    assert len(initial_series) == 1
    assert initial_series[0].id == 202
    assert initial_series[0].series_id == 20
    assert initial_series[0].is_series is True
    assert initial_series[0].source_key == "20"

    # Update folded series 20 in-place with a new representative chapter 203 (NO delete_series_ids needed!)
    # Also pass delete_series_ids=[10] (unfolded series) -> must NOT remove unfolded chapter 101!
    eng.apply_delta(
        upsert_rows=[
            _row(102, series_id=10, series_name="Unfolded", chapter_count=1, is_series=False),
            _row(
                203,
                source="esj",
                source_key="20",
                series_id=20,
                series_name="Folded",
                chapter_count=2,
                is_series=True,
            ),
        ],
        delete_series_ids=[10],
    )
    updated_novels = {r.id: r for r in eng.get_novel_rows_by_ids([101, 102, 202, 203])}
    assert set(updated_novels) == {101, 102}
    assert updated_novels[101].is_series is False
    assert updated_novels[102].is_series is False
    updated_series = eng.get_series_rows_by_ids([20])
    assert len(updated_series) == 1
    assert updated_series[0].id == 203
    assert updated_series[0].is_series is True
    assert updated_series[0].chapter_count == 2


def test_background_rebuilder_records_error_and_backs_off():
    from copixiv.query_engine.sync import BackgroundRebuilder

    calls = 0

    class _FailingStore:
        def stream_snapshot(self, consume_total, consume_batch, batch_size=2000):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("pg down")
            consume_total(0)
            return [], True

    eng = RustNovelQueryEngine()
    rebuilder = BackgroundRebuilder(_FailingStore(), eng)
    rebuilder.schedule()
    assert rebuilder.wait(timeout=5.0) is True
    assert isinstance(rebuilder.last_error, RuntimeError)
    assert eng.needs_rebuild() is True
    assert calls == 1

    # Immediate re-schedule is suppressed by backoff (no retry storm).
    rebuilder.schedule()
    assert rebuilder.wait(timeout=5.0) is True
    assert calls == 1

    # Forced schedule recovers and clears last_error.
    rebuilder.schedule(force=True)
    assert rebuilder.wait(timeout=5.0) is True
    assert rebuilder.last_error is None
    assert eng.needs_rebuild() is False
    assert calls == 2
    rebuilder.close()


def test_attach_engine_runtime_does_not_leak_and_sync_explicit_engine():
    import gc
    import weakref

    from sqlalchemy.orm import sessionmaker

    from copixiv.db.delta import attach_engine_runtime, detach_engine_runtime, sync_engine_if_needed

    sf = sessionmaker()
    sf_ref = weakref.ref(sf)
    eng = _build_engine([_row(1, title="A")])
    detached = []

    def _hook(_delta):
        return None

    attach_engine_runtime(sf, eng, _hook, on_detach=lambda: detached.append(True))
    detach_engine_runtime(sf)
    assert detached == [True]

    del sf
    gc.collect()
    assert sf_ref() is None

    # Even without explicit detach, delta.py holds no global strong reference to session_factory.
    def _attach_without_detach():
        sf2 = sessionmaker()
        ref = weakref.ref(sf2)
        eng_local = _build_engine([_row(1, title="C")])

        def _noncyclic_hook(_delta):
            return None

        attach_engine_runtime(sf2, eng_local, _noncyclic_hook, on_detach=lambda: None)
        return ref

    sf2_ref = _attach_without_detach()
    gc.collect()
    assert sf2_ref() is None

    # sync_engine_if_needed with explicit engine schedules rebuild via rebuilder when hook is absent.
    scheduled = []

    class _DummyRebuilder:
        def is_busy(self):
            return False

        def schedule(self, *, force: bool = False):
            scheduled.append(force)

        def wait(self, timeout: float = 60.0):
            return True

    class _DummySession:
        info: dict = {}

    eng2 = _build_engine([_row(1, title="B")])
    eng2.attach_rebuilder(_DummyRebuilder())
    eng2.mark_needs_rebuild()
    sync_engine_if_needed(_DummySession(), engine=eng2)
    assert scheduled == [False]


def test_exclude_tags_any_tags_and_count_blocked_combinations():
    rows = [
        _row(1, title="One", tags=["Fantasy", "R-18"]),
        _row(2, title="Two", tags=["fantasy", "Isekai"]),
        _row(3, title="Three", tags=["Romance", "r-18"]),
        _row(4, title="Four", tags=["SciFi", "Blocked"]),
        _row(5, title="Five", tags=["Fantasy", "Blocked", "DropMe"]),
    ]
    eng = _build_engine(rows, blocked_tags=["blocked"], exclude_default=True)

    # exclude_tags matches case-insensitively and ignores unknown tags
    assert eng.list_matching_keys(EngineQuery(exclude_tags=("r-18", "unknown")))[0] == [2]

    # exclude_tags is independent of exclude_blocked_tags=False
    assert eng.list_matching_keys(EngineQuery(exclude_tags=("dropme",), exclude_blocked_tags=False))[0] == [
        1,
        2,
        3,
        4,
    ]

    # exclude_tags still subtracts when count_blocked=True
    q_cb_ex = EngineQuery(exclude_tags=("DROPME",), count_blocked=True)
    assert eng.list_matching_keys(q_cb_ex)[0] == [4]
    assert eng.count_novels(q_cb_ex, cap=100).count == 1

    # any_tags unions matching tags case-insensitively
    assert eng.list_matching_keys(EngineQuery(any_tags=("ISEKAI", "romance", "missing")))[0] == [2, 3]
    assert eng.list_matching_keys(EngineQuery(any_tags=("missing_only",)))[0] == []
    assert eng.has_match(EngineQuery(any_tags=("missing_only",))) is False

    # tags + any_tags + exclude_tags combined
    q_combo = EngineQuery(
        tags=("FANTASY",),
        any_tags=("r-18", "isekai"),
        exclude_tags=("R-18",),
    )
    assert eng.list_matching_keys(q_combo)[0] == [2]
    assert [r.id for r in eng.query_novel_rows(q_combo, order_by="id", descending=False, limit=10).rows] == [
        2
    ]

    # tags + any_tags + count_blocked
    q_cb_any = EngineQuery(any_tags=("scifi", "FANTASY"), count_blocked=True)
    assert eng.list_matching_keys(q_cb_any)[0] == [4, 5]

    # Contradictory tags + exclude_tags -> empty
    assert eng.list_matching_keys(EngineQuery(tags=("fantasy",), exclude_tags=("FANTASY",)))[0] == []


def test_unicode_case_insensitive_tag_and_blocked_matching():
    rows = [
        _row(1, title="T1", tags=["Café", "Ñoño"]),
        _row(2, title="T2", tags=["CAFÉ", "Привет"]),
        _row(3, title="T3", tags=["Übung", "ΜΟΣ"]),
        _row(4, title="T4", tags=["Жизнь", "clean"]),
    ]
    eng = _build_engine(rows, blocked_tags=["ЖИЗНЬ"], exclude_default=True)

    # Blocked Unicode tag matched case-insensitively on initial build
    assert eng.list_matching_keys(EngineQuery())[0] == [1, 2, 3]
    assert eng.list_matching_keys(EngineQuery(count_blocked=True))[0] == [4]

    # tags / any_tags / exclude_tags Unicode case-insensitivity
    assert eng.list_matching_keys(EngineQuery(tags=("café",)))[0] == [1, 2]
    assert eng.list_matching_keys(EngineQuery(tags=("ñoño",)))[0] == [1]
    assert eng.list_matching_keys(EngineQuery(tags=("ПРИВЕТ",)))[0] == [2]
    assert eng.list_matching_keys(EngineQuery(tags=("übung", "μος")))[0] == [3]
    assert eng.list_matching_keys(EngineQuery(any_tags=("ÑOÑO", "übung"), exclude_tags=("café",)))[0] == [3]

    # Incremental delta upsert matches Unicode blocked tag & blocked_tags replacement
    eng.apply_delta(
        upsert_rows=[
            _row(5, title="T5", tags=["жизнь"]),
            _row(6, title="T6", tags=["Éclair"]),
        ]
    )
    assert eng.list_matching_keys(EngineQuery(count_blocked=True))[0] == [4, 5]

    eng.apply_delta(blocked_tags=["ÉCLAIR"])
    assert eng.list_matching_keys(EngineQuery(count_blocked=True))[0] == [6]
    assert eng.list_matching_keys(EngineQuery())[0] == [1, 2, 3, 4, 5]


def test_tag_counts_after_mutations_deletes_and_rebuild():
    eng = _build_engine(
        [
            _row(1, tags=["Alpha", "Shared"]),
            _row(2, tags=["Beta", "Shared"]),
            _row(
                100, source="esj", source_key="10", series_id=10, tags=["SeriesTag", "Shared"], is_series=True
            ),
        ]
    )

    def _counts() -> dict[str, int]:
        return {name: rc for _, name, rc in eng.tag_counts()}

    assert _counts() == {"Alpha": 1, "Beta": 1, "SeriesTag": 1, "Shared": 3}

    # Mutate tags on novel 1 & folded series 10
    eng.apply_delta(
        upsert_rows=[
            _row(1, tags=["Gamma", "Shared"]),
            _row(101, source="esj", source_key="10", series_id=10, tags=["Shared"], is_series=True),
        ]
    )
    assert _counts() == {"Beta": 1, "Gamma": 1, "Shared": 3}

    # Delete novel 2 and folded series 10
    eng.apply_delta(delete_ids=[2], delete_series_ids=[10])
    assert _counts() == {"Gamma": 1, "Shared": 1}

    # Revive previously zero-count tag "Alpha"
    eng.apply_delta(upsert_rows=[_row(3, tags=["Alpha", "Shared"])])
    assert _counts() == {"Alpha": 1, "Gamma": 1, "Shared": 2}

    # Full rebuild via staging matches
    stg = eng.create_staging(capacity=2)
    stg.push_batch([_row(1, tags=["Gamma", "Shared"]), _row(3, tags=["Alpha", "Shared"])])
    eng.swap_from_staging(stg, [], True)
    assert _counts() == {"Alpha": 1, "Gamma": 1, "Shared": 2}
