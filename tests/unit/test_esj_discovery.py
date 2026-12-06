"""Layer 1 unit tests: ESJZone discovery, author expansion, and cross-source special follow."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

import pytest

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_PIXIV
from copixiv.core.sources import SourceCapability, SourceCredentialRecord, SourceManifest, SourceRuntimeConfig
from copixiv.features.novels.ingest import BookIngestOutcome, IngestOutcome
from copixiv.features.novels.use_cases import discovery as discovery_uc
from copixiv.features.novels.use_cases import esj_discovery as esj_uc
from copixiv.sources.esj.client import EsjChallengeError
from copixiv.sources.esj.parser import EsjBookCard, EsjBookListPage
from copixiv.sources.esj.plugin import EsjSourcePlugin
from copixiv.sources.registry import SourceRegistry


class _FakeScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _FakeExecuteResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._items)

    def all(self) -> list[Any]:
        return list(self._items)


class _DummySession:
    def __init__(self, scalar_rows: list[Any] | None = None) -> None:
        self._scalar_rows = scalar_rows or []
        self.last_stmt: Any = None

    def execute(self, stmt: Any) -> _FakeExecuteResult:
        self.last_stmt = stmt
        return _FakeExecuteResult(self._scalar_rows)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _DummySourceService:
    def __init__(self, registry: SourceRegistry, enabled: set[str] | None = None) -> None:
        self.registry = registry
        self.enabled = enabled if enabled is not None else {SOURCE_ESJ, SOURCE_PIXIV}

    def is_enabled(self, source: str) -> bool:
        return source in self.enabled

    def require_enabled(self, source: str) -> Any:
        if not self.is_enabled(source):
            raise ValidationError(f"书源 {source} 已禁用")
        plugin = self.registry.get(source)
        assert plugin is not None
        return plugin

    def get_runtime_config(self, source: str, session: Any = None) -> SourceRuntimeConfig:
        del session
        return SourceRuntimeConfig(source=source, enabled=self.is_enabled(source))

    def get_credentials(self, source: str, session: Any = None) -> Sequence[SourceCredentialRecord]:
        del source, session
        return ()


class _StubEsjPlugin(EsjSourcePlugin):
    def __init__(
        self,
        *,
        list_pages: dict[int, EsjBookListPage] | None = None,
        tag_pages: dict[tuple[str, int], EsjBookListPage] | None = None,
        author_books: dict[str, list[EsjBookCard]] | None = None,
        feed_book_ids: list[str] | None = None,
        challenge_on_book_list: bool = False,
    ) -> None:
        super().__init__(default_request_interval=0.0)
        self.list_pages = list_pages or {}
        self.tag_pages = tag_pages or {}
        self.author_books = author_books or {}
        self.feed_book_ids = feed_book_ids or []
        self.challenge_on_book_list = challenge_on_book_list
        self.list_calls: list[tuple[int, int, int]] = []
        self.tag_calls: list[tuple[str, int, int, int]] = []
        self.author_calls: list[str] = []

    async def fetch_book_list(
        self,
        *,
        category: int = 2,
        sort: int = 7,
        page: int = 1,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> EsjBookListPage:
        del runtime, credentials
        if self.challenge_on_book_list:
            raise EsjChallengeError("CF challenge")
        self.list_calls.append((category, sort, page))
        return self.list_pages.get(page, EsjBookListPage(items=(), page=page, total_pages=1))

    async def fetch_tag_books(
        self,
        query: str,
        *,
        category: int = 0,
        sort: int = 7,
        page: int = 1,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> EsjBookListPage:
        del runtime, credentials
        self.tag_calls.append((query, category, sort, page))
        return self.tag_pages.get((query, page), EsjBookListPage(items=(), page=page, total_pages=1))

    async def fetch_author_books(
        self,
        author_name: str,
        *,
        category: int = 0,
        sort: int = 1,
        max_pages: int = 5,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> list[EsjBookCard]:
        del category, sort, max_pages, runtime, credentials
        self.author_calls.append(author_name)
        return list(self.author_books.get(author_name, ()))

    async def fetch_author_feed(
        self,
        author_source_keys: Sequence[str],
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> list[str]:
        del author_source_keys, runtime, credentials
        return list(self.feed_book_ids)


class _RecordingIngestor:
    calls: list[tuple[str, str, bool]] = []
    outcomes: dict[str, BookIngestOutcome | Exception] = {}

    def __init__(self, **kwargs: Any) -> None:
        del kwargs

    @classmethod
    def reset(cls, outcomes: dict[str, BookIngestOutcome | Exception] | None = None) -> None:
        cls.calls = []
        cls.outcomes = dict(outcomes or {})

    async def ingest_book(
        self,
        source: str,
        book_key: str,
        *,
        force: bool = False,
        batch_size: int = 25,
        on_progress: Any = None,
    ) -> BookIngestOutcome:
        del batch_size, on_progress
        self.calls.append((source, book_key, force))
        res = self.outcomes.get(book_key)
        if isinstance(res, Exception):
            raise res
        if res is not None:
            return res
        return BookIngestOutcome(
            titles=[f"Book {book_key}"],
            new_titles=[f"Book {book_key}"],
            new_count=1,
        )


class _StubAuthorRepo:
    cooldown_authors: set[str] = set()
    rows_by_id: dict[int, dict[str, Any]] = {}
    touched: list[tuple[str, str]] = []
    special_by_source: dict[str, list[str]] = {}
    special_esj_targets: tuple[list[str], list[str]] = ([], [])

    def __init__(self, session: Any) -> None:
        del session

    @classmethod
    def reset(cls) -> None:
        cls.cooldown_authors = set()
        cls.rows_by_id = {}
        cls.touched = []
        cls.special_by_source = {}
        cls.special_esj_targets = ([], [])

    def find_updated_names_within(
        self,
        source: str,
        author_names: Sequence[str],
        cooldown_hours: int,
    ) -> set[str]:
        del source, cooldown_hours
        cooldown_lower = {name.strip().lower() for name in self.cooldown_authors}
        return {cleaned for raw in author_names if (cleaned := raw.strip().lower()) in cooldown_lower}

    def was_any_updated_within(self, source: str, author_name: str, cooldown_hours: int) -> bool:
        return bool(self.find_updated_names_within(source, (author_name,), cooldown_hours))

    def touch_last_update_by_source_name(self, source: str, author_name: str) -> None:
        self.touched.append((source, author_name))

    def get_by_id(self, author_id: int) -> dict[str, Any] | None:
        return self.rows_by_id.get(author_id)

    def get_special_follow_authors_by_source(self) -> dict[str, list[str]]:
        return dict(self.special_by_source)

    def get_special_follow_esj_targets(self) -> tuple[list[str], list[str]]:
        return self.special_esj_targets


@pytest.mark.asyncio
async def test_esj_ranking_filters_early_stops_and_expands_authors():
    plugin = _StubEsjPlugin(
        list_pages={
            1: EsjBookListPage(
                page=1,
                total_pages=3,
                items=(
                    EsjBookCard(
                        "b1", "好作品A", author_name="作者甲", likes=250, word_count=50_000, is_r18=True
                    ),
                    EsjBookCard(
                        "b2", "冷卻作者作品", author_name="作者乙", likes=300, word_count=60_000, is_r18=True
                    ),
                    EsjBookCard(
                        "b3", "匿名好作品", author_name="佚名", likes=180, word_count=20_000, is_r18=True
                    ),
                    EsjBookCard(
                        "b4", "字數太少", author_name="作者丙", likes=400, word_count=100, is_r18=True
                    ),
                ),
            ),
            2: EsjBookListPage(
                page=2,
                total_pages=3,
                items=(
                    EsjBookCard(
                        "b5", "低讚作品", author_name="作者丁", likes=10, word_count=80_000, is_r18=True
                    ),
                ),
            ),
            3: EsjBookListPage(
                page=3,
                total_pages=3,
                items=(
                    EsjBookCard(
                        "b6", "不應翻到此頁", author_name="作者戊", likes=1, word_count=90_000, is_r18=True
                    ),
                ),
            ),
        },
        author_books={
            "作者甲": [
                EsjBookCard("b1", "好作品A", author_name="作者甲"),
                EsjBookCard("b1_extra", "作者甲的另一本", author_name="作者甲"),
            ]
        },
    )
    registry = SourceRegistry([plugin])
    svc = _DummySourceService(registry)
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.cooldown_authors = {"作者乙"}
    progress_msgs: list[str] = []

    async def _on_progress(msg: str) -> None:
        progress_msgs.append(msg)

    with ExitStack() as stack:
        stack.enter_context(patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor))
        stack.enter_context(patch.object(esj_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        stack.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))
        stack.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))

        res = await esj_uc.fetch_esj_ranking(
            category=2,
            sort=7,
            pages=3,
            min_like=100,
            min_words=10_000,
            r18_only=True,
            expand_authors=True,
            max_books=10,
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
            on_progress=_on_progress,
        )

    # Page 3 skipped via early-stop on sort=7 when page 2 likes fell below min_like=100.
    assert plugin.list_calls == [(2, 7, 1), (2, 7, 2)]
    # Only 作者甲 expanded (作者乙 cooled down, 佚名 not expanded as author, b4 rejected by min_words).
    assert plugin.author_calls == ["作者甲"]
    # 佚名 qualifying book b3 is still ingested alongside 作者甲's catalogue.
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b1_extra", "b3"]
    assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "作者甲")]
    assert "新增 3 本小说" in res.summary
    assert any("正在读取第 1/3 页" in m for m in progress_msgs)


@pytest.mark.asyncio
async def test_esj_search_no_expand_and_max_books_cap():
    plugin = _StubEsjPlugin(
        tag_pages={
            ("異世界", 1): EsjBookListPage(
                page=1,
                total_pages=1,
                items=(
                    EsjBookCard("s1", "書1", author_name="A1", likes=200),
                    EsjBookCard("s2", "書2", author_name="A2", likes=150),
                    EsjBookCard("s3", "書3", author_name="A3", likes=120),
                ),
            )
        }
    )
    registry = SourceRegistry([plugin])
    svc = _DummySourceService(registry)
    _RecordingIngestor.reset()

    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        res = await esj_uc.fetch_esj_search(
            query="異世界",
            category=0,
            sort=7,
            pages=2,
            min_like=100,
            expand_authors=False,
            max_books=2,
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )

    assert plugin.tag_calls == [("異世界", 0, 7, 1)]
    assert plugin.author_calls == []
    assert [c[1] for c in _RecordingIngestor.calls] == ["s1", "s2"]
    assert res.new_novel_titles == ["Book s1", "Book s2"]
    assert res.summary == "ESJ 搜索 (異世界): 新增 2 本小说"

    with pytest.raises(ValidationError):
        await esj_uc.fetch_esj_search(
            query="   ",
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )


@pytest.mark.asyncio
async def test_esj_author_books_resolves_db_id_respects_cooldown_and_forces():
    plugin = _StubEsjPlugin(
        author_books={
            "山田": [
                EsjBookCard("a1", "第一本", author_name="山田"),
                EsjBookCard("a2", "第二本", author_name="山田"),
            ]
        }
    )
    registry = SourceRegistry([plugin])
    svc = _DummySourceService(registry)
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()
    _StubAuthorRepo.rows_by_id[-42] = {
        "author_id": -42,
        "author_name": "山田",
        "source": SOURCE_ESJ,
        "source_key": "name:山田",
    }
    _StubAuthorRepo.rows_by_id[99] = {
        "author_id": 99,
        "author_name": "PixivAuthor",
        "source": SOURCE_PIXIV,
        "source_key": "99",
    }
    _StubAuthorRepo.cooldown_authors = {"山田"}

    with ExitStack() as stack:
        stack.enter_context(patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor))
        stack.enter_context(patch.object(esj_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        stack.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))
        stack.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))

        # Non-ESJ DB author is rejected.
        with pytest.raises(ValidationError, match="不属于 ESJ"):
            await esj_uc.fetch_esj_author_books(
                author="99",
                session_factory=lambda: _DummySession(),
                file_storage=None,
                image_downloader=None,
                source_registry=registry,
                source_service=svc,
            )

        # Within cooldown -> skipped cleanly.
        skipped = await esj_uc.fetch_esj_author_books(
            author="-42",
            force=False,
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )
        assert "跳过" in skipped.summary
        assert _RecordingIngestor.calls == []

        # force=True bypasses cooldown and touches author update timestamp.
        forced = await esj_uc.fetch_esj_author_books(
            author="-42",
            force=True,
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["a1", "a2"]
        assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "山田")]
        assert forced.summary == "ESJ 作者 山田: 新增 2 本小说"


@pytest.mark.asyncio
async def test_esj_book_update_checks_library_series_and_handles_challenge():
    plugin = _StubEsjPlugin(challenge_on_book_list=True)
    registry = SourceRegistry([plugin])
    svc = _DummySourceService(registry)
    _RecordingIngestor.reset(
        {
            "1001": BookIngestOutcome(titles=["新話"], new_titles=["新話"], new_count=1, skipped_existing=5),
            "1002": RuntimeError("temporary failure"),
        }
    )

    with patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor):
        empty = await esj_uc.update_esj_library_books(
            only_favourites=True,
            session_factory=lambda: _DummySession([]),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )
        assert "暂无收藏" in empty.summary

        res = await esj_uc.update_esj_library_books(
            only_favourites=False,
            limit=2,
            session_factory=lambda: _DummySession(["1001", "1002"]),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )
        assert [c[1] for c in _RecordingIngestor.calls] == ["1001", "1002"]
        assert "新增 1 本小说" in res.summary
        assert "跳过已有 5 章" in res.summary
        assert "失败 1 本" in res.summary

        # EsjChallengeError propagates rather than being swallowed into failed_count.
        with pytest.raises(EsjChallengeError):
            await esj_uc.fetch_esj_ranking(
                session_factory=lambda: _DummySession(),
                file_storage=None,
                image_downloader=None,
                source_registry=registry,
                source_service=svc,
            )


@pytest.mark.asyncio
async def test_special_follow_merges_pixiv_and_esj_authors_and_books():
    class _StubPixivPlugin:
        manifest = SourceManifest(
            source=SOURCE_PIXIV,
            display_name="Pixiv",
            capabilities=frozenset({SourceCapability.AUTHOR_FEED}),
        )

        async def fetch_author_feed(
            self, keys: Sequence[str], runtime: Any, creds: Any
        ) -> list[dict[str, Any]]:
            del runtime, creds
            assert list(keys) == ["111"]
            return [{"id": 777}]

    esj_plugin = _StubEsjPlugin(feed_book_ids=["3001", "3002"])
    registry = SourceRegistry([_StubPixivPlugin(), esj_plugin])  # type: ignore[list-item]
    svc = _DummySourceService(registry, enabled={SOURCE_PIXIV, SOURCE_ESJ})

    _RecordingIngestor.reset(
        {
            "3001": BookIngestOutcome(titles=["ESJ新作"], new_titles=["ESJ新作"], new_count=1),
            "3002": BookIngestOutcome(titles=[], new_titles=[], new_count=0, skipped_existing=4),
            "3003": BookIngestOutcome(titles=["追更章"], new_titles=["追更章"], new_count=1),
        }
    )
    _StubAuthorRepo.reset()
    _StubAuthorRepo.special_by_source = {
        SOURCE_PIXIV: ["111"],
        SOURCE_ESJ: ["name:山田"],
    }
    _StubAuthorRepo.special_esj_targets = (["山田"], ["3003", "3001"])

    async def _fake_pixiv_ingest(novels: list[Any], **kwargs: Any) -> IngestOutcome:
        del kwargs
        assert novels == [{"id": 777}]
        return IngestOutcome(titles=["Pixiv新作"], new_titles=["Pixiv新作"], new_count=1, failed=[])

    uow = discovery_uc.SqlUnitOfWork(lambda: _DummySession())
    with ExitStack() as stack:
        stack.enter_context(patch.object(discovery_uc, "BookChapterIngestor", _RecordingIngestor))
        stack.enter_context(patch.object(discovery_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        stack.enter_context(patch.object(discovery_uc, "ingest", _fake_pixiv_ingest))

        res = await discovery_uc.fetch_special_follow_novels(
            uow=uow,
            client=None,
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )

    assert res.summary == "特别关注: 新增 3 本小说"
    assert res.new_novel_titles == ["Pixiv新作", "ESJ新作", "追更章"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["3001", "3002", "3003"]


@pytest.mark.asyncio
async def test_esj_ranking_stops_expanding_authors_once_max_books_reached():
    plugin = _StubEsjPlugin(
        list_pages={
            1: EsjBookListPage(
                page=1,
                total_pages=1,
                items=(
                    EsjBookCard("b1", "Book 1", author_name="作者1", likes=500),
                    EsjBookCard("b2", "Book 2", author_name="作者2", likes=450),
                    EsjBookCard("b3", "Book 3", author_name="作者3", likes=400),
                ),
            )
        },
        author_books={
            "作者1": [
                EsjBookCard("b1", "Book 1", author_name="作者1"),
                EsjBookCard("b1b", "Book 1b", author_name="作者1"),
            ],
            "作者2": [
                EsjBookCard("b2", "Book 2", author_name="作者2"),
                EsjBookCard("b2b", "Book 2b", author_name="作者2"),
            ],
            "作者3": [
                EsjBookCard("b3", "Book 3", author_name="作者3"),
            ],
        },
    )
    registry = SourceRegistry([plugin])
    svc = _DummySourceService(registry)
    _RecordingIngestor.reset()
    _StubAuthorRepo.reset()

    with ExitStack() as stack:
        stack.enter_context(patch.object(esj_uc, "BookChapterIngestor", _RecordingIngestor))
        stack.enter_context(patch.object(esj_uc, "SQLAlchemyAuthorRepository", _StubAuthorRepo))
        stack.enter_context(patch.object(esj_uc, "resolve_author_cooldown_hours", return_value=24))

        res = await esj_uc.fetch_esj_ranking(
            category=2,
            sort=7,
            pages=1,
            min_like=100,
            expand_authors=True,
            max_books=3,
            session_factory=lambda: _DummySession(),
            file_storage=None,
            image_downloader=None,
            source_registry=registry,
            source_service=svc,
        )

    # After 作者1 (2 books) and 作者2 (2 books -> total 4 >= max_books=3), 作者3 is never fetched over HTTP.
    assert plugin.author_calls == ["作者1", "作者2"]
    assert [c[1] for c in _RecordingIngestor.calls] == ["b1", "b1b", "b2"]
    # Only 作者1 had its complete catalogue attempted; 作者2 was truncated by max_books=3 so its cooldown is not marked.
    assert _StubAuthorRepo.touched == [(SOURCE_ESJ, "作者1")]
    assert "新增 3 本小说" in res.summary
