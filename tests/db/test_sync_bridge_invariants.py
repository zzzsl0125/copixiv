"""Step 2 invariants: PG<->Rust sync bridge bugs, zero-PG hydration, and async rebuild."""

from __future__ import annotations

import gc
import threading
from datetime import UTC, datetime

from sqlalchemy import event

from copixiv.core.search import QuerySpec
from copixiv.db import models
from copixiv.db.delta import PendingEngineDelta, get_attached_engine
from copixiv.db.novel_snapshot import PgSnapshotStore
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.tags.repo import SQLAlchemyTagRepository
from copixiv.query_engine import sync as qe_sync
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceHttpManager, SourceRegistry
from copixiv.sources.esj import EsjSourcePlugin


def test_non_folded_series_delete_never_emits_delete_series_ids(committed_session_factory):
    now = datetime(2025, 8, 1, 12, 0, tzinfo=UTC)
    with committed_session_factory() as s, s.begin():
        s.add(models.Author(author_id=10, source="pixiv", source_key="10", author_name="PixAuth"))
        s.flush()
        s.add(
            models.Series(
                series_id=500,
                source="pixiv",
                source_key="500",
                series_name="PixSeries",
                author_id=10,
            )
        )
        s.flush()
        s.add(
            models.Novel(
                id=5001,
                title="Ch1",
                author_id=10,
                series_id=500,
                source="pixiv",
                source_key="5001",
                create_time=now,
            )
        )

    store = PgSnapshotStore(committed_session_factory, default_fold_sources=frozenset({"esj"}))

    # Delete the non-folded Pixiv series via ORM after unlinking chapter 5001.
    captured_payloads = []
    orig_fetch = PgSnapshotStore.fetch_delta_payload

    with committed_session_factory() as s, s.begin():
        n = s.get(models.Novel, 5001)
        ser = s.get(models.Series, 500)
        assert n is not None
        assert ser is not None
        n.series_id = None
        s.delete(ser)

    # Also verify directly via fetch_delta_payload with captured series_sources for unfolded source.
    payload = orig_fetch(
        store,
        PendingEngineDelta(series_ids={500}, series_sources={500: "pixiv"}),
    )
    captured_payloads.append(payload)
    assert payload.delete_series_ids == []

    # Verify unfolded novel 5001 is still alive in Rust with series_id=None.
    with committed_session_factory() as s:
        cards = SQLAlchemyNovelRepository(s).get_novel_cards_by_ids([5001])
        assert len(cards) == 1
        assert cards[0].id == 5001
        assert cards[0].series_id is None


def test_orm_author_name_update_syncs_unfolded_novels_and_folded_series(committed_session_factory):
    now = datetime(2025, 8, 1, 12, 0, tzinfo=UTC)
    with committed_session_factory() as s, s.begin():
        s.add(models.Author(author_id=20, source="pixiv", source_key="20", author_name="OldPixAuth"))
        s.add(models.Author(author_id=21, source="esj", source_key="esj:21", author_name="OldEsjAuth"))
        s.flush()
        s.add(
            models.Series(
                series_id=600,
                source="esj",
                source_key="600",
                series_name="EsjBook",
                author_id=21,
            )
        )
        s.flush()
        s.add(
            models.Novel(
                id=6001,
                title="PixSolo",
                author_id=20,
                source="pixiv",
                source_key="6001",
                create_time=now,
            )
        )
        s.add(
            models.Novel(
                id=6002,
                title="EsjCh1",
                author_id=21,
                series_id=600,
                source="esj",
                source_key="600/6002",
                create_time=now,
            )
        )

    # Rename both authors purely via ORM attribute assignment.
    with committed_session_factory() as s, s.begin():
        a20 = s.get(models.Author, 20)
        a21 = s.get(models.Author, 21)
        assert a20 is not None
        assert a21 is not None
        a20.author_name = "RenamedPixAuth"
        a21.author_name = "RenamedEsjAuth"

    with committed_session_factory() as s:
        repo = SQLAlchemyNovelRepository(s)
        cards = {c.id: c for c in repo.get_novel_cards_by_ids([6001, 6002])}
        assert cards[6001].author_name == "RenamedPixAuth"
        assert cards[6002].author_name == "RenamedEsjAuth"
        assert cards[6002].is_series is True

        # Exact author_name and keyword searches hit the updated names in Rust.
        assert repo.list_matching_keys(QuerySpec(conditions=[("author_name", "RenamedPixAuth")])) == (
            [6001],
            [],
        )
        assert repo.list_matching_keys(QuerySpec(conditions=[("author_name", "RenamedEsjAuth")])) == (
            [],
            [600],
        )
        assert repo.list_matching_keys(QuerySpec(conditions=[("keyword", "renamedesjauth")])) == ([], [600])
        assert repo.list_matching_keys(QuerySpec(conditions=[("author_name", "OldPixAuth")])) == ([], [])


def test_series_pg_drilldown_case_insensitive_tags_and_blocked_tags(committed_session_factory):
    now = datetime(2025, 8, 1, 12, 0, tzinfo=UTC)
    with committed_session_factory() as s, s.begin():
        s.add(models.Author(author_id=30, source="esj", source_key="esj:30", author_name="A30"))
        s.flush()
        s.add(
            models.Series(
                series_id=700,
                source="esj",
                source_key="700",
                series_name="EsjCI",
                author_id=30,
            )
        )
        s.flush()
        s.add_all(
            [
                models.Novel(
                    id=7001,
                    title="Ch1",
                    author_id=30,
                    series_id=700,
                    series_index=1,
                    source="esj",
                    source_key="700/7001",
                    tags=["R-18", "Fantasy"],
                    create_time=now,
                ),
                models.Novel(
                    id=7002,
                    title="Ch2",
                    author_id=30,
                    series_id=700,
                    series_index=2,
                    source="esj",
                    source_key="700/7002",
                    tags=["r-18", "NTR"],
                    create_time=now,
                ),
            ]
        )
        SQLAlchemyTagRepository(s).create_preference({"tag": "ntr", "preference": "blocked", "sort_index": 0})

    with committed_session_factory() as s:
        repo = SQLAlchemyNovelRepository(s)
        # Case-insensitive tag filter ("r-18" matches "R-18") + case-insensitive blocked tag ("ntr" hides "NTR").
        res = repo.get_novels(
            QuerySpec(
                conditions=[("series_id", "700"), ("tags", "r-18")], order_by="id", order_direction="ASC"
            )
        )
        assert [c.id for c in res["novels"]] == [7001]

        # only_blocked matches "NTR" via lowercase blocked preference "ntr".
        blocked = repo.get_novels(
            QuerySpec(conditions=[("series_id", "700")], order_by="id"),
            only_blocked=True,
        )
        assert [c.id for c in blocked["novels"]] == [7002]
        assert repo.has_excluded_novels(QuerySpec(conditions=[("series_id", "700")])) is True

        # Unblocked explicit filter matches both "R-18" and "r-18" via uppercase "R-18".
        both = repo.get_novels(
            QuerySpec(
                conditions=[("series_id", "700"), ("tags", "R-18")],
                exclude_blocked_tags=False,
                order_by="id",
                order_direction="ASC",
            )
        )
        assert [c.id for c in both["novels"]] == [7001, 7002]


def test_zero_pg_hydrate_novel_links_and_source_key_exact_lookup(committed_session_factory):
    now = datetime(2025, 8, 1, 12, 0, tzinfo=UTC)
    with committed_session_factory() as s, s.begin():
        s.add(models.Author(author_id=40, source="pixiv", source_key="40", author_name="A40"))
        s.add(models.Author(author_id=41, source="esj", source_key="esj:41", author_name="A41"))
        s.flush()
        s.add(
            models.Series(
                series_id=800,
                source="esj",
                source_key="8888",
                series_name="EsjHydrate",
                author_id=41,
            )
        )
        s.flush()
        s.add_all(
            [
                models.Novel(
                    id=8001,
                    title="Pixiv8001",
                    author_id=40,
                    source="pixiv",
                    source_key="9998001",
                    create_time=now,
                ),
                models.Novel(
                    id=8002,
                    title="EsjCh",
                    author_id=41,
                    series_id=800,
                    source="esj",
                    source_key="8888/8002",
                    create_time=now,
                ),
            ]
        )

    http_mgr = SourceHttpManager(None)
    registry = SourceRegistry(
        [
            PixivSourcePlugin(http_manager=http_mgr),
            LocalSourcePlugin(),
            EsjSourcePlugin(http_manager=http_mgr),
        ]
    )

    with committed_session_factory() as s:
        repo = SQLAlchemyNovelRepository(s)
        # source_key exact filter matches both unfolded novel and folded series card in Rust.
        assert repo.list_matching_keys(QuerySpec(conditions=[("source_key", "9998001")])) == ([8001], [])
        assert repo.list_matching_keys(QuerySpec(conditions=[("source_key", "8888")])) == ([], [800])

        novels = repo.get_novels(QuerySpec(order_by="id", order_direction="ASC"))["novels"]
        assert [n.id for n in novels] == [8001, 8002]

        executed_sql: list[str] = []

        def _count_sql(_conn, _cursor, statement, *_args):
            executed_sql.append(statement)

        bind = s.get_bind()
        event.listen(bind, "before_cursor_execute", _count_sql)
        try:
            repo.hydrate_links(novels, source_registry=registry)
        finally:
            event.remove(bind, "before_cursor_execute", _count_sql)

        assert executed_sql == [], f"Expected zero PG queries during hydrate_links, got: {executed_sql}"
        assert novels[0].external_url == "https://www.pixiv.net/novel/show.php?id=9998001"
        assert novels[1].external_url == "https://www.esjzone.cc/detail/8888.html"


def test_background_rebuild_runs_off_commit_thread_without_gc_collect(
    committed_session_factory,
    monkeypatch,
):
    eng = get_attached_engine(committed_session_factory)
    assert eng is not None

    gc_calls: list[int] = []
    rebuild_threads: list[str] = []
    orig_build = qe_sync.build_engine_from_store

    def _spy_gc(*_args, **_kwargs):
        gc_calls.append(1)
        return 0

    def _spy_build(*args, **kwargs):
        rebuild_threads.append(threading.current_thread().name)
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(gc, "collect", _spy_gc)
    monkeypatch.setattr(qe_sync, "build_engine_from_store", _spy_build)

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(
            models.SourceConfig(
                source="pixiv",
                enabled=True,
                config={"fold_series": True},
            )
        )

    assert eng.wait_for_rebuild(timeout=10.0) is True
    assert eng.needs_rebuild() is False
    assert gc_calls == [], "Background engine rebuild must never call gc.collect()"
    assert rebuild_threads == ["copixiv-engine-rebuild"]
