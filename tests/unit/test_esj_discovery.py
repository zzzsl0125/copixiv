"""Unit tests: ESJZone discovery, author expansion, and cross-source special follow."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

import pytest

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_PIXIV
from copixiv.core.sources import SourceCredentialRecord, SourceRuntimeConfig
from copixiv.db.models import Setting
from copixiv.features.novels.ingest import BookIngestOutcome, IngestOutcome
from copixiv.features.novels.ingest.book_types import (
    BookOutcomeAccumulator,
    _PersistBatchResult,
    load_source_runtime_and_creds,
)
from copixiv.features.novels.use_cases import discovery as discovery_uc
from copixiv.features.novels.use_cases import esj_discovery as esj_uc
from copixiv.sources.esj.client import EsjChallengeError
from copixiv.sources.esj.parser import EsjBookCard, EsjBookListPage
from copixiv.sources.esj.plugin import EsjSourcePlugin
from copixiv.sources.registry import SourceRegistry


class _Res:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _Res:
        return self

    def all(self) -> list[Any]:
        return list(self._items)


class _DummySession:
    def __init__(
        self,
        rows: list[Any] | None = None,
        existing: set[str] | None = None,
        settings: dict[str, str] | None = None,
    ) -> None:
        self._rows = rows or []
        self._existing = existing
        self._settings = settings if settings is not None else {}

    def get(self, model: Any, key: Any) -> Any:
        if model is Setting and key in self._settings:
            return Setting(key=key, value=self._settings[key])
        return None

    def merge(self, obj: Any) -> Any:
        if isinstance(obj, Setting):
            self._settings[obj.key] = obj.value
        return obj

    def execute(self, stmt: Any) -> _Res:
        if self._existing is None:
            return _Res(self._rows)
        queried = [
            str(x) for v in stmt.compile().params.values() if isinstance(v, (list, tuple, set)) for x in v
        ]
        return _Res([b for b in queried if b in self._existing])

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _RoundRobinSession(_DummySession):
    def execute(self, stmt: Any) -> _Res:
        compiled = stmt.compile()
        sql = str(compiled)
        params = compiled.params
        rows = sorted(self._rows, key=lambda r: r[0])
        if "series.series_id >" in sql:
            cutoff = int(params["series_id_1"])
            rows = [r for r in rows if r[0] > cutoff]
        elif "series.series_id <=" in sql:
            cutoff = int(params["series_id_1"])
            rows = [r for r in rows if r[0] <= cutoff]
        if "LIMIT" in sql:
            limit_val = int(params["param_1"])
            rows = rows[:limit_val]
        return _Res(rows)


class _DummySourceService:
    def __init__(self, registry: SourceRegistry, enabled: set[str] | None = None) -> None:
        self.registry = registry
        self.enabled = enabled if enabled is not None else {SOURCE_ESJ, SOURCE_PIXIV}

    def is_enabled(self, source: str) -> bool:
        return source in self.enabled

    def require_enabled(self, source: str) -> Any:
        if not self.is_enabled(source):
            raise ValidationError(f"书源 {source} 已禁用")
        return self.registry.get(source)

    def get_runtime_config(self, source: str, session: Any = None) -> SourceRuntimeConfig:
        return SourceRuntimeConfig(source=source, enabled=self.is_enabled(source))

    def get_credentials(self, source: str, session: Any = None) -> Sequence[SourceCredentialRecord]:
        return ()


class _StubEsjPlugin(EsjSourcePlugin):
    def __init__(
        self, *, list_pages=None, tag_pages=None, author_books=None, feed_book_ids=None, challenge=False
    ):
        super().__init__(default_request_interval=0.0)
        self.list_pages = list_pages or {}
        self.tag_pages = tag_pages or {}
        self.author_books = author_books or {}
        self.feed_book_ids = feed_book_ids or []
        self.challenge = challenge
        self.list_calls: list[tuple[int, int, int]] = []
        self.tag_calls: list[tuple[str, int, int, int]] = []
        self.author_calls: list[str] = []

    async def fetch_book_list(self, *, category=2, sort=7, page=1, runtime, credentials):
        if self.challenge:
            raise EsjChallengeError("CF challenge")
        self.list_calls.append((category, sort, page))
        return self.list_pages.get(page, EsjBookListPage(items=(), page=page, total_pages=1))

    async def fetch_tag_books(self, query, *, category=0, sort=7, page=1, runtime, credentials):
        self.tag_calls.append((query, category, sort, page))
        return self.tag_pages.get((query, page), EsjBookListPage(items=(), page=page, total_pages=1))

    async def fetch_author_books(self, author_name, *, category=0, sort=1, max_pages=5, runtime, credentials):
        self.author_calls.append(author_name)
        return list(self.author_books.get(author_name, ()))

    async def fetch_author_feed(self, author_source_keys, runtime, credentials):
        return list(self.feed_book_ids)


class _RecordingIngestor:
    calls: list[tuple[str, str, bool]] = []
    outcomes: dict[str, BookIngestOutcome | BaseException] = {}

    def __init__(self, **kw: Any) -> None:
        pass

    @classmethod
    def reset(cls, outcomes: dict[str, BookIngestOutcome | BaseException] | None = None) -> None:
        cls.calls, cls.outcomes = [], dict(outcomes or {})

    async def ingest_book(self, source: str, book_key: str, *, force=False, batch_size=25, on_progress=None):
        self.calls.append((source, book_key, force))
        res = self.outcomes.get(book_key)
        if isinstance(res, BaseException):
            raise res
        return res or BookIngestOutcome(
            titles=[f"Book {book_key}"], new_titles=[f"Book {book_key}"], new_count=1
        )


class _StubAuthorRepo:
    cooldown: set[str] = set()
    completed: set[str] = set()
    rows_by_id: dict[int, dict[str, Any]] = {}
    touched: list[tuple[str, str]] = []
    special_by_source: dict[str, list[str]] = {}
    special_esj_targets: tuple[list[str], list[str]] = ([], [])

    def __init__(self, session: Any) -> None:
        pass

    @classmethod
    def reset(cls) -> None:
        cls.cooldown, cls.completed, cls.rows_by_id, cls.touched = set(), set(), {}, []
        cls.special_by_source, cls.special_esj_targets = {}, ([], [])

    def find_updated_names_within(self, source, names, hours):
        low = {n.strip().lower() for n in self.cooldown}
        return {n.strip().lower() for n in names if n.strip().lower() in low}

    def find_names_with_last_update(self, source, names):
        low = {n.strip().lower() for n in self.completed}
        return {n.strip().lower() for n in names if n.strip().lower() in low}

    def was_any_updated_within(self, source, name, hours):
        return bool(self.find_updated_names_within(source, (name,), hours))

    def touch_last_update_by_source_name(self, source, name):
        self.touched.append((source, name))

    def get_by_id(self, aid: int):
        return self.rows_by_id.get(aid)

    def get_special_follow_authors_by_source(self):
        return dict(self.special_by_source)

    def get_special_follow_targets(self, source: str):
        return self.special_esj_targets if source == SOURCE_ESJ else ([], [])


def _card(
    bid: str, author: str = "A", likes: int = 500, words: int = 50_000, r18: bool = True
) -> EsjBookCard:
    return EsjBookCard(bid, f"Book {bid}", author_name=author, likes=likes, word_count=words, is_r18=r18)


def _page(page: int, total: int, *cards: EsjBookCard) -> EsjBookListPage:
    return EsjBookListPage(page=page, total_pages=total, items=cards)


async def _run_ranking(plugin: _StubEsjPlugin, existing: set[str] | None = None, **kw: Any):
    reg = SourceRegistry([plugin])
    defaults: dict[str, Any] = dict(
        category=2,
        sort=7,
        session_factory=lambda: _DummySession(existing=existing),
        file_storage=None,
        image_downloader=None,
        source_registry=reg,
        source_service=_DummySourceService(reg),
    )
    defaults.update(kw)
    with ExitStack() as st:
        st.enter_context(patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor))
        st.enter_context(patch.object(esj_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        st.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))
        return await esj_uc.fetch_esj_ranking(**defaults)


@pytest.mark.asyncio
async def test_esj_ranking_filters_early_stops_and_expands_authors():
    plugin = _StubEsjPlugin(
        list_pages={
            1: _page(
                1,
                3,
                _card("b1", "甲", 250),
                _card("b2", "乙", 300),
                _card("b3", "佚名", 180),
                _card("b4", "丙", 400, words=100),
            ),
            2: _page(2, 3, _card("b5", "丁", 10)),
            3: _page(3, 3, _card("b6", "戊", 1)),
        },
        author_books={"甲": [_card("b1", "甲"), _card("b1_extra", "甲")]},
    )
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.cooldown = {"乙"}
    msgs: list[str] = []

    async def _prog(m: str) -> None:
        msgs.append(m)

    res = await _run_ranking(
        plugin,
        pages=3,
        min_like=100,
        min_words=10_000,
        r18_only=True,
        expand_authors=True,
        max_books=10,
        on_progress=_prog,
    )
    assert plugin.list_calls == [(2, 7, 1), (2, 7, 2)]
    assert plugin.author_calls == ["甲"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b1_extra", "b3"]
    assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "甲")]
    assert "新增 3 本小说" in res.summary
    assert any("正在读取第 1/3 页" in m for m in msgs)


@pytest.mark.asyncio
async def test_esj_ranking_max_books_truncation_and_external_only():
    plugin = _StubEsjPlugin(
        list_pages={1: _page(1, 1, _card("b1", "A1", 500), _card("b2", "A2", 450), _card("b3", "A3", 400))},
        author_books={
            "A1": [_card("b1", "A1"), _card("b1b", "A1")],
            "A2": [_card("b2", "A2"), _card("b2b", "A2")],
            "A3": [_card("b3", "A3")],
        },
    )
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    res = await _run_ranking(plugin, pages=1, min_like=100, expand_authors=True, max_books=3)
    assert plugin.author_calls == ["A1", "A2"]
    assert [c[1] for c in _RecordingIngestor.calls] == [
        "b1",
        "b1b",
        "b2",
    ]
    assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "A1")]
    assert "新增 3 本小说" in res.summary

    ext_plugin = _StubEsjPlugin(
        list_pages={
            1: _page(1, 1, _card("b_ext", "E", 600), _card("b1", "A1"), _card("b2", "A2"), _card("b3", "A3"))
        }
    )
    _RecordingIngestor.reset({"b_ext": BookIngestOutcome(skipped_external=12)})
    res_ext = await _run_ranking(
        ext_plugin, existing=set(), pages=None, expand_authors=False, max_books=2, skip_existing=True
    )
    assert [c[1] for c in _RecordingIngestor.calls] == ["b_ext", "b1", "b2"]
    assert "新增 2 本小说" in res_ext.summary
    assert "跳过外链 12 条" in res_ext.summary


@pytest.mark.asyncio
async def test_esj_ranking_skip_existing_lazy_pagination_and_force_flags():
    plugin = _StubEsjPlugin(
        list_pages={
            1: _page(1, 3, _card("b1", "A1"), _card("b2", "A2")),
            2: _page(2, 3, _card("b3", "A3"), _card("b4", "A4")),
            3: _page(3, 3, _card("b5", "A5"), _card("b6", "A6")),
        }
    )
    _RecordingIngestor.reset()
    r1 = await _run_ranking(
        plugin, existing=set(), pages=None, expand_authors=False, max_books=2, skip_existing=True
    )
    assert plugin.list_calls == [(2, 7, 1)]
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2"]
    assert "跳过已入库" not in r1.summary

    _RecordingIngestor.reset()
    plugin.list_calls.clear()
    r2 = await _run_ranking(
        plugin, existing={"b1", "b2"}, pages=None, expand_authors=False, max_books=2, skip_existing=True
    )
    assert plugin.list_calls == [(2, 7, 1), (2, 7, 2)]
    assert [c[1] for c in _RecordingIngestor.calls] == [
        "b3",
        "b4",
    ]
    assert "跳过已入库 2 本" in r2.summary

    _RecordingIngestor.reset()
    plugin.list_calls.clear()
    r3 = await _run_ranking(
        plugin,
        existing={"b1", "b2", "b3", "b4", "b5", "b6"},
        pages=None,
        expand_authors=False,
        max_books=2,
        skip_existing=True,
    )
    assert len(plugin.list_calls) == 3
    assert _RecordingIngestor.calls == []
    assert "均已入库" in r3.summary

    # skip_existing=False consumes quota; force=True overrides skip_existing=True.
    _RecordingIngestor.reset({k: BookIngestOutcome(skipped_existing=3) for k in ("b1", "b2")})
    r_no_skip = await _run_ranking(
        plugin,
        existing={"b1", "b2"},
        pages=None,
        expand_authors=False,
        max_books=2,
        skip_existing=False,
        force=False,
    )
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2"]
    assert "跳过已有 6 章" in r_no_skip.summary
    _RecordingIngestor.reset()
    await _run_ranking(
        plugin,
        existing={"b1", "b2"},
        pages=None,
        expand_authors=False,
        max_books=2,
        skip_existing=True,
        force=True,
    )
    assert _RecordingIngestor.calls == [(SOURCE_ESJ, "b1", True), (SOURCE_ESJ, "b2", True)]


@pytest.mark.asyncio
async def test_esj_ranking_resumes_truncated_author_and_handles_unindexed_book():
    plugin = _StubEsjPlugin(
        list_pages={1: _page(1, 1, _card("a1", "作者A"), _card("b1", "作者B"))},
        author_books={
            "作者A": [_card(f"a{i}", "作者A") for i in range(1, 5)],
            "作者B": [_card("b1", "作者B")],
        },
    )
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    await _run_ranking(
        plugin, existing=set(), pages=None, expand_authors=True, max_books=2, skip_existing=True
    )
    assert plugin.author_calls == ["作者A"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["a1", "a2"]
    assert _StubAuthorRepo.touched == []

    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    plugin.author_calls.clear()
    r2 = await _run_ranking(
        plugin, existing={"a1", "a2"}, pages=None, expand_authors=True, max_books=2, skip_existing=True
    )
    assert [c[1] for c in _RecordingIngestor.calls] == ["a3", "a4"]
    assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "作者A")]
    assert "跳过已入库 2 本" in r2.summary

    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.completed = {"作者A"}
    plugin.author_calls.clear()
    await _run_ranking(
        plugin,
        existing={"a1", "a2", "a3", "a4"},
        pages=None,
        expand_authors=True,
        max_books=2,
        skip_existing=True,
    )
    assert plugin.author_calls == ["作者B"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1"]

    # Completed author still expands if a brand-new book shows up on the ranking page.
    p_new = _StubEsjPlugin(
        list_pages={1: _page(1, 1, _card("a1", "作者A"), _card("a_new", "作者A"))},
        author_books={"作者A": [_card("a1", "作者A"), _card("a_new", "作者A"), _card("a_unseen", "作者A")]},
    )
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.completed = {"作者A"}
    rn = await _run_ranking(
        p_new, existing={"a1"}, pages=None, expand_authors=True, max_books=10, skip_existing=True
    )
    assert [c[1] for c in _RecordingIngestor.calls] == [
        "a_new",
        "a_unseen",
    ]
    assert "跳过已入库 1 本" in rn.summary


@pytest.mark.asyncio
async def test_esj_ranking_stops_on_duplicate_page_and_consecutive_failures():
    dup = _StubEsjPlugin(
        list_pages={1: _page(1, 50, _card("b1"), _card("b2")), 2: _page(2, 50, _card("b1"), _card("b2"))}
    )
    _RecordingIngestor.reset()
    assert (
        "均已入库"
        in (
            await _run_ranking(
                dup, existing={"b1", "b2"}, pages=None, expand_authors=False, max_books=10, skip_existing=True
            )
        ).summary
    )
    assert dup.list_calls == [(2, 7, 1), (2, 7, 2)]

    fail = _StubEsjPlugin(list_pages={p: _page(p, 50, _card(f"f{p}", f"FA{p}")) for p in range(1, 20)})
    _RecordingIngestor.reset({f"f{p}": RuntimeError("err") for p in range(1, 20)})
    rf = await _run_ranking(
        fail, existing=set(), pages=None, expand_authors=False, max_books=5, skip_existing=True
    )
    assert len(fail.list_calls) == 10
    assert "失败 10 本" in rf.summary


@pytest.mark.asyncio
async def test_esj_search_author_books_book_update_and_challenge_propagation():
    plugin = _StubEsjPlugin(
        tag_pages={
            ("異世界", 1): _page(1, 1, _card("s1", "A1", 200), _card("s2", "A2", 150), _card("s3", "A3", 120))
        },
        author_books={"山田": [_card("a1", "山田"), _card("a2", "山田")]},
        challenge=True,
    )
    reg = SourceRegistry([plugin])
    svc = _DummySourceService(reg)
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.rows_by_id = {
        -42: {"author_id": -42, "author_name": "山田", "source": SOURCE_ESJ, "source_key": "name:山田"},
        99: {"author_id": 99, "author_name": "PixivAuthor", "source": SOURCE_PIXIV, "source_key": "99"},
    }
    _StubAuthorRepo.cooldown = {"山田"}

    with ExitStack() as st:
        st.enter_context(patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor))
        st.enter_context(patch.object(esj_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        st.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))
        kw: dict[str, Any] = dict(
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=reg,
            source_service=svc,
        )

        rs = await esj_uc.fetch_esj_search(
            query="異世界", category=0, sort=7, pages=2, min_like=100, expand_authors=False, max_books=2, **kw
        )
        assert [c[1] for c in _RecordingIngestor.calls] == [
            "s1",
            "s2",
        ]
        assert rs.summary == "ESJ 搜索 (異世界): 新增 2 本小说"
        with pytest.raises(ValidationError):
            await esj_uc.fetch_esj_search(query="   ", **kw)

        with pytest.raises(ValidationError, match="不属于 ESJ"):
            await esj_uc.fetch_esj_author_books(author="99", **kw)
        _RecordingIngestor.reset()
        assert "跳过" in (await esj_uc.fetch_esj_author_books(author="-42", force=False, **kw)).summary
        assert _RecordingIngestor.calls == []
        forced = await esj_uc.fetch_esj_author_books(author="-42", force=True, **kw)
        assert [c[1] for c in _RecordingIngestor.calls] == [
            "a1",
            "a2",
        ]
        assert forced.summary == "ESJ 作者 山田: 新增 2 本小说"

        _RecordingIngestor.reset(
            {
                "1001": BookIngestOutcome(
                    titles=["新話"], new_titles=["新話"], new_count=1, skipped_existing=5
                ),
                "1002": RuntimeError("tmp"),
            }
        )
        assert (
            "暂无收藏"
            in (
                await esj_uc.update_esj_library_books(
                    only_favourites=True,
                    session_factory=lambda: _DummySession([]),
                    file_storage=None,
                    image_downloader=None,
                    source_registry=reg,
                    source_service=svc,
                )
            ).summary
        )
        ru = await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=2,
            session_factory=lambda: _DummySession([(1, "1001"), (2, "1002")]),
            file_storage=None,
            image_downloader=None,
            source_registry=reg,
            source_service=svc,
        )
        assert "新增 1 本小说" in ru.summary
        assert "跳过已有 5 章" in ru.summary
        assert "失败 1 本" in ru.summary

        with pytest.raises(EsjChallengeError):
            await esj_uc.fetch_esj_ranking(**kw)


@pytest.mark.asyncio
async def test_special_follow_merges_pixiv_and_esj_authors_and_books():
    from copixiv.features.novels.ingest import source_actions as source_actions_mod
    from copixiv.sources.pixiv import PixivSourcePlugin

    class _StubPixiv(PixivSourcePlugin):
        async def fetch_author_feed(self, keys, runtime, creds):
            assert list(keys) == ["111"]
            return [{"id": 777}]

    reg = SourceRegistry([_StubPixiv(), _StubEsjPlugin(feed_book_ids=["3001", "3002"])])  # type: ignore[list-item]
    svc = _DummySourceService(reg, enabled={SOURCE_PIXIV, SOURCE_ESJ})
    _RecordingIngestor.reset(
        {
            "3001": BookIngestOutcome(titles=["ESJ新作"], new_titles=["ESJ新作"], new_count=1),
            "3002": BookIngestOutcome(skipped_existing=4),
            "3003": BookIngestOutcome(titles=["追更章"], new_titles=["追更章"], new_count=1),
        }
    )
    _StubAuthorRepo.reset()
    _StubAuthorRepo.special_by_source = {SOURCE_PIXIV: ["111"], SOURCE_ESJ: ["name:山田"]}
    _StubAuthorRepo.special_esj_targets = (["山田"], ["3003", "3001"])

    async def _fake_pixiv_ingest(novels, **_kw):
        assert novels == [{"id": 777}]
        return IngestOutcome(titles=["Pixiv新作"], new_titles=["Pixiv新作"], new_count=1, failed=[])

    with ExitStack() as st:
        st.enter_context(patch.object(source_actions_mod, "BookChapterIngestor", _RecordingIngestor))
        st.enter_context(patch.object(discovery_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        st.enter_context(patch.object(source_actions_mod, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        st.enter_context(patch.object(source_actions_mod, "ingest", _fake_pixiv_ingest))
        res = await discovery_uc.fetch_special_follow_novels(
            uow=discovery_uc.SqlUnitOfWork(lambda: _DummySession()),
            file_storage=None,
            image_downloader=None,
            source_registry=reg,
            source_service=svc,
        )
    assert res.summary == "特别关注: 新增 3 本小说"
    assert res.new_novel_titles == ["Pixiv新作", "ESJ新作", "追更章"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["3001", "3002", "3003"]


def test_book_outcome_accumulator_merges_batch_outcome_and_failures():
    acc = BookOutcomeAccumulator()
    acc.merge_batch(
        _PersistBatchResult(
            titles=["ch1", "ch2"],
            new_titles=["ch2"],
            new_author_ids={1},
            new_count=1,
            rewritten_ids={10},
            failed_with_ids=[(11, "asset fail")],
            failed_keys=[("100/11", "asset fail")],
        )
    )
    acc.merge_outcome(
        BookIngestOutcome(
            titles=["ch3"],
            new_titles=[],
            new_author_ids={2},
            failed=[(12, "id only fail")],
            new_count=0,
            rewritten_ids={13},
            skipped_external=2,
            skipped_existing=3,
        )
    )
    acc.record_failure("200", "boom")

    assert acc.new_count == 1
    assert acc.refreshed_count == 2
    assert acc.skipped_external == 2
    assert acc.skipped_existing == 3
    assert acc.failed_ids == [11, 12]
    assert acc.failure_count == 3
    assert acc.new_author_ids == {1, 2}
    assert acc.rewritten_ids == {10, 13}

    snap = acc.to_outcome(skipped_external=9)
    assert snap.skipped_external == 9
    assert snap.skipped_existing == 3
    assert snap.new_titles == ["ch2"]
    assert snap.failed_keys == [("100/11", "asset fail"), ("200", "boom")]


@pytest.mark.asyncio
async def test_load_source_runtime_and_creds_handles_uow_sf_and_registry_fallback():
    plugin = _StubEsjPlugin()
    reg = SourceRegistry([plugin])
    svc = _DummySourceService(reg, enabled={SOURCE_ESJ})

    def _sf() -> _DummySession:
        return _DummySession()

    rt_sf, creds_sf = await load_source_runtime_and_creds(_sf, SOURCE_ESJ, source_service=svc)
    assert rt_sf.source == SOURCE_ESJ
    assert rt_sf.enabled is True
    assert creds_sf == ()

    uow = discovery_uc.SqlUnitOfWork(_sf)
    rt_uow, creds_uow = await load_source_runtime_and_creds(uow, SOURCE_ESJ, source_service=svc)
    assert rt_uow.source == SOURCE_ESJ
    assert rt_uow.enabled is True
    assert creds_uow == ()

    rt_fb, creds_fb = await load_source_runtime_and_creds(_sf, SOURCE_ESJ, source_registry=reg)
    assert rt_fb.source == SOURCE_ESJ
    assert rt_fb.enabled is True
    assert creds_fb == ()
    assert rt_fb.values == plugin.default_config()

    class _WrongPluginService(_DummySourceService):
        def require_enabled(self, source: str) -> Any:
            return object()

    with pytest.raises(ValidationError, match="ESJ 书源未注册或类型不匹配"):
        esj_uc._resolve_esj_plugin(reg, _WrongPluginService(reg))


@pytest.mark.asyncio
async def test_esj_search_skip_existing_parity_and_force_override():
    from copixiv.tasks.sources import EsjSearchArgs

    assert EsjSearchArgs(query="異世界").skip_existing is False
    assert EsjSearchArgs(query="異世界", skip_existing=True).skip_existing is True

    plugin = _StubEsjPlugin(
        tag_pages={
            ("異世界", 1): _page(1, 2, _card("s1", "A1", 200), _card("s2", "A2", 180)),
            ("異世界", 2): _page(2, 2, _card("s3", "A3", 160), _card("s4", "A4", 140)),
        }
    )
    reg = SourceRegistry([plugin])
    svc = _DummySourceService(reg)
    kw: dict[str, Any] = dict(
        query="異世界",
        category=0,
        sort=7,
        pages=2,
        expand_authors=False,
        max_books=2,
        session_factory=lambda: _DummySession(existing={"s1", "s2"}),
        file_storage=None,
        image_downloader=None,
        source_registry=reg,
        source_service=svc,
    )

    _RecordingIngestor.reset()
    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        r_skip = await esj_uc.fetch_esj_search(skip_existing=True, force=False, **kw)
    assert [c[1] for c in _RecordingIngestor.calls] == ["s3", "s4"]
    assert "跳过已入库 2 本" in r_skip.summary

    _RecordingIngestor.reset()
    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        await esj_uc.fetch_esj_search(skip_existing=True, force=True, **kw)
    assert _RecordingIngestor.calls == [(SOURCE_ESJ, "s1", True), (SOURCE_ESJ, "s2", True)]


@pytest.mark.asyncio
async def test_esj_book_update_round_robin_cursor_and_wrap_around():
    plugin = _StubEsjPlugin()
    reg = SourceRegistry([plugin])
    svc = _DummySourceService(reg)
    library = [(10, "b1"), (20, "b2"), (30, "b3"), (40, "b4")]
    settings: dict[str, str] = {"esj_book_update_cursor": "not-an-int"}
    fav_settings: dict[str, str] = {}

    kw: dict[str, Any] = dict(
        file_storage=None,
        image_downloader=None,
        source_registry=reg,
        source_service=svc,
    )

    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        # Round 1: invalid cursor falls back to 0 -> [b1, b2], cursor=20.
        _RecordingIngestor.reset({"b2": RuntimeError("transient")})
        await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=2,
            session_factory=lambda: _RoundRobinSession(library, settings=settings),
            **kw,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2"]
        assert settings["esj_book_update_cursor"] == "20"

        # Round 2: starts after 20 -> [b3, b4], cursor=40.
        _RecordingIngestor.reset()
        await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=2,
            session_factory=lambda: _RoundRobinSession(library, settings=settings),
            **kw,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b3", "b4"]
        assert settings["esj_book_update_cursor"] == "40"

        # Round 3: wraps around past 40 -> [b1, b2, b3], cursor=30.
        _RecordingIngestor.reset()
        await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=3,
            session_factory=lambda: _RoundRobinSession(library, settings=settings),
            **kw,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2", "b3"]
        assert settings["esj_book_update_cursor"] == "30"

        # Round 4: wraps around mid-batch ([b4, b1, b2]), cursor=20.
        _RecordingIngestor.reset()
        await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=3,
            session_factory=lambda: _RoundRobinSession(library, settings=settings),
            **kw,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b4", "b1", "b2"]
        assert settings["esj_book_update_cursor"] == "20"

        # Separate cursor key for only_favourites=True.
        _RecordingIngestor.reset()
        await esj_uc.update_esj_library_books(
            only_favourites=True,
            limit=2,
            session_factory=lambda: _RoundRobinSession(
                [(5, "f1"), (15, "f2"), (25, "f3")], settings=fav_settings
            ),
            **kw,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["f1", "f2"]
        assert fav_settings["esj_book_update_fav_cursor"] == "15"
        assert "esj_book_update_cursor" not in fav_settings


@pytest.mark.asyncio
async def test_esj_book_update_stops_cursor_on_challenge_or_cancel():
    plugin = _StubEsjPlugin()
    reg = SourceRegistry([plugin])
    svc = _DummySourceService(reg)
    library = [(1, "b1"), (2, "b2"), (3, "b3")]

    kw: dict[str, Any] = dict(
        only_favourites=False,
        limit=3,
        file_storage=None,
        image_downloader=None,
        source_registry=reg,
        source_service=svc,
    )

    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        # SourceChallengeError on b2 leaves cursor at b1 (series_id=1).
        settings_cf: dict[str, str] = {}
        _RecordingIngestor.reset({"b2": EsjChallengeError("CF challenge")})
        with pytest.raises(EsjChallengeError):
            await esj_uc.update_esj_library_books(
                session_factory=lambda: _RoundRobinSession(library, settings=settings_cf),
                **kw,
            )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2"]
        assert settings_cf["esj_book_update_cursor"] == "1"

        # CancelledError on b3 leaves cursor at b2 (series_id=2).
        settings_cancel: dict[str, str] = {}
        _RecordingIngestor.reset({"b3": asyncio.CancelledError()})
        with pytest.raises(asyncio.CancelledError):
            await esj_uc.update_esj_library_books(
                session_factory=lambda: _RoundRobinSession(library, settings=settings_cancel),
                **kw,
            )
        assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b2", "b3"]
        assert settings_cancel["esj_book_update_cursor"] == "2"
