"""Focused unit tests for book ingest hardening, transaction boundaries, and adapter dispatch."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from copixiv.core.exceptions import SourceChallengeError, ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.sources import (
    ExternalAuthor,
    ExternalBookOutline,
    ExternalChapter,
    ExternalChapterEntry,
    ExternalSeries,
    ParsedSourceRef,
    SourceCapability,
    SourceRuntimeConfig,
)
from copixiv.features.novels.ingest import book_chapter as book_chapter_mod
from copixiv.features.novels.ingest import book_persist as book_persist_mod
from copixiv.features.novels.ingest import source_actions as source_actions_mod
from copixiv.features.novels.ingest.book_chapter import BookChapterIngestor
from copixiv.features.novels.ingest.book_persist import (
    _ChapterAllocationPlan,
    _PreparedChapterWrite,
    persist_and_process_chapters,
)
from copixiv.features.novels.ingest.book_types import _FetchedChapterItem
from copixiv.features.novels.ingest.source_actions import (
    BookChapterIngestAdapter,
    PixivIngestAdapter,
    get_source_ingest_adapter,
)
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceRegistry
from copixiv.sources.base import BookChapterPluginMixin
from copixiv.sources.esj import EsjSourcePlugin
from copixiv.storage.file_storage import FileStorage


def _make_outline(book_key: str = "100") -> ExternalBookOutline:
    return ExternalBookOutline(
        series=ExternalSeries(source_key=book_key, title="测试书"),
        author=ExternalAuthor(source_key="uid:1", name="作者A"),
        chapter_entries=(ExternalChapterEntry(source_key=f"{book_key}/1", title="第一章", series_index=1),),
        tags=("奇幻",),
        like=10,
        view=100,
    )


def _make_chapter(
    *,
    source_key: str = "100/1",
    title: str = "第一章",
    content: str = "正文内容",
    images: dict[str, str] | None = None,
    cover_url: str | None = None,
    like: int = 10,
    view: int = 100,
) -> ExternalChapter:
    return ExternalChapter(
        source_key=source_key,
        title=title,
        content=content,
        author=ExternalAuthor(source_key="uid:1", name="作者A"),
        series_index=1,
        tags=("奇幻",),
        like=like,
        view=view,
        create_time=datetime(2026, 1, 1, tzinfo=UTC),
        images=images or {},
        cover_url=cover_url,
    )


@pytest.mark.asyncio
async def test_persist_disk_writes_outside_tx_and_unlinks_new_files_on_db_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FileStorage(str(tmp_path / "dl"))
    outline = _make_outline("100")
    item_new = _FetchedChapterItem(
        source_key="100/1",
        chapter_key="1",
        series_index=1,
        chapter=_make_chapter(title="新章节", content="新正文"),
    )
    item_existing = _FetchedChapterItem(
        source_key="100/2",
        chapter_key="2",
        series_index=2,
        chapter=_make_chapter(title="旧章节", content="覆盖正文"),
    )
    preexisting_path = Path(storage.download_dir) / "existing_2.txt"
    preexisting_path.parent.mkdir(parents=True, exist_ok=True)
    preexisting_path.write_text("原始本地内容", encoding="utf-8")

    plan = _ChapterAllocationPlan(
        series_id=7,
        series_key="100",
        series_name="测试书",
        series_sibling_paths=[],
        entries=[
            _PreparedChapterWrite(
                item=item_new,
                novel_id=101,
                author_id=1,
                author_name="作者A",
                author_source_key="uid:1",
                existing=False,
                stored_path=None,
                body_locked=False,
            ),
            _PreparedChapterWrite(
                item=item_existing,
                novel_id=102,
                author_id=1,
                author_name="作者A",
                author_source_key="uid:1",
                existing=True,
                stored_path=str(preexisting_path),
                body_locked=False,
            ),
        ],
        existing_ids_before={102},
        locked_ids=set(),
        resolved_author_ids={1},
    )

    events: list[str] = []
    in_tx = False
    save_in_tx_flags: list[bool] = []
    created_new_paths: list[Path] = []
    orig_save = storage.save_novel_text

    def _spy_save(*args: Any, **kwargs: Any) -> Path:
        events.append("save_novel_text")
        save_in_tx_flags.append(in_tx)
        out = orig_save(*args, **kwargs)
        if kwargs.get("anchor") is None:
            created_new_paths.append(out)
        return out

    monkeypatch.setattr(storage, "save_novel_text", _spy_save)

    async def _fake_run_write_tx(uow: Any, fn: Any) -> Any:
        nonlocal in_tx
        in_tx = True
        try:
            return fn(uow)
        finally:
            in_tx = False

    def _fake_prepare(*args: Any, **kwargs: Any) -> _ChapterAllocationPlan:
        events.append("phase_a")
        return plan

    def _fake_persist(*args: Any, **kwargs: Any) -> tuple[list[str], int]:
        events.append("phase_c")
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(book_persist_mod, "run_write_transaction", _fake_run_write_tx)
    monkeypatch.setattr(book_persist_mod, "_prepare_chapters_plan_tx", _fake_prepare)
    monkeypatch.setattr(book_persist_mod, "_persist_chapters_tx", _fake_persist)

    with pytest.raises(RuntimeError, match="simulated DB failure"):
        await persist_and_process_chapters(
            SimpleNamespace(),  # type: ignore[arg-type]
            file_storage=storage,
            image_downloader=None,
            source=SOURCE_ESJ,
            book_key="100",
            outline=outline,
            fetched_items=[item_new, item_existing],
            metadata_updates=[],
            force=True,
            use_body_diff=False,
        )

    assert events == ["phase_a", "save_novel_text", "save_novel_text", "phase_c"]
    assert save_in_tx_flags == [False, False]
    assert len(created_new_paths) == 1
    assert not created_new_paths[0].exists()
    assert preexisting_path.exists()


@pytest.mark.asyncio
async def test_persist_body_locked_skips_save_and_excludes_from_asset_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = FileStorage(str(tmp_path / "dl"))
    outline = _make_outline("100")
    locked_path = Path(storage.download_dir) / "locked_1.txt"
    locked_path.parent.mkdir(parents=True, exist_ok=True)
    locked_path.write_text("锁定正文哨兵", encoding="utf-8")

    item_locked = _FetchedChapterItem(
        source_key="100/1",
        chapter_key="1",
        series_index=1,
        chapter=_make_chapter(
            title="锁定章",
            content="远端新正文",
            images={"img1": "https://example.com/1.png"},
        ),
    )
    item_unlocked = _FetchedChapterItem(
        source_key="100/2",
        chapter_key="2",
        series_index=2,
        chapter=_make_chapter(
            title="未锁定章",
            content="未锁定新正文",
            images={"img2": "https://example.com/2.png"},
        ),
    )

    plan = _ChapterAllocationPlan(
        series_id=7,
        series_key="100",
        series_name="测试书",
        series_sibling_paths=[],
        entries=[
            _PreparedChapterWrite(
                item=item_locked,
                novel_id=201,
                author_id=1,
                author_name="作者A",
                author_source_key="uid:1",
                existing=True,
                stored_path=str(locked_path),
                body_locked=True,
            ),
            _PreparedChapterWrite(
                item=item_unlocked,
                novel_id=202,
                author_id=1,
                author_name="作者A",
                author_source_key="uid:1",
                existing=False,
                stored_path=None,
                body_locked=False,
            ),
        ],
        existing_ids_before={201},
        locked_ids={201},
        resolved_author_ids={1},
    )

    saved_ids: list[int] = []
    orig_save = storage.save_novel_text

    def _spy_save(novel_id: int, *args: Any, **kwargs: Any) -> Path:
        saved_ids.append(novel_id)
        return orig_save(novel_id, *args, **kwargs)

    monkeypatch.setattr(storage, "save_novel_text", _spy_save)

    captured_drafts: list[Any] = []
    captured_asset_drafts: list[Any] = []

    async def _fake_run_write_tx(uow: Any, fn: Any) -> Any:
        return fn(uow)

    def _fake_persist(*args: Any, **kwargs: Any) -> tuple[list[str], int]:
        captured_drafts.extend(kwargs["drafts"])
        return ["未锁定章"], 1

    async def _fake_settle(*args: Any, **kwargs: Any) -> None:
        captured_asset_drafts.extend(kwargs["asset_drafts"])

    monkeypatch.setattr(book_persist_mod, "run_write_transaction", _fake_run_write_tx)
    monkeypatch.setattr(book_persist_mod, "_prepare_chapters_plan_tx", lambda *a, **kw: plan)
    monkeypatch.setattr(book_persist_mod, "_persist_chapters_tx", _fake_persist)
    monkeypatch.setattr(book_persist_mod, "_settle_chapter_assets", _fake_settle)

    res = await persist_and_process_chapters(
        SimpleNamespace(),  # type: ignore[arg-type]
        file_storage=storage,
        image_downloader=object(),
        source=SOURCE_ESJ,
        book_key="100",
        outline=outline,
        fetched_items=[item_locked, item_unlocked],
        metadata_updates=[],
        force=True,
        use_body_diff=False,
    )

    assert saved_ids == [202]
    assert locked_path.read_text(encoding="utf-8") == "锁定正文哨兵"
    assert res.rewritten_ids == {202}
    locked_draft = next(d for d in captured_drafts if d.id == 201)
    assert locked_draft.rewrote_body is False
    assert locked_draft.has_epub is None
    assert locked_draft.file_missing is None
    assert [d.id for d in captured_asset_drafts] == [202]


def test_lock_book_ingest_uses_book_scoped_advisory_lock() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _FakeSession:
        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> None:
            executed.append((str(stmt), params or {}))

    book_persist_mod._lock_book_ingest(_FakeSession(), SOURCE_ESJ, "12345")
    assert len(executed) == 1
    assert "pg_advisory_xact_lock" in executed[0][0]
    assert executed[0][1] == {"key": "copixiv.book_ingest:esj:12345"}


@pytest.mark.asyncio
async def test_book_chapter_adapter_aborts_on_generic_source_challenge_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FakeIngestor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def ingest_book(self, source: str, book_key: str, **kwargs: Any) -> Any:
            calls.append(book_key)
            raise SourceChallengeError("generic WAF challenge")

    monkeypatch.setattr(source_actions_mod, "BookChapterIngestor", _FakeIngestor)

    class _FakePlugin:
        manifest = SimpleNamespace(
            display_name="DemoBook",
            has_capability=lambda cap: cap == SourceCapability.AUTHOR_FEED,
        )

        async def fetch_author_feed(self, keys: Any, runtime: Any, creds: Any) -> list[str]:
            return ["b1", "b2"]

    registry = SimpleNamespace(get=lambda source: _FakePlugin())
    adapter = BookChapterIngestAdapter("demo", source_registry=registry)  # type: ignore[arg-type]

    refs = [
        ParsedSourceRef(source="demo", kind="book", series_key="b1", normalized_ref="demo:b1"),
        ParsedSourceRef(source="demo", kind="book", series_key="b2", normalized_ref="demo:b2"),
    ]
    with pytest.raises(SourceChallengeError, match="generic WAF challenge"):
        await adapter.fetch_refs(
            refs,
            book_force=False,
            single_force=False,
            session_factory=None,
            file_storage=None,
            image_downloader=None,
        )
    assert calls == ["b1"]

    calls.clear()

    async def _fake_load(*args: Any, **kwargs: Any) -> tuple[SourceRuntimeConfig, tuple[()]]:
        return SourceRuntimeConfig.from_values("demo", True, {}), ()

    async def _fake_read_tx(uow: Any, fn: Any) -> tuple[list[str], list[str]]:
        return ["AuthorA"], []

    monkeypatch.setattr(source_actions_mod, "load_source_runtime_and_creds", _fake_load)
    monkeypatch.setattr(source_actions_mod, "read_transaction", _fake_read_tx)

    with pytest.raises(SourceChallengeError, match="generic WAF challenge"):
        await adapter.fetch_special_follow(
            [],
            uow=SimpleNamespace(session_factory=None),  # type: ignore[arg-type]
            file_storage=None,
            image_downloader=None,
        )
    assert calls == ["b1"]


def test_get_source_ingest_adapter_rejects_local_and_unknown_sources() -> None:
    registry = SourceRegistry([PixivSourcePlugin(), LocalSourcePlugin(), EsjSourcePlugin()])

    assert isinstance(
        get_source_ingest_adapter(SOURCE_PIXIV, source_registry=registry),
        PixivIngestAdapter,
    )
    assert isinstance(
        get_source_ingest_adapter(SOURCE_ESJ, source_registry=registry),
        BookChapterIngestAdapter,
    )
    with pytest.raises(ValidationError, match="不支持抓取或同步操作"):
        get_source_ingest_adapter(SOURCE_LOCAL, source_registry=registry)
    with pytest.raises(ValidationError, match="不支持抓取或同步操作"):
        get_source_ingest_adapter("unknown_source", source_registry=registry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body_locked", "images", "expect_save", "expect_settle"),
    [
        (False, {"i1": "https://example.com/1.png"}, True, True),
        (True, {"i1": "https://example.com/1.png"}, False, False),
        (False, {}, True, False),
    ],
)
async def test_sync_chapter_asset_settlement_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body_locked: bool,
    images: dict[str, str],
    expect_save: bool,
    expect_settle: bool,
) -> None:
    storage = FileStorage(str(tmp_path / "dl"))
    stored_path = Path(storage.download_dir) / "ch_1.txt"
    stored_path.parent.mkdir(parents=True, exist_ok=True)
    stored_path.write_text("old text", encoding="utf-8")

    chapter = _make_chapter(title="同步标题", content="新正文", images=images)

    class _FakePlugin(BookChapterPluginMixin):
        manifest = SimpleNamespace(
            display_name="ESJZone",
            has_capability=lambda cap: cap == SourceCapability.SYNC_NOVEL,
        )

        async def fetch_book_outline(
            self, series_key: str, runtime: Any, credentials: Any
        ) -> ExternalBookOutline:
            return _make_outline(series_key)

        async def fetch_chapter(
            self,
            book_key: str,
            chapter_key: str,
            runtime: Any,
            credentials: Any,
            *,
            password: str | None = None,
        ) -> ExternalChapter:
            return chapter

        async def fetch_novel_for_sync(
            self, source_key: str, path: str | None, runtime: Any, creds: Any
        ) -> ExternalChapter:
            return chapter

        def default_config(self) -> dict[str, Any]:
            return {}

    registry = SimpleNamespace(get=lambda source: _FakePlugin())
    ingestor = BookChapterIngestor(
        session_factory=None,
        file_storage=storage,
        image_downloader=object(),
        source_registry=registry,  # type: ignore[arg-type]
    )

    save_calls: list[int] = []
    orig_save = storage.save_novel_text

    def _spy_save(novel_id: int, *args: Any, **kwargs: Any) -> Path:
        save_calls.append(novel_id)
        return orig_save(novel_id, *args, **kwargs)

    monkeypatch.setattr(storage, "save_novel_text", _spy_save)

    read_calls = 0

    async def _fake_read_tx(uow: Any, fn: Any) -> Any:
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            return (
                SOURCE_ESJ,
                "100/1",
                str(stored_path),
                7,
                "测试书",
                1,
                [str(stored_path)],
                body_locked,
            )
        return SimpleNamespace(id=55, source=SOURCE_ESJ, source_key="100/1")

    persisted_meta = {
        "title": "同步标题",
        "author_id": 1,
        "author_name": "作者A",
        "author_source_key": "uid:1",
        "series_id": 7,
        "series_name": "测试书",
        "series_source_key": "100",
        "series_index": 1,
        "create_time": datetime(2026, 1, 1, tzinfo=UTC),
        "has_epub": False,
        "tags": ["奇幻"],
        "path": str(stored_path),
    }

    async def _fake_write_tx(uow: Any, fn: Any) -> Any:
        return (body_locked, persisted_meta)

    async def _fake_load(*args: Any, **kwargs: Any) -> tuple[SourceRuntimeConfig, tuple[()]]:
        return SourceRuntimeConfig.from_values(SOURCE_ESJ, True, {}), ()

    settle_mock = AsyncMock()
    monkeypatch.setattr(book_chapter_mod, "read_transaction", _fake_read_tx)
    monkeypatch.setattr(book_chapter_mod, "run_write_transaction", _fake_write_tx)
    monkeypatch.setattr(book_chapter_mod, "load_source_runtime_and_creds", _fake_load)
    monkeypatch.setattr(book_chapter_mod, "_settle_chapter_assets", settle_mock)

    await ingestor.sync_chapter(55, uow=SimpleNamespace())  # type: ignore[arg-type]

    assert (len(save_calls) == 1) is expect_save
    assert settle_mock.called is expect_settle
    if expect_settle:
        draft = settle_mock.call_args.kwargs["asset_drafts"][0]
        assert draft.rewrote_body is True
        assert draft.id == 55
        assert draft.source_key == "100/1"
