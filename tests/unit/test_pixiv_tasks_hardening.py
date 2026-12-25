"""Unit tests for Pixiv crawl task hardening, validation, progress, and fan-out errors."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError as PydanticValidationError

from copixiv.core.models import TaskResult
from copixiv.features.novels.ingest.pipeline import IngestOutcome
from copixiv.features.novels.ingest.source_actions import PixivIngestAdapter
from copixiv.features.novels.use_cases import discovery as discovery_uc
from copixiv.sources.pixiv import PixivSourcePlugin
from copixiv.tasks import novels as novel_tasks
from copixiv.tasks.novels import (
    AuthorFetchArgs,
    NovelFollowArgs,
    NovelRankingArgs,
    NovelSearchArgs,
)
from copixiv.tasks.registry import get_spec


class _FakePixivClient:
    def __init__(self) -> None:
        self.follow_added: list[int] = []
        self.novel_follow_resp: dict[str, Any] = {"novels": []}
        self.user_novels_resp: dict[str, Any] = {"novels": [], "user": {"name": "作者甲"}}
        self.ranking_resps: list[dict[str, Any]] = []
        self.search_resps: list[dict[str, Any]] = []

    @asynccontextmanager
    async def account_rule(self, **_: Any):
        yield

    async def novel_follow(self, **_: Any) -> dict[str, Any]:
        return self.novel_follow_resp

    async def user_follow_add(self, author_id: int) -> None:
        self.follow_added.append(author_id)

    async def user_novels(self, author_id: int, fetch_all: bool = True) -> dict[str, Any]:
        del author_id, fetch_all
        return self.user_novels_resp

    async def novel_ranking(self, **_: Any) -> dict[str, Any]:
        if self.ranking_resps:
            return self.ranking_resps.pop(0)
        return {"novels": []}

    async def search_novel(self, *_: Any, **__: Any) -> dict[str, Any]:
        if self.search_resps:
            return self.search_resps.pop(0)
        return {"novels": []}


def _make_cn_novel(novel_id: int, user_id: int, title: str = "测试中文小说") -> dict[str, Any]:
    return {
        "id": novel_id,
        "title": title,
        "caption": "这是一篇中文简介",
        "text_length": 1000,
        "tags": [{"name": "中文"}],
        "user": {"id": user_id, "name": f"作者{user_id}"},
    }


def _make_uow() -> SimpleNamespace:
    return SimpleNamespace(session=object(), session_factory=MagicMock())


class TestLaneAssignments:
    def test_pixiv_crawl_tasks_use_pixiv_lane(self) -> None:
        for name in ("novel_follow", "author_fetch", "novel_ranking", "novel_search"):
            spec = get_spec(name)
            assert spec is not None
            assert spec.lane == "pixiv"

    def test_cross_source_and_delete_tasks_stay_on_fetch_lane(self) -> None:
        for name in ("author_special_follow", "failed_retry", "author_delete"):
            spec = get_spec(name)
            assert spec is not None
            assert spec.lane == "fetch"


class TestArgValidation:
    def test_novel_follow_days_bounds(self) -> None:
        assert NovelFollowArgs().days == 3
        assert NovelFollowArgs(days=1).days == 1
        assert NovelFollowArgs(days=365).days == 365
        for bad in (0, -1, 366):
            with pytest.raises(PydanticValidationError):
                NovelFollowArgs(days=bad)

    def test_author_fetch_auto_follow_default_and_override(self) -> None:
        assert AuthorFetchArgs(author_id=42).auto_follow is True
        assert AuthorFetchArgs(author_id=42, auto_follow=False).auto_follow is False
        with pytest.raises(PydanticValidationError):
            AuthorFetchArgs(author_id=0)

    @pytest.mark.parametrize(
        "mode",
        [
            "day_r18",
            "week_r18",
            "day_male_r18",
            "day_female_r18",
            "day",
            "week",
            "month",
            "day_male",
            "day_female",
        ],
    )
    def test_novel_ranking_allowed_modes(self, mode: str) -> None:
        assert NovelRankingArgs(mode=mode).mode == mode  # type: ignore[arg-type]

    def test_novel_ranking_invalid_mode_and_days_bounds(self) -> None:
        with pytest.raises(PydanticValidationError):
            NovelRankingArgs(mode="invalid_mode")  # type: ignore[arg-type]
        for bad in (0, -3, 366):
            with pytest.raises(PydanticValidationError):
                NovelRankingArgs(days=bad)

    def test_novel_search_bounds(self) -> None:
        args = NovelSearchArgs()
        assert args.keyword == "R-18"
        assert args.months == 1
        assert args.minlike == 500
        assert NovelSearchArgs(minlike=0).minlike == 0

        with pytest.raises(PydanticValidationError):
            NovelSearchArgs(keyword="")
        for bad_months in (0, -1, 61):
            with pytest.raises(PydanticValidationError):
                NovelSearchArgs(months=bad_months)
        with pytest.raises(PydanticValidationError):
            NovelSearchArgs(minlike=-1)


class TestTaskAdapterWiring:
    @pytest.mark.asyncio
    async def test_handlers_wire_progress_and_auto_follow(self) -> None:
        progress_cb = AsyncMock()
        ctx = SimpleNamespace(
            session_factory=MagicMock(),
            source_registry=None,
            source_service=None,
            file_storage=object(),
            image_downloader=object(),
            report_progress=progress_cb,
            require_uow=lambda: _make_uow(),
            child_uow=lambda: _make_uow(),
        )
        fake_client = _FakePixivClient()
        res = TaskResult(summary="ok")

        with (
            patch.object(novel_tasks, "resolve_pixiv_client", return_value=fake_client),
            patch.object(novel_tasks, "fetch_follow_feed", AsyncMock(return_value=res)) as m_follow,
            patch.object(novel_tasks, "fetch_author_novels", AsyncMock(return_value=res)) as m_author,
            patch.object(novel_tasks, "fetch_ranking_novels", AsyncMock(return_value=res)) as m_rank,
            patch.object(novel_tasks, "fetch_search_novels", AsyncMock(return_value=res)) as m_search,
        ):
            await novel_tasks.novel_follow(NovelFollowArgs(days=2), ctx)  # type: ignore[arg-type]
            await novel_tasks.author_fetch(
                AuthorFetchArgs(author_id=123, auto_follow=False),
                ctx,  # type: ignore[arg-type]
            )
            await novel_tasks.novel_ranking(NovelRankingArgs(mode="week_r18", days=2), ctx)  # type: ignore[arg-type]
            await novel_tasks.novel_search(NovelSearchArgs(keyword="百合", months=1), ctx)  # type: ignore[arg-type]

        assert m_follow.await_args.kwargs["on_progress"] is progress_cb
        assert m_author.await_args.kwargs["on_progress"] is progress_cb
        assert m_author.await_args.kwargs["auto_follow"] is False
        assert m_rank.await_args.kwargs["on_progress"] is progress_cb
        assert m_search.await_args.kwargs["on_progress"] is progress_cb


class TestDiscoveryProgressAndAutoFollow:
    @pytest.mark.asyncio
    async def test_fetch_follow_feed_reports_progress(self) -> None:
        client = _FakePixivClient()
        client.novel_follow_resp = {"novels": [_make_cn_novel(1, 100), _make_cn_novel(2, 101)]}
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        out = IngestOutcome(titles=["t1", "t2"], new_titles=["t1", "t2"], new_count=2)
        with patch.object(discovery_uc, "ingest", AsyncMock(return_value=out)):
            res = await discovery_uc.fetch_follow_feed(
                days=5,
                session_factory=MagicMock(),
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                on_progress=_progress,
            )

        assert res.new_novel_titles == ["t1", "t2"]
        assert len(messages) == 2
        assert "5" in messages[0]
        assert "2" in messages[1]

    @pytest.mark.asyncio
    async def test_fetch_author_novels_respects_auto_follow_false_and_reports_progress(self) -> None:
        client = _FakePixivClient()
        client.user_novels_resp = {
            "novels": [_make_cn_novel(10, 999)],
            "user": {"name": "新作者"},
        }
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        out = IngestOutcome(titles=["t10"], new_titles=["t10"], new_count=1)
        with (
            patch.object(discovery_uc, "read_transaction", AsyncMock(return_value=(False, None))),
            patch.object(discovery_uc, "run_write_transaction", AsyncMock()),
            patch.object(discovery_uc, "ingest", AsyncMock(return_value=out)),
        ):
            await discovery_uc.fetch_author_novels(
                "999",
                auto_follow=False,
                uow=_make_uow(),  # type: ignore[arg-type]
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                on_progress=_progress,
            )

        assert client.follow_added == []
        assert len(messages) == 2
        assert "999" in messages[0]
        assert "1" in messages[1]

    @pytest.mark.asyncio
    async def test_fetch_author_novels_auto_follow_true_calls_follow_add(self) -> None:
        client = _FakePixivClient()
        client.user_novels_resp = {"novels": [], "user": {"name": "新作者"}}
        with (
            patch.object(discovery_uc, "read_transaction", AsyncMock(return_value=(False, None))),
            patch.object(discovery_uc, "run_write_transaction", AsyncMock()),
            patch.object(discovery_uc, "ingest", AsyncMock(return_value=IngestOutcome())),
        ):
            await discovery_uc.fetch_author_novels(
                "888",
                auto_follow=True,
                uow=_make_uow(),  # type: ignore[arg-type]
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
            )

        assert client.follow_added == [888]


class TestFanOutFailureAndProgress:
    @pytest.mark.asyncio
    async def test_fan_out_re_raises_cancelled_error(self) -> None:
        client = _FakePixivClient()

        async def _cancel(*_: Any, **__: Any) -> TaskResult:
            raise asyncio.CancelledError()

        with (
            patch.object(discovery_uc, "fetch_author_novels", side_effect=_cancel),
            pytest.raises(asyncio.CancelledError),
        ):
            await discovery_uc.fan_out_author_fetch(
                [_make_cn_novel(1, 100)],
                force=False,
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                child_uow_factory=_make_uow,  # type: ignore[arg-type]
            )

    @pytest.mark.asyncio
    async def test_ranking_partial_author_failure_reports_count_and_progress(self) -> None:
        client = _FakePixivClient()
        client.ranking_resps = [
            {"novels": [_make_cn_novel(1, 101), _make_cn_novel(2, 102)]},
            {"novels": []},
        ]
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        async def _fetch_author(akey: str, **_: Any) -> TaskResult:
            if akey == "101":
                raise RuntimeError("boom")
            return TaskResult(summary="ok", new_novel_titles=["好书"])

        with patch.object(discovery_uc, "fetch_author_novels", side_effect=_fetch_author):
            res = await discovery_uc.fetch_ranking_novels(
                mode="day_r18",
                days=2,
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                child_uow_factory=_make_uow,  # type: ignore[arg-type]
                on_progress=_progress,
            )

        assert res.new_novel_titles == ["好书"]
        assert "失败作者 1 位" in res.summary
        assert "排行榜 (day_r18)：第 1/2 天…" in messages
        assert "排行榜 (day_r18)：第 2/2 天…" in messages
        assert any("作者抓取进度" in m for m in messages)

    @pytest.mark.asyncio
    async def test_ranking_all_authors_failed_raises_runtime_error(self) -> None:
        client = _FakePixivClient()
        client.ranking_resps = [{"novels": [_make_cn_novel(1, 201), _make_cn_novel(2, 202)]}]

        with (
            patch.object(discovery_uc, "fetch_author_novels", AsyncMock(side_effect=RuntimeError("down"))),
            pytest.raises(RuntimeError, match="排行榜 \\(day_r18\\): 全部 2 位作者抓取失败"),
        ):
            await discovery_uc.fetch_ranking_novels(
                mode="day_r18",
                days=1,
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                child_uow_factory=_make_uow,  # type: ignore[arg-type]
            )

    @pytest.mark.asyncio
    async def test_search_reports_segment_progress_and_all_failed_raises(self) -> None:
        client = _FakePixivClient()
        client.search_resps = [{"novels": [_make_cn_novel(1, 301)]}]
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        with (
            patch.object(discovery_uc, "fetch_author_novels", AsyncMock(side_effect=RuntimeError("err"))),
            pytest.raises(RuntimeError, match="搜索 \\(R-18\\): 全部 1 位作者抓取失败"),
        ):
            await discovery_uc.fetch_search_novels(
                keyword="R-18",
                months=1,
                minlike=500,
                client=client,  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                child_uow_factory=_make_uow,  # type: ignore[arg-type]
                on_progress=_progress,
            )

        assert any(m.startswith("搜索 (R-18)：第 1/1 段 (") for m in messages)
        assert any("作者抓取进度" in m for m in messages)


class TestPixivSpecialFollowProgress:
    @pytest.mark.asyncio
    async def test_reports_checking_and_ingesting_progress(self) -> None:
        plugin = PixivSourcePlugin(client=_FakePixivClient())  # type: ignore[arg-type]
        feed_items = [_make_cn_novel(1, 10), _make_cn_novel(2, 20)]
        plugin.fetch_author_feed = AsyncMock(return_value=feed_items)  # type: ignore[method-assign]
        adapter = PixivIngestAdapter(plugin)
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        out = IngestOutcome(titles=["a", "b"], new_titles=["a", "b"], new_count=2)
        with (
            patch(
                "copixiv.features.novels.ingest.source_actions.load_source_runtime_and_creds",
                AsyncMock(return_value=(object(), {})),
            ),
            patch(
                "copixiv.features.novels.ingest.source_actions.ingest",
                AsyncMock(return_value=out),
            ),
        ):
            result = await adapter.fetch_special_follow(
                ["10", "20", "30"],
                uow=_make_uow(),  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                on_progress=_progress,
            )

        assert result.new_count == 2
        assert messages == [
            "特别关注 (Pixiv)：正在检查 3 位作者…",
            "特别关注 (Pixiv)：正在入库 2 篇作品…",
        ]

    @pytest.mark.asyncio
    async def test_empty_feed_only_reports_checking(self) -> None:
        plugin = PixivSourcePlugin(client=_FakePixivClient())  # type: ignore[arg-type]
        plugin.fetch_author_feed = AsyncMock(return_value=[])  # type: ignore[method-assign]
        adapter = PixivIngestAdapter(plugin)
        messages: list[str] = []

        async def _progress(msg: str) -> None:
            messages.append(msg)

        with patch(
            "copixiv.features.novels.ingest.source_actions.load_source_runtime_and_creds",
            AsyncMock(return_value=(object(), {})),
        ):
            result = await adapter.fetch_special_follow(
                ["10"],
                uow=_make_uow(),  # type: ignore[arg-type]
                file_storage=object(),
                image_downloader=object(),
                on_progress=_progress,
            )

        assert result.new_count == 0
        assert messages == ["特别关注 (Pixiv)：正在检查 1 位作者…"]
