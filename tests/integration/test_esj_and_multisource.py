"""Integration tests for ESJZone end-to-end ingest, sync, retry, search, hydration, and isolation."""

from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select
from tests.conftest import FakePixivClient
from tests.factories import (
    ESJ_LOCKED_HTML,
    make_esj_chapter_html,
    make_esj_outline_html,
    make_image_bytes,
    make_local_novel,
    make_pixiv_webview,
    make_test_app,
    seed_novels,
)

from copixiv.core.draft import build_novel
from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.naming import NovelNamingTemplate
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import MAX_RETRIES, FailedNovelRepository
from copixiv.features.novels.ingest import BookChapterIngestor, BookIngestOutcome
from copixiv.features.novels.ingest.asset_pipeline import NovelAssetPipeline
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.novels.use_cases.batch_edit_metadata import batch_edit_metadata
from copixiv.features.novels.use_cases.delete_novel import delete_novel
from copixiv.features.novels.use_cases.discovery import retry_failed_novels
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.sources.service import SourceService
from copixiv.pixiv.models import (
    NovelListResponse,
    PixivNovelInfo,
    PixivNovelRating,
    PixivSeries,
    PixivTag,
    PixivUser,
    WebviewNovel,
)
from copixiv.query_engine import sync as qe_sync
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceHttpManager, SourceRegistry
from copixiv.sources.esj import EsjSourcePlugin
from copixiv.storage.epub import state as epub_state
from copixiv.storage.epub.builder import EpubBuilder
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext, TaskExecutor, TaskHistoryRecorder
from copixiv.tasks.maintenance.series import FixSeriesIndexArgs, fix_series_index
from copixiv.tasks.novels import FailedRetryArgs, _failed_retry_timeout_sources, failed_retry
from copixiv.tasks.sources import SourceFetchArgs, source_fetch

_ESJ = "https://www.esjzone.cc"


def _make_ingestor_stack(session_factory: Any, tmp_path: Path, *, pixiv_client: Any = None):
    http_manager = SourceHttpManager()
    registry = SourceRegistry(
        [
            PixivSourcePlugin(http_manager=http_manager, client=pixiv_client),
            LocalSourcePlugin(),
            EsjSourcePlugin(http_manager=http_manager, default_request_interval=0.0),
        ]
    )
    source_service = SourceService(session_factory, registry, http_manager)
    source_service.bootstrap()
    storage = FileStorage(str(tmp_path / "download"))
    pipeline = NovelAssetPipeline(
        http_manager.get_image_downloader(SOURCE_PIXIV),
        epub_builder=EpubBuilder(),
        download_root=storage.download_dir,
        http_manager=http_manager,
        source_registry=registry,
    )
    ingestor = BookChapterIngestor(
        session_factory=session_factory,
        file_storage=storage,
        image_downloader=pipeline,
        source_registry=registry,
        source_service=source_service,
    )
    return http_manager, registry, source_service, storage, pipeline, ingestor


def _ch_resp(title: str, body: str, **kw: Any) -> httpx.Response:
    return httpx.Response(200, text=make_esj_chapter_html(title=title, paragraphs=[body], **kw))


def _fast_sleep_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(_sec: float) -> None:
        return None

    monkeypatch.setattr("copixiv.storage.image_downloader.asyncio.sleep", _noop)


def _enable_esj(client: TestClient, **cfg: Any) -> None:
    payload = {"enabled": True, "config": {"request_interval_sec": 0.0, **cfg}}
    assert client.put("/api/sources/esj/config", json=payload).status_code == 200


@pytest.mark.asyncio
async def test_book_chapter_ingestor_end_to_end_and_idempotent_refresh(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ESJ book ingest covers EPUB policy, failures, entities, tags, and force=False refresh."""
    _fast_sleep_patch(monkeypatch)
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.TagAlias(source="异世界_别名", target="異世界"))

    http_manager, _reg, source_service, storage, pipeline, ingestor = _make_ingestor_stack(
        committed_session_factory, tmp_path
    )
    source_service.update_config(uow, SOURCE_ESJ, enabled=True, config={"request_interval_sec": 0.0})

    cover_bytes = make_image_bytes("JPEG", (180, 60, 20))
    body_png = make_image_bytes("PNG", (20, 140, 220))
    outline_v1 = make_esj_outline_html(
        title="異世界冒險錄",
        author_name="原創作者甲",
        cover_path="/uploads/covers/book_100.jpg",
        tag_widgets=(("奇幻", "异世界_别名"), ("奇幻", "冒險")),
        chapters=(
            (f"{_ESJ}/forum/100/1001.html", "第一章 全圖成功", False),
            ("/forum/100/1002.html", "第二章 部分圖成功", False),
            ("/forum/100/1003.html", "第三章 全圖失敗", False),
            ("https://ncode.syosetu.com/n9999aa/", "日文生肉外鏈", True),
            ("/forum/100/1004.html", "第四章 密碼鎖定", False),
        ),
    )

    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_v1))
            mock.get(f"{_ESJ}/forum/100/1001.html").mock(
                return_value=_ch_resp("第一章 全圖成功", "第一章正文內容", image_srcs=["/assets/img/p1.png"])
            )
            mock.get(f"{_ESJ}/forum/100/1002.html").mock(
                return_value=_ch_resp(
                    "第二章 部分圖成功",
                    "第二章正文內容",
                    image_srcs=["/assets/img/p2_ok.png", "/assets/img/p2_missing.jpg"],
                )
            )
            mock.get(f"{_ESJ}/forum/100/1003.html").mock(
                return_value=_ch_resp(
                    "第三章 全圖失敗", "第三章正文內容", image_srcs=["/assets/img/p3_missing.jpg"]
                )
            )
            mock.get(f"{_ESJ}/forum/100/1004.html").mock(
                return_value=httpx.Response(200, text=ESJ_LOCKED_HTML)
            )
            mock.get(f"{_ESJ}/uploads/covers/book_100.jpg").mock(
                return_value=httpx.Response(200, content=cover_bytes)
            )
            mock.get(f"{_ESJ}/assets/img/p1.png").mock(return_value=httpx.Response(200, content=body_png))
            mock.get(f"{_ESJ}/assets/img/p2_ok.png").mock(return_value=httpx.Response(200, content=body_png))
            mock.get(f"{_ESJ}/assets/img/p2_missing.jpg").mock(return_value=httpx.Response(404))
            mock.get(f"{_ESJ}/assets/img/p3_missing.jpg").mock(return_value=httpx.Response(404))
            outcome = await ingestor.ingest_book(SOURCE_ESJ, "100", force=False)

        assert isinstance(outcome, BookIngestOutcome)
        assert (
            outcome.new_count,
            outcome.skipped_external,
            outcome.skipped_existing,
            outcome.failure_count,
        ) == (3, 1, 0, 1)
        assert outcome.failed_keys[0][0] == "100/1004"

        with committed_session_factory() as s:
            author = s.execute(select(models.Author).where(models.Author.source == SOURCE_ESJ)).scalar_one()
            series = s.execute(select(models.Series).where(models.Series.source == SOURCE_ESJ)).scalar_one()
            assert (author.source_key, author.author_name) == ("uid:77", "原創作者甲")
            assert (series.source_key, series.series_name, series.author_id) == (
                "100",
                "異世界冒險錄",
                author.author_id,
            )
            novels = {
                n.source_key: n
                for n in s.execute(select(models.Novel).where(models.Novel.source == SOURCE_ESJ)).scalars()
            }
            assert set(novels) == {"100/1001", "100/1002", "100/1003"}
            n1, n2, n3 = novels["100/1001"], novels["100/1002"], novels["100/1003"]
            assert (n1.series_index, n2.series_index, n3.series_index) == (1, 2, 3)
            assert (n1.likes, n1.views, n1.tags) == (1234, 12500, ["冒險", "奇幻", "異世界"])
            assert (n1.has_epub, n2.has_epub, n3.has_epub) == (True, True, False)

            book_dir = Path(storage.download_dir) / "esj" / f"異世界冒險錄_{series.series_id}"
            for row in (n1, n2, n3):
                assert row.path is not None
                p = Path(row.path)
                assert p.parent == book_dir
                assert p.name == f"{row.series_index:04d}_{row.title}_{row.id}.txt"
            assert epub_state.inspect_epub(Path(n1.path).with_suffix(".epub")) == (True, True)
            assert epub_state.inspect_epub(Path(n2.path).with_suffix(".epub")) == (True, True)
            assert not Path(n3.path).with_suffix(".epub").exists()
            with zipfile.ZipFile(Path(n2.path).with_suffix(".epub")) as zf:
                assert {"EPUB/cover.jpg", "EPUB/images/1.jpg"} <= set(zf.namelist())
                xhtml = zf.read("EPUB/content.xhtml").decode("utf-8")
                assert "illust-missing" in xhtml
                assert "[uploadedimage:" not in xhtml
            assert not list(book_dir.glob("*_c_cover.*"))
            assert not list(book_dir.glob("*_u_*"))

            failures = s.execute(select(models.FailedNovel)).scalars().all()
            assert len(failures) == 1
            assert failures[0].source_key == "100/1004"
            assert failures[0].extra == {"book_id": "100", "chapter_id": "1004", "series_index": 5}
            n1_path, n1_id, n2_id, n3_id = Path(n1.path), int(n1.id), int(n2.id), int(n3.id)

        sentinel_body = n1_path.read_text(encoding="utf-8") + "\n[本地哨兵文本]"
        n1_path.write_text(sentinel_body, encoding="utf-8")
        with uow.begin():
            row_n1 = uow.session.get(models.Novel, n1_id)
            assert row_n1 is not None
            row_n1.tags = sorted([*row_n1.tags, "手動標籤"])
            engine_delta.record_novel_upserts(uow.session, [n1_id])

        outline_v2 = make_esj_outline_html(
            title="異世界冒險錄",
            author_name="原創作者甲",
            cover_path="/uploads/covers/book_100.jpg",
            views="99,999",
            likes="8,888",
            tag_widgets=(("奇幻", "熱血"),),
            chapters=(
                (f"{_ESJ}/forum/100/1001.html", "第一章 全圖成功", False),
                ("https://ncode.syosetu.com/n9999aa/", "日文生肉外鏈", True),
                ("/forum/100/1003.html", "第三章 全圖失敗", False),
                ("/forum/100/1002.html", "第二章 部分圖成功", False),
                ("/forum/100/1004.html", "第四章 密碼鎖定", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_v2))
            mock.get(f"{_ESJ}/forum/100/1004.html").mock(
                return_value=httpx.Response(200, text=ESJ_LOCKED_HTML)
            )
            outcome2 = await ingestor.ingest_book(SOURCE_ESJ, "100", force=False)

        assert (
            outcome2.new_count,
            outcome2.skipped_existing,
            outcome2.skipped_external,
            outcome2.failure_count,
        ) == (0, 3, 1, 1)
        assert n1_path.read_text(encoding="utf-8") == sentinel_body
        with committed_session_factory() as s:
            u1, u2, u3 = (s.get(models.Novel, nid) for nid in (n1_id, n2_id, n3_id))
            assert u1 is not None
            assert u2 is not None
            assert u3 is not None
            assert (u1.series_index, u3.series_index, u2.series_index) == (1, 3, 4)
            assert (u1.likes, u1.views, u2.likes, u3.likes) == (8888, 99999, 8888, 8888)
            assert (u1.has_epub, u2.has_epub, u3.has_epub) == (True, True, False)
            assert set(u1.tags) == {"冒險", "奇幻", "手動標籤", "熱血", "異世界"}
            assert set(u2.tags) == {"冒險", "奇幻", "熱血", "異世界"}
    finally:
        await pipeline.aclose()
        await http_manager.aclose()


def test_esj_single_chapter_sync_and_retry_failed_novels(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Single-chapter sync preserves path/has_epub; retry_failed_novels unlocks password chapter."""
    _fast_sleep_patch(monkeypatch)
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        _enable_esj(client)
        ingestor = BookChapterIngestor(
            session_factory=app.state.session_factory,
            file_storage=app.state.file_storage,
            image_downloader=app.state.image_downloader,
            source_registry=app.state.source_registry,
            source_service=app.state.source_service,
        )
        outline_v1 = make_esj_outline_html(
            title="同步測試書",
            author_name="作者甲",
            views="200",
            likes="20",
            tag_widgets=(("奇幻",),),
            chapters=(
                ("/forum/100/1001.html", "第一章 初版", False),
                ("/forum/100/1004.html", "第二章 密碼章", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_v1))
            mock.get(f"{_ESJ}/forum/100/1001.html").mock(
                return_value=_ch_resp("第一章 初版", "初版正文", image_srcs=["/assets/img/c1.png"])
            )
            mock.get(f"{_ESJ}/forum/100/1004.html").mock(
                return_value=httpx.Response(200, text=ESJ_LOCKED_HTML)
            )
            mock.get(f"{_ESJ}/assets/img/c1.png").mock(
                return_value=httpx.Response(200, content=make_image_bytes())
            )
            asyncio.run(ingestor.ingest_book(SOURCE_ESJ, "100", force=False))

        with committed_session_factory() as s:
            n1 = s.execute(select(models.Novel).where(models.Novel.source_key == "100/1001")).scalar_one()
            n1_id, original_path = int(n1.id), str(n1.path)
            assert n1.has_epub is True

        outline_sync = make_esj_outline_html(
            title="同步測試書",
            author_name="作者甲",
            views="5,000",
            likes="777",
            tag_widgets=(("奇幻", "修訂版"),),
            chapters=(
                ("/forum/100/1001.html", "第一章 修訂標題", False),
                ("/forum/100/1004.html", "第二章 密碼章", False),
            ),
        )
        updated_body = "修訂後的全新章節正文，字數更長"
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_sync))
            mock.get(f"{_ESJ}/forum/100/1001.html").mock(
                return_value=_ch_resp("第一章 修訂標題", updated_body)
            )
            sync_res = client.post(f"/api/novels/{n1_id}/sync")

        assert sync_res.status_code == 200, sync_res.text
        body = sync_res.json()
        assert (body["title"], body["like"], body["view"], body["text"], body["has_epub"]) == (
            "第一章 修訂標題",
            777,
            5000,
            len(updated_body),
            True,
        )
        assert set(body["tags"]) == {"奇幻", "修訂版"}
        assert body["external_url"] == f"{_ESJ}/forum/100/1001.html"
        assert body["can_sync"] is True
        assert Path(original_path).read_text(encoding="utf-8") == updated_body

        # Remote 404 -> HTTP 404
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_sync))
            mock.get(f"{_ESJ}/forum/100/1001.html").mock(return_value=httpx.Response(404))
            assert client.post(f"/api/novels/{n1_id}/sync").status_code == 404

        failed_item = client.get("/api/failed-novels").json()["items"][0]
        failed_row_id = failed_item["id"]
        assert failed_item["source"] == SOURCE_ESJ
        assert failed_item["source_key"] == "100/1004"
        assert "novel_id" not in failed_item

        # Disabled source skips gracefully with zero HTTP calls
        assert client.put("/api/sources/esj/config", json={"enabled": False}).status_code == 200
        with respx.mock(assert_all_called=True):
            disabled_retry = asyncio.run(
                retry_failed_novels(
                    ids=[failed_row_id],
                    session_factory=committed_session_factory,
                    file_storage=app.state.file_storage,
                    image_downloader=app.state.image_downloader,
                    source_service=app.state.source_service,
                )
            )
        assert "跳过 1 条" in disabled_retry.summary
        assert disabled_retry.failed_ids == []

        # Re-enable with password and unlock
        _enable_esj(client, chapter_passwords={"100/1004": "unlock_pw"})
        assert client.post("/api/failed-novels/retry", json={"ids": [failed_row_id]}).json()["matched"] == 1
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/100.html").mock(return_value=httpx.Response(200, text=outline_sync))
            ch_route = mock.get(f"{_ESJ}/forum/100/1004.html").mock(
                side_effect=[
                    httpx.Response(200, text=ESJ_LOCKED_HTML),
                    _ch_resp("第二章 解鎖成功", "密碼解鎖後的正文內容"),
                ]
            )
            mock.post(f"{_ESJ}/forum/1004/100.html").mock(
                return_value=httpx.Response(200, text="<JinJing>tok-retry-123</JinJing>")
            )
            pw_route = mock.post(f"{_ESJ}/inc/forum_pw.php").mock(
                return_value=httpx.Response(200, text="ok", headers={"Set-Cookie": "esj_pw=ok; Path=/"})
            )
            retry_res = asyncio.run(
                retry_failed_novels(
                    ids=[failed_row_id],
                    session_factory=committed_session_factory,
                    file_storage=app.state.file_storage,
                    image_downloader=app.state.image_downloader,
                    source_service=app.state.source_service,
                )
            )
            assert ch_route.call_count == 2
            assert b"pw=unlock_pw" in pw_route.calls[0].request.content

        assert "成功 1/1" in retry_res.summary
        assert retry_res.new_novel_titles == ["第二章 解鎖成功"]
        assert client.get("/api/failed-novels").json()["total"] == 0


def test_sources_fetch_api_validation_and_source_fetch_task(committed_session_factory, tmp_path: Path):
    """``POST /api/sources/fetch`` validates refs/enablement; ``source_fetch`` handles ESJ & Pixiv."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        r = client.post("/api/sources/fetch", json={"refs": [f"{_ESJ}/detail/201.html"]})
        assert r.status_code == 400
        assert "已禁用" in r.json()["detail"]
        assert (
            client.post("/api/sources/fetch", json={"refs": ["https://unknown.example.com/1"]}).status_code
            == 400
        )
        assert client.post("/api/sources/fetch", json={"refs": ["   "]}).status_code == 400
        assert client.post("/api/sources/fetch", json={"refs": []}).status_code == 422

        _enable_esj(client)
        book_req = client.post("/api/sources/fetch", json={"refs": [f"{_ESJ}/detail/201.html"]})
        assert book_req.status_code == 200
        assert book_req.json()["source"] == SOURCE_ESJ
        with committed_session_factory() as s:
            task = s.get(models.TaskHistory, book_req.json()["task_id"])
            assert task is not None
            assert task.task_func == "source_fetch"
            assert task.arguments == {
                "source": SOURCE_ESJ,
                "refs": [f"{_ESJ}/detail/201.html"],
                "force": None,
            }

        mixed = client.post(
            "/api/sources/fetch",
            json={"refs": [f"{_ESJ}/forum/202/3001.html", "https://www.pixiv.net/novel/show.php?id=9001"]},
        )
        assert mixed.status_code == 200
        assert mixed.json()["source"] == "mixed"

        fake_pixiv = FakePixivClient()
        fake_pixiv.webview_responses[9001] = make_pixiv_webview(9001, title="Pixiv引用抓取", author_id=90001)
        fake_pixiv.user_detail_responses[90001] = {"user": {"id": 90001, "name": "Pixiv作者90001"}}
        app.state.source_registry.get(SOURCE_PIXIV).set_client(fake_pixiv)
        ctx = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            session_factory=committed_session_factory,
            file_storage=app.state.file_storage,
            image_downloader=app.state.image_downloader,
            source_registry=app.state.source_registry,
            source_service=app.state.source_service,
        )
        o201 = make_esj_outline_html(
            title="按引用抓書201",
            author_name="作者201",
            genre="日輕",
            chapters=(("/forum/201/2101.html", "書201第一章", False),),
        )
        o202 = make_esj_outline_html(
            title="按引用抓章202",
            author_name="作者202",
            chapters=(
                ("/forum/202/3001.html", "書202目標章", False),
                ("/forum/202/3002.html", "未抓章", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/201.html").mock(return_value=httpx.Response(200, text=o201))
            mock.get(f"{_ESJ}/forum/201/2101.html").mock(return_value=_ch_resp("書201第一章", "201正文"))
            mock.get(f"{_ESJ}/detail/202.html").mock(return_value=httpx.Response(200, text=o202))
            mock.get(f"{_ESJ}/forum/202/3001.html").mock(
                return_value=_ch_resp("書202目標章", "3001正文", poster_uid="2020", poster_name="作者202")
            )
            res_book = asyncio.run(source_fetch(SourceFetchArgs(refs=[f"{_ESJ}/detail/201.html"]), ctx))
            res_mix = asyncio.run(
                source_fetch(
                    SourceFetchArgs(
                        refs=[f"{_ESJ}/forum/202/3001.html", "https://www.pixiv.net/novel/show.php?id=9001"]
                    ),
                    ctx,
                )
            )
        assert "新增 1 本小说" in res_book.summary
        assert set(res_mix.new_novel_titles) == {"Pixiv引用抓取", "書202目標章"}

        # Smart-force (force=None): book ref skips existing chapter while chapter ref force-updates
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/201.html").mock(return_value=httpx.Response(200, text=o201))
            mock.get(f"{_ESJ}/detail/202.html").mock(return_value=httpx.Response(200, text=o202))
            mock.get(f"{_ESJ}/forum/202/3001.html").mock(
                return_value=_ch_resp("書202目標章", "3001更新正文", poster_uid="2020", poster_name="作者202")
            )
            smart = asyncio.run(
                source_fetch(
                    SourceFetchArgs(refs=[f"{_ESJ}/detail/201.html", f"{_ESJ}/forum/202/3001.html"]), ctx
                )
            )
        assert "跳过已有 1 章" in smart.summary
        assert "更新 1 本" in smart.summary
        with committed_session_factory() as s:
            n202 = s.execute(select(models.Novel).where(models.Novel.source_key == "202/3001")).scalar_one()
            assert "3001更新正文" in Path(n202.path).read_text(encoding="utf-8")


def test_cross_source_novel_hydration_and_dynamic_esj_base_url(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Switching ESJ ``base_url`` or disabling ESJ updates hydration without engine rebuild."""
    dl = tmp_path / "download"
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        resolver = EntityResolver(uow.session)
        esj_aid = resolver.resolve_author(SOURCE_ESJ, "uid:500", name="ESJ作者")
        esj_sid = resolver.resolve_series(SOURCE_ESJ, "500", name="ESJ書名", author_id=esj_aid)
        esj_nid = resolver.next_novel_id()
        seed_novels(
            uow,
            [
                build_novel(
                    id=5002, title="Pixiv測試", author_id=50020, author_name="PA", download_dir=str(dl)
                )
            ],
        )
        uow.session.add_all(
            [
                models.Novel(
                    id=esj_nid,
                    title="ESJ章",
                    author_id=esj_aid,
                    series_id=esj_sid,
                    series_index=1,
                    path=str(dl / "esj" / f"ESJ_{esj_nid}.txt"),
                    source=SOURCE_ESJ,
                    source_key="500/5001",
                ),
                make_local_novel(
                    200, title="Local測試", author_id=None, path=str(dl / "local" / "L_200.txt")
                ),
            ]
        )
        uow.session.flush()
        engine_delta.record_novel_upserts(uow.session, [esj_nid, 200])

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.put("/api/sources/esj/config", json={"enabled": True}).status_code == 200

        def _check(ser_url: str, ch_url: str, esj_sync: bool) -> None:
            for rows in (
                client.get("/api/novels", params={"order_by": "id", "per_page": 20}).json()["novels"],
                client.post(
                    "/api/novels/by-ids",
                    json={"novel_ids": [5002, 200], "series_ids": [esj_sid]},
                ).json()["novels"],
            ):
                m = {i["id"]: i for i in rows}
                assert (m[esj_nid]["is_series"], m[esj_nid]["external_url"], m[esj_nid]["can_sync"]) == (
                    True,
                    ser_url,
                    esj_sync,
                )
                assert m[5002]["external_url"] == "https://www.pixiv.net/novel/show.php?id=5002"
                assert m[5002]["can_sync"] is True
                assert m[200]["external_url"] is None
                assert m[200]["can_sync"] is False
            drill = client.get(
                "/api/novels", params={"series_id": esj_sid, "order_by": "id", "order_direction": "ASC"}
            ).json()["novels"]
            assert len(drill) == 1
            assert drill[0]["external_url"] == ch_url
            assert drill[0]["can_sync"] is esj_sync

        _check(f"{_ESJ}/detail/500.html", f"{_ESJ}/forum/500/5001.html", True)

        engine_calls: list[str] = []
        eng = app.state.query_engine
        orig_swap, orig_apply = eng.swap_from_staging, eng.apply_delta
        monkeypatch.setattr(qe_sync, "build_engine_from_store", lambda *a, **kw: engine_calls.append("build"))
        monkeypatch.setattr(
            eng, "swap_from_staging", lambda *a, **kw: (engine_calls.append("swap"), orig_swap(*a, **kw))[1]
        )
        monkeypatch.setattr(
            eng, "apply_delta", lambda *a, **kw: (engine_calls.append("apply"), orig_apply(*a, **kw))[1]
        )

        assert (
            client.put(
                "/api/sources/esj/config", json={"config": {"base_url": "https://www.esjzone.one"}}
            ).status_code
            == 200
        )
        _check("https://www.esjzone.one/detail/500.html", "https://www.esjzone.one/forum/500/5001.html", True)
        assert engine_calls == []

        assert client.put("/api/sources/esj/config", json={"enabled": False}).status_code == 200
        _check(
            "https://www.esjzone.one/detail/500.html", "https://www.esjzone.one/forum/500/5001.html", False
        )
        assert client.post(f"/api/novels/{esj_nid}/sync").status_code == 400


def test_author_and_series_search_routes_and_filters(committed_session_factory, tmp_path: Path):
    """Author/series search filter by substring, exact ID, and source; legacy /{id} GET removed."""
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add_all(
            [
                models.Author(
                    author_id=10, author_name="山田太郎_ESJ", source=SOURCE_ESJ, source_key="uid:10"
                ),
                models.Author(author_id=11, author_name="無書作者", source=SOURCE_ESJ, source_key="uid:11"),
                models.Author(author_id=12, author_name="本地山田", source=SOURCE_LOCAL, source_key="12"),
                models.Author(author_id=200, author_name="山田Pixiv", source=SOURCE_PIXIV, source_key="200"),
            ]
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Series(
                    series_id=10,
                    series_name="異世界冒險_ESJ",
                    author_id=10,
                    source=SOURCE_ESJ,
                    source_key="10",
                ),
                models.Series(
                    series_id=11, series_name="空系列_ESJ", author_id=10, source=SOURCE_ESJ, source_key="11"
                ),
                models.Series(
                    series_id=300,
                    series_name="異世界冒險_Pixiv",
                    author_id=200,
                    source=SOURCE_PIXIV,
                    source_key="300",
                ),
            ]
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=1001,
                    title="E1",
                    author_id=10,
                    series_id=10,
                    series_index=1,
                    source=SOURCE_ESJ,
                    source_key="10/1001",
                ),
                models.Novel(
                    id=1002,
                    title="E2",
                    author_id=10,
                    series_id=10,
                    series_index=2,
                    source=SOURCE_ESJ,
                    source_key="10/1002",
                ),
                make_local_novel(1003, title="L1", author_id=12),
                models.Novel(
                    id=2001,
                    title="P1",
                    author_id=200,
                    series_id=300,
                    series_index=1,
                    source=SOURCE_PIXIV,
                    source_key="2001",
                ),
            ]
        )

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert [
            (a["author_id"], a["novel_count"]) for a in client.get("/api/novels/author/search").json()
        ] == [(10, 2), (12, 1), (200, 1), (11, 0)]
        assert {
            a["author_id"] for a in client.get("/api/novels/author/search", params={"q": "山田"}).json()
        } == {10, 12, 200}
        assert [
            a["author_id"]
            for a in client.get(
                "/api/novels/author/search", params={"q": "山田", "source": SOURCE_ESJ}
            ).json()
        ] == [10]
        assert client.get("/api/novels/author/search", params={"q": "200"}).json()[0]["author_id"] == 200
        assert client.get("/api/novels/author/10").status_code == 404

        assert [
            (s["series_id"], s["novel_count"]) for s in client.get("/api/novels/series/search").json()
        ] == [(10, 2), (300, 1), (11, 0)]
        assert [
            s["series_id"]
            for s in client.get(
                "/api/novels/series/search", params={"q": "異世界冒險", "source": SOURCE_PIXIV}
            ).json()
        ] == [300]
        assert client.get("/api/novels/series/search", params={"q": "10"}).json()[0]["series_id"] == 10
        assert client.get("/api/novels/series/10").status_code == 405


def test_attach_local_novels_to_esj_entities_and_pixiv_repair_isolation(
    committed_session_factory, tmp_path: Path
):
    """Local novels attach to ESJ author/series; ESJ series stay isolated from Pixiv repair."""
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add_all(
            [
                models.Author(author_id=1, author_name="ESJ名師", source=SOURCE_ESJ, source_key="uid:1"),
                models.Author(author_id=800, author_name="Pixiv作者", source=SOURCE_PIXIV, source_key="800"),
            ]
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Series(
                    series_id=1, series_name="ESJ單章", author_id=1, source=SOURCE_ESJ, source_key="101"
                ),
                models.Series(
                    series_id=2, series_name="ESJ多章", author_id=1, source=SOURCE_ESJ, source_key="102"
                ),
                models.Series(
                    series_id=900,
                    series_name="Pixiv單章",
                    author_id=800,
                    source=SOURCE_PIXIV,
                    source_key="900",
                ),
            ]
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=1,
                    title="E1",
                    author_id=1,
                    series_id=1,
                    series_index=None,
                    source=SOURCE_ESJ,
                    source_key="101/1",
                ),
                models.Novel(
                    id=2,
                    title="E2",
                    author_id=1,
                    series_id=2,
                    series_index=None,
                    source=SOURCE_ESJ,
                    source_key="102/1",
                ),
                models.Novel(
                    id=3,
                    title="E3",
                    author_id=1,
                    series_id=2,
                    series_index=None,
                    source=SOURCE_ESJ,
                    source_key="102/2",
                ),
                models.Novel(
                    id=8001,
                    title="P1",
                    author_id=800,
                    series_id=900,
                    series_index=None,
                    source=SOURCE_PIXIV,
                    source_key="8001",
                ),
                make_local_novel(10, title="L1", author_id=None),
                make_local_novel(11, title="L2", author_id=None),
                make_local_novel(12, title="L3", author_id=None),
            ]
        )

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        ok = client.patch("/api/novels/10", json={"author_id": 1, "series_id": 1, "series_index": 2})
        assert ok.status_code == 200
        assert ok.json()["author_name"] == "ESJ名師"
        assert ok.json()["series_index"] == 2
        assert client.patch("/api/novels/10", json={"author_id": 999999}).status_code == 400
        assert client.patch("/api/novels/10", json={"series_id": 999999}).status_code == 400
        assert client.patch("/api/novels/1", json={"title": "不允許"}).status_code == 400
        assert client.patch("/api/novels/1", json={"author_id": 1}).status_code == 400

        prev = client.post(
            "/api/novels/batch-metadata",
            json={"scope": {"novel_ids": [11, 12, 1, 8001]}, "author_id": 1, "series_id": 1},
        )
        assert prev.json() == {"matched": 4, "applicable": 2, "skipped": 2, "affected": 0}
        counts = asyncio.run(
            batch_edit_metadata(
                [11, 12, 1, 8001],
                uow=uow,
                author_id=1,
                series_id=1,
                apply=True,
                source_registry=app.state.source_registry,
            )
        )
        assert counts == {"matched": 4, "applicable": 2, "skipped": 2, "affected": 2}
        with pytest.raises(ValidationError, match="不存在"):
            asyncio.run(
                batch_edit_metadata(
                    [11, 12], uow=uow, author_id=999999, apply=True, source_registry=app.state.source_registry
                )
            )

    with uow.begin(read_only=True):
        srepo = SQLAlchemySeriesRepository(uow.session)
        assert srepo.single_book_series_missing_index() == [8001]
        assert srepo.series_with_empty_index() == [900]

    fake_pixiv = FakePixivClient()
    ctx = TaskContext(
        uow=uow,
        session_factory=committed_session_factory,
        source_registry=SourceRegistry([PixivSourcePlugin(client=fake_pixiv)]),  # type: ignore[arg-type]
    )
    assert "单本系列补号 1 本" in asyncio.run(fix_series_index(FixSeriesIndexArgs(), ctx)).summary
    assert asyncio.run(fix_series_index(FixSeriesIndexArgs(), ctx)).summary == "系列章节号检查: 无需修复"
    assert fake_pixiv.calls == []
    with committed_session_factory() as s:
        assert s.get(models.Novel, 8001).series_index == 1  # type: ignore[union-attr]
        assert all(s.get(models.Novel, i).series_index is None for i in (1, 2, 3))  # type: ignore[union-attr]


def test_delete_esj_local_files_and_source_naming_template_export(committed_session_factory, tmp_path: Path):
    """``delete_novel`` cleans .txt/.epub files; ``{source}`` works in batch export."""
    dl = tmp_path / "download"
    storage = FileStorage(str(dl))
    esj_txt = dl / "esj" / "ESJ導出章_101.txt"
    esj_epub = esj_txt.with_suffix(".epub")
    local_txt = dl / "local" / "0000" / "本地導出書_102.txt"
    pixiv_txt = dl / "pixiv" / "0000" / "Pixiv導出書_103.txt"
    for p in (esj_txt, local_txt, pixiv_txt):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"正文:{p.stem}", encoding="utf-8")
    esj_epub.write_bytes(b"PK\x03\x04dummy-epub")

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add_all(
            [
                models.Author(author_id=101, author_name="ESJ作者", source=SOURCE_ESJ, source_key="uid:101"),
                models.Author(
                    author_id=1030, author_name="Pixiv作者", source=SOURCE_PIXIV, source_key="1030"
                ),
            ]
        )
        uow.session.flush()
        uow.session.add(
            models.Series(
                series_id=101, series_name="ESJ系列", author_id=101, source=SOURCE_ESJ, source_key="101"
            )
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=101,
                    title="ESJ導出章",
                    author_id=101,
                    series_id=101,
                    series_index=1,
                    path=str(esj_txt),
                    has_epub=True,
                    source=SOURCE_ESJ,
                    source_key="101/1",
                ),
                make_local_novel(102, title="本地導出書", author_id=None, path=str(local_txt)),
                models.Novel(
                    id=103,
                    title="Pixiv導出書",
                    author_id=1030,
                    path=str(pixiv_txt),
                    source=SOURCE_PIXIV,
                    source_key="103",
                ),
            ]
        )
        uow.session.flush()
        engine_delta.record_novel_upserts(uow.session, [101, 102, 103])

    tmpl_str = "{source}/{author_name}/{title}_{id}"
    tmpl = NovelNamingTemplate(tmpl_str)
    with uow.begin(read_only=True):
        assert (
            tmpl.resolve(SQLAlchemyNovelRepository(uow.session).get_by_id(101)) == "esj/ESJ作者/ESJ導出章_101"
        )  # type: ignore[arg-type]

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        prev = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [101], "format_mode": "prefer_epub", "naming_template": tmpl_str},
        )
        assert prev.json()["path"] == "esj/ESJ作者/ESJ導出章_101.epub"
        task_id = client.post(
            "/api/novels/batch-export",
            json={"novel_ids": [101, 102, 103], "format_mode": "prefer_epub", "naming_template": tmpl_str},
        ).json()["task_id"]
        ctx = TaskContext(
            uow=uow,
            file_storage=app.state.file_storage,
            exports_dir=str(app.state.config.exports_dir),
            task_id=task_id,
        )
        res = asyncio.run(
            batch_export(
                BatchExportArgs(
                    novel_ids=[101, 102, 103], format_mode="prefer_epub", naming_template=tmpl_str
                ),
                ctx,
            )
        )
        assert "共 3 篇" in res.summary
        with zipfile.ZipFile(io.BytesIO(client.get(f"/api/novels/export/{task_id}/download").content)) as zf:
            assert set(zf.namelist()) == {
                "esj/ESJ作者/ESJ導出章_101.epub",
                "local/未知作者/本地導出書_102.txt",
                "pixiv/Pixiv作者/Pixiv導出書_103.txt",
            }

    delete_novel(101, uow=uow, file_storage=storage)
    assert not esj_txt.exists()
    assert not esj_epub.exists()
    assert not (dl / "esj").exists()
    storage.delete_novel_files(str(local_txt))
    assert not local_txt.exists()
    assert not (dl / "local").exists()
    assert pixiv_txt.is_file()


@pytest.mark.asyncio
async def test_esj_chunked_ingest_resumability_and_source_timeout(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Chunked ESJ ingest flushes incrementally, resumes after cancel, and honors task_timeout_sec."""
    from copixiv.tasks import registry as task_registry

    uow = SqlUnitOfWork(committed_session_factory)
    http_manager, _reg, source_service, _st, pipeline, ingestor = _make_ingestor_stack(
        committed_session_factory, tmp_path
    )
    source_service.update_config(
        uow, SOURCE_ESJ, enabled=True, config={"request_interval_sec": 0.0, "download_images": False}
    )
    outline_300 = make_esj_outline_html(
        title="長篇分批測試書",
        author_name="原創作者甲",
        chapters=tuple((f"/forum/300/300{i}.html", f"第{i}章", False) for i in range(1, 6)),
    )
    mid_keys: set[str] = set()
    progress: list[str] = []

    def _on_ch3(_req: httpx.Request) -> httpx.Response:
        with committed_session_factory() as s:
            mid_keys.update(
                s.execute(select(models.Novel.source_key).where(models.Novel.source == SOURCE_ESJ)).scalars()
            )
        return _ch_resp("第3章", "第3章正文", poster_uid="", poster_name="")

    def _cancel(_req: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    async def _collect(msg: str) -> None:
        progress.append(msg)

    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{_ESJ}/detail/300.html").mock(return_value=httpx.Response(200, text=outline_300))
            mock.get(f"{_ESJ}/forum/300/3001.html").mock(
                return_value=_ch_resp("第1章", "p1", poster_uid="777")
            )
            mock.get(f"{_ESJ}/forum/300/3002.html").mock(
                return_value=_ch_resp("第2章", "p2", poster_uid="777")
            )
            mock.get(f"{_ESJ}/forum/300/3003.html").mock(side_effect=_on_ch3)
            mock.get(f"{_ESJ}/forum/300/3004.html").mock(
                return_value=_ch_resp("第4章", "p4", poster_uid="", poster_name="")
            )
            mock.get(f"{_ESJ}/forum/300/3005.html").mock(side_effect=_cancel)
            with pytest.raises(asyncio.CancelledError):
                await ingestor.ingest_book(SOURCE_ESJ, "300", force=False, batch_size=2, on_progress=_collect)

        assert mid_keys == {"300/3001", "300/3002"}
        with committed_session_factory() as s:
            keys = set(
                s.execute(select(models.Novel.source_key).where(models.Novel.source == SOURCE_ESJ)).scalars()
            )
            assert keys == {"300/3001", "300/3002", "300/3003", "300/3004"}
            series = s.execute(select(models.Series).where(models.Series.source == SOURCE_ESJ)).scalar_one()
            assert s.get(models.Author, series.author_id).source_key == "uid:777"  # type: ignore[union-attr]
        assert any("已入库 2 章" in m for m in progress)
        assert any("已入库 4 章" in m for m in progress)

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/300.html").mock(return_value=httpx.Response(200, text=outline_300))
            mock.get(f"{_ESJ}/forum/300/3005.html").mock(
                return_value=_ch_resp("第5章", "p5", poster_uid="", poster_name="")
            )
            resumed = await ingestor.ingest_book(SOURCE_ESJ, "300", force=False, batch_size=2)
        assert (resumed.new_count, resumed.skipped_existing, resumed.new_titles) == (1, 4, ["第5章"])
    finally:
        await pipeline.aclose()
        await http_manager.aclose()

    app = make_test_app(committed_session_factory, tmp_path / "exec_app")
    with TestClient(app, base_url="http://localhost") as client:
        _enable_esj(client, download_images=False, task_timeout_sec=5)
        task_registry.discover_tasks()
        spec = task_registry.get_spec("source_fetch")
        assert spec is not None
        recorder = TaskHistoryRecorder(committed_session_factory)
        executor = TaskExecutor(
            committed_session_factory,
            deps={
                "file_storage": app.state.file_storage,
                "image_downloader": app.state.image_downloader,
                "source_registry": app.state.source_registry,
                "source_service": app.state.source_service,
                "http_manager": app.state.http_manager,
            },
        )
        ok_params = {"refs": [f"{_ESJ}/detail/301.html"], "force": False, "source": SOURCE_ESJ}
        tid_ok = recorder.enqueue("source_fetch", ok_params, "source_fetch")
        outline_301 = make_esj_outline_html(
            title="進度回寫書", author_name="作者301", chapters=(("/forum/301/3101.html", "第一章", False),)
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/301.html").mock(return_value=httpx.Response(200, text=outline_301))
            mock.get(f"{_ESJ}/forum/301/3101.html").mock(return_value=_ch_resp("第一章", "正文"))
            await executor.run_and_record(spec, ok_params, tid_ok, recorder=recorder, notifier=None)
        with committed_session_factory() as s:
            row_ok = s.get(models.TaskHistory, tid_ok)
            assert row_ok is not None
            assert row_ok.status == "success"
            assert "進度回寫書" in (row_ok.progress or "")

        assert (
            client.put("/api/sources/esj/config", json={"config": {"task_timeout_sec": 0.05}}).status_code
            == 200
        )

        async def _slow(*_a, **_kw):
            await asyncio.sleep(5)

        monkeypatch.setattr(app.state.source_registry.get(SOURCE_ESJ), "fetch_book_outline", _slow)
        tid_to = recorder.enqueue("source_fetch", ok_params, "source_fetch")
        await executor.run_and_record(spec, ok_params, tid_to, recorder=recorder, notifier=None)
        with committed_session_factory() as s:
            row_to = s.get(models.TaskHistory, tid_to)
            assert row_to is not None
            assert row_to.status == "failed"
            assert row_to.result
            assert row_to.result["summary"] == "Task timed out after 0.05s"


@pytest.mark.asyncio
async def test_source_fetch_pixiv_series_url_and_incremental_skip(committed_session_factory, tmp_path: Path):
    """``POST /api/sources/fetch`` accepts Pixiv series URLs and skips existing chapters."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        res = client.post("/api/sources/fetch", json={"refs": ["https://www.pixiv.net/novel/series/5501"]})
        assert res.status_code == 200
        assert res.json()["source"] == SOURCE_PIXIV
        task_id = res.json()["task_id"]

        ser = PixivSeries(id=5501, title="Pixiv系列抓測試")
        usr = PixivUser(id=7701, name="系列作者")
        fake_pixiv = FakePixivClient()
        fake_pixiv.series_responses[5501] = NovelListResponse(
            series=ser,
            novels=[
                PixivNovelInfo(
                    id=55011,
                    title="第一章",
                    user=usr,
                    series=ser,
                    tags=[PixivTag(name="幻想")],
                    text_length=200,
                ),
                PixivNovelInfo(
                    id=55012,
                    title="第二章",
                    user=usr,
                    series=ser,
                    tags=[PixivTag(name="幻想")],
                    text_length=300,
                ),
            ],
        )
        for nid, title in ((55011, "第一章"), (55012, "第二章")):
            fake_pixiv.webview_responses[nid] = WebviewNovel(
                id=nid,
                title=title,
                user_id=7701,
                text=f"{title}正文",
                series_id=5501,
                series_title="Pixiv系列抓測試",
                tags=["幻想"],
                rating=PixivNovelRating(bookmark=10, view=100),
            )
        fake_pixiv.user_detail_responses[7701] = {"user": {"id": 7701, "name": "系列作者"}}
        app.state.source_registry.get(SOURCE_PIXIV).set_client(fake_pixiv)
        ctx = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            session_factory=committed_session_factory,
            file_storage=app.state.file_storage,
            image_downloader=app.state.image_downloader,  # type: ignore[arg-type]
            source_registry=app.state.source_registry,
            source_service=app.state.source_service,
            task_id=task_id,
        )
        first = await source_fetch(SourceFetchArgs(refs=["https://www.pixiv.net/novel/series/5501"]), ctx)
        assert "新增 2 本小说" in first.summary
        assert set(first.new_novel_titles) == {"第一章", "第二章"}
        with committed_session_factory() as s:
            assert (
                s.execute(
                    select(models.Novel.series_index).where(models.Novel.source_key == "55011")
                ).scalar_one()
                == 1
            )
            assert (
                s.execute(
                    select(models.Novel.series_index).where(models.Novel.source_key == "55012")
                ).scalar_one()
                == 2
            )
            assert "5501" in (s.get(models.TaskHistory, task_id).progress or "")  # type: ignore[union-attr]

        second = await source_fetch(
            SourceFetchArgs(refs=["https://www.pixiv.net/novel/series/5501"], force=False), ctx
        )
        assert second.new_novel_titles == []
        assert "跳过已有 2 章" in second.summary


@pytest.mark.asyncio
async def test_failed_retry_auto_ledger_source_limit_and_timeout_sources(
    committed_session_factory, tmp_path: Path
):
    """``failed_retry`` auto-ledger honors source/limit, skips exhausted rows, and resolves timeout_sources."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        _enable_esj(client, download_images=False)
        with committed_session_factory() as s:
            repo = FailedNovelRepository(s)
            repo.record(
                SOURCE_ESJ,
                "401/4101",
                "timeout",
                title="第一章",
                extra={"book_id": "401", "chapter_id": "4101"},
            )
            repo.record(
                SOURCE_ESJ,
                "401/4102",
                "timeout",
                title="第二章",
                extra={"book_id": "401", "chapter_id": "4102"},
            )
            for _ in range(MAX_RETRIES):
                repo.record(
                    SOURCE_ESJ,
                    "401/4103",
                    "gone",
                    title="已放棄章",
                    extra={"book_id": "401", "chapter_id": "4103"},
                )
            repo.record(SOURCE_PIXIV, "9401", "network", title="Pixiv失敗章")
            s.commit()

        fake_pixiv = FakePixivClient()
        fake_pixiv.webview_responses[9401] = make_pixiv_webview(9401, title="Pixiv重試成功", author_id=94001)
        fake_pixiv.user_detail_responses[94001] = {"user": {"id": 94001, "name": "Pixiv作者"}}
        app.state.source_registry.get(SOURCE_PIXIV).set_client(fake_pixiv)
        recorder = TaskHistoryRecorder(committed_session_factory)

        def _ctx(tid: int) -> TaskContext:
            return TaskContext(
                uow=SqlUnitOfWork(committed_session_factory),
                session_factory=committed_session_factory,
                file_storage=app.state.file_storage,
                image_downloader=app.state.image_downloader,  # type: ignore[arg-type]
                source_registry=app.state.source_registry,
                source_service=app.state.source_service,
                task_id=tid,
            )

        ctx1 = _ctx(recorder.enqueue("failed_retry", {"source": SOURCE_ESJ, "limit": 1}, "failed_retry"))
        assert await _failed_retry_timeout_sources(FailedRetryArgs(), ctx1) == (SOURCE_ESJ, SOURCE_PIXIV)
        assert await _failed_retry_timeout_sources(FailedRetryArgs(source=SOURCE_PIXIV), ctx1) == (
            SOURCE_PIXIV,
        )
        assert await _failed_retry_timeout_sources(FailedRetryArgs(limit=1), ctx1) == (SOURCE_ESJ,)

        o401 = make_esj_outline_html(
            title="重試測試書",
            author_name="作者401",
            chapters=(
                ("/forum/401/4101.html", "第一章", False),
                ("/forum/401/4102.html", "第二章", False),
                ("/forum/401/4103.html", "已放棄章", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/401.html").mock(return_value=httpx.Response(200, text=o401))
            mock.get(f"{_ESJ}/forum/401/4101.html").mock(return_value=_ch_resp("第一章", "章1正文"))
            assert (
                "成功 1/1" in (await failed_retry(FailedRetryArgs(source=SOURCE_ESJ, limit=1), ctx1)).summary
            )

        ctx2 = _ctx(recorder.enqueue("failed_retry", {}, "failed_retry"))
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/401.html").mock(return_value=httpx.Response(200, text=o401))
            mock.get(f"{_ESJ}/forum/401/4102.html").mock(return_value=_ch_resp("第二章", "章2正文"))
            assert "成功 2/2" in (await failed_retry(FailedRetryArgs(), ctx2)).summary
        with committed_session_factory() as s:
            assert list(s.execute(select(models.FailedNovel.source_key)).scalars()) == ["401/4103"]
        assert (await failed_retry(FailedRetryArgs(), ctx2)).summary == "没有可重试的失败记录"


def test_esj_chapter_url_search_resolves_folded_series_card(committed_session_factory, tmp_path: Path):
    """Searching by an ESJ chapter URL resolves to its folded series card via ``source_key``."""
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        resolver = EntityResolver(uow.session)
        aid = resolver.resolve_author(SOURCE_ESJ, "uid:888", name="折叠测试作者")
        sid = resolver.resolve_series(SOURCE_ESJ, "88800", name="折叠测试书", author_id=aid)
        now = datetime.now(UTC)
        uow.session.add_all(
            [
                models.Novel(
                    id=resolver.next_novel_id(),
                    source=SOURCE_ESJ,
                    source_key=f"88800/100{i}",
                    title=f"第{i}章",
                    author_id=aid,
                    series_id=sid,
                    series_index=i,
                    likes=100,
                    create_time=now,
                )
                for i in (1, 2)
            ]
        )
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        novels = client.get("/api/novels", params={"q": f"{_ESJ}/forum/88800/1001.html"}).json()["novels"]
        assert len(novels) == 1
        assert novels[0]["series_id"] == sid
        assert novels[0]["is_series"] is True


@pytest.mark.asyncio
async def test_esj_body_locked_survives_force_ingest_book_and_ingest_chapter(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """body_locked ESJ chapters keep .txt/.epub/has_epub/char_count untouched under force=True."""
    _fast_sleep_patch(monkeypatch)
    uow = SqlUnitOfWork(committed_session_factory)
    http_manager, _reg, source_service, _storage, pipeline, ingestor = _make_ingestor_stack(
        committed_session_factory, tmp_path
    )
    source_service.update_config(uow, SOURCE_ESJ, enabled=True, config={"request_interval_sec": 0.0})

    png_bytes = make_image_bytes("PNG", (10, 120, 200))
    outline_v1 = make_esj_outline_html(
        title="鎖定測試書",
        author_name="作者鎖",
        views="100",
        likes="10",
        tag_widgets=(("奇幻",),),
        chapters=(
            ("/forum/500/5001.html", "第一章 鎖定章", False),
            ("/forum/500/5002.html", "第二章 正常章", False),
        ),
    )

    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/500.html").mock(return_value=httpx.Response(200, text=outline_v1))
            mock.get(f"{_ESJ}/forum/500/5001.html").mock(
                return_value=_ch_resp("第一章 鎖定章", "原始正文", image_srcs=["/assets/img/l1.png"])
            )
            mock.get(f"{_ESJ}/forum/500/5002.html").mock(
                return_value=_ch_resp("第二章 正常章", "正常初版正文")
            )
            mock.get(f"{_ESJ}/assets/img/l1.png").mock(return_value=httpx.Response(200, content=png_bytes))
            await ingestor.ingest_book(SOURCE_ESJ, "500", force=False)

        with committed_session_factory() as s:
            n1 = s.execute(select(models.Novel).where(models.Novel.source_key == "500/5001")).scalar_one()
            n2 = s.execute(select(models.Novel).where(models.Novel.source_key == "500/5002")).scalar_one()
            n1_id, n2_id = int(n1.id), int(n2.id)
            assert n1.path is not None
            assert n2.path is not None
            n1_txt = Path(n1.path)
            n1_epub = n1_txt.with_suffix(".epub")
            n2_txt = Path(n2.path)
            assert n1.has_epub is True
            assert n1_epub.exists()

        sentinel_txt = "【本地鎖定修改正文，絕不可覆蓋】"
        sentinel_epub = b"SENTINEL_EPUB_BYTES_12345"
        n1_txt.write_text(sentinel_txt, encoding="utf-8")
        n1_epub.write_bytes(sentinel_epub)
        with uow.begin():
            row = uow.session.get(models.Novel, n1_id)
            assert row is not None
            row.body_locked = True
            row.char_count = 999

        outline_v2 = make_esj_outline_html(
            title="鎖定測試書",
            author_name="作者鎖",
            views="88,888",
            likes="7,777",
            tag_widgets=(("奇幻", "新標籤"),),
            chapters=(
                ("/forum/500/5002.html", "第二章 正常章", False),
                ("/forum/500/5001.html", "第一章 鎖定章", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/500.html").mock(return_value=httpx.Response(200, text=outline_v2))
            mock.get(f"{_ESJ}/forum/500/5002.html").mock(
                return_value=_ch_resp("第二章 正常章修訂", "正常章強制刷新後正文")
            )
            await ingestor.ingest_book(SOURCE_ESJ, "500", force=True)

        assert n1_txt.read_text(encoding="utf-8") == sentinel_txt
        assert n1_epub.read_bytes() == sentinel_epub
        assert n2_txt.read_text(encoding="utf-8") == "正常章強制刷新後正文"
        with committed_session_factory() as s:
            r1 = s.get(models.Novel, n1_id)
            r2 = s.get(models.Novel, n2_id)
            assert r1 is not None
            assert r2 is not None
            assert (r1.has_epub, r1.char_count, r1.series_index, r1.likes, r1.views) == (
                True,
                999,
                2,
                7777,
                88888,
            )
            assert "新標籤" in r1.tags
            assert r2.series_index == 1

        outline_v3 = make_esj_outline_html(
            title="鎖定測試書",
            author_name="作者鎖",
            views="111,111",
            likes="9,999",
            tag_widgets=(("奇幻", "單章標籤"),),
            chapters=(
                ("/forum/500/5002.html", "第二章 正常章", False),
                ("/forum/500/5001.html", "第一章 鎖定章新標題", False),
            ),
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/500.html").mock(return_value=httpx.Response(200, text=outline_v3))
            mock.get(f"{_ESJ}/forum/500/5001.html").mock(
                return_value=_ch_resp(
                    "第一章 鎖定章新標題",
                    "遠端新正文應被忽略",
                    image_srcs=["/assets/img/should_not_fetch.png"],
                )
            )
            await ingestor.ingest_chapter(SOURCE_ESJ, "500", "5001", force=True)

        assert n1_txt.read_text(encoding="utf-8") == sentinel_txt
        assert n1_epub.read_bytes() == sentinel_epub
        with committed_session_factory() as s:
            r1 = s.get(models.Novel, n1_id)
            assert r1 is not None
            assert (r1.title, r1.has_epub, r1.char_count, r1.likes, r1.views) == (
                "第一章 鎖定章新標題",
                True,
                999,
                9999,
                111111,
            )
            assert "單章標籤" in r1.tags
    finally:
        await pipeline.aclose()
        await http_manager.aclose()


@pytest.mark.asyncio
async def test_esj_sync_chapter_with_images_builds_epub(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """sync_chapter builds EPUB and flips has_epub=True when newly synced body adds images."""
    _fast_sleep_patch(monkeypatch)
    uow = SqlUnitOfWork(committed_session_factory)
    http_manager, _reg, source_service, _storage, pipeline, ingestor = _make_ingestor_stack(
        committed_session_factory, tmp_path
    )
    source_service.update_config(uow, SOURCE_ESJ, enabled=True, config={"request_interval_sec": 0.0})

    outline = make_esj_outline_html(
        title="插圖同步書",
        author_name="作者圖",
        chapters=(("/forum/600/6001.html", "第一章", False),),
    )
    png_bytes = make_image_bytes("PNG", (30, 180, 90))

    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/600.html").mock(return_value=httpx.Response(200, text=outline))
            mock.get(f"{_ESJ}/forum/600/6001.html").mock(return_value=_ch_resp("第一章", "純文字正文"))
            await ingestor.ingest_book(SOURCE_ESJ, "600", force=False)

        with committed_session_factory() as s:
            n1 = s.execute(select(models.Novel).where(models.Novel.source_key == "600/6001")).scalar_one()
            n1_id = int(n1.id)
            assert n1.path is not None
            n1_epub = Path(n1.path).with_suffix(".epub")
            assert n1.has_epub is False
            assert not n1_epub.exists()

        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{_ESJ}/detail/600.html").mock(return_value=httpx.Response(200, text=outline))
            mock.get(f"{_ESJ}/forum/600/6001.html").mock(
                return_value=_ch_resp(
                    "第一章 插圖版",
                    "含圖正文",
                    image_srcs=["/assets/img/sync_pic.png"],
                )
            )
            mock.get(f"{_ESJ}/assets/img/sync_pic.png").mock(
                return_value=httpx.Response(200, content=png_bytes)
            )
            updated = await ingestor.sync_chapter(n1_id, uow=uow)

        assert updated.has_epub is True
        assert n1_epub.exists()
        assert epub_state.inspect_epub(n1_epub) == (True, True)
    finally:
        await pipeline.aclose()
        await http_manager.aclose()
