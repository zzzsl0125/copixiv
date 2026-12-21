"""Integration tests for M4 series folding, chapter drilldown, series actions, and merged export."""

from __future__ import annotations

import asyncio
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from tests.conftest import FakePixivClient
from tests.factories import make_local_novel, make_test_app

from copixiv.core.draft import build_novel
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.naming import build_path
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.ingest import persist_novels
from copixiv.features.sources.entity_resolver import EntityResolver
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
from copixiv.storage.epub.builder import EpubBuilder
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext


def _write_png(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 4), (40, 100, 180)).save(path, format="PNG")


def _seed_series_fixture(committed_session_factory, download_dir: Path) -> dict[str, Any]:
    t1 = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    t2 = datetime(2025, 2, 10, 12, 0, tzinfo=UTC)
    t3 = datetime(2025, 3, 10, 12, 0, tzinfo=UTC)

    p_ch1 = Path(
        build_path(
            901,
            "序章",
            str(download_dir),
            source=SOURCE_PIXIV,
            series_id=900,
            series_name="魔法物语",
            series_index=1,
        )
    )
    p_ch2 = Path(
        build_path(
            902,
            "第二章 冒险",
            str(download_dir),
            source=SOURCE_PIXIV,
            series_id=900,
            series_name="魔法物语",
            series_index=2,
        )
    )
    p_ch3 = Path(
        build_path(
            903,
            "番外篇",
            str(download_dir),
            source=SOURCE_PIXIV,
            series_id=900,
            series_name="魔法物语",
            series_index=None,
        )
    )
    p_solo = Path(build_path(100, "独立短篇", str(download_dir), source=SOURCE_PIXIV))
    for p, txt in (
        (p_ch1, "第一章正文。\n[uploadedimage:1]"),
        (p_ch2, "第二章正文内容。"),
        (p_ch3, "番外篇正文。"),
        (p_solo, "独立短篇正文。"),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")

    # Give chapter 1 a cover and image so series EPUB embeds c0001_1.jpg
    ch1_cover = download_dir / "_tmp" / "901_c_cover.png"
    ch1_img = download_dir / "_tmp" / "901_u_1.png"
    _write_png(ch1_cover)
    _write_png(ch1_img)

    draft_ch1 = build_novel(
        id=901,
        title="序章",
        author_id=77,
        author_name="魔法作者",
        series_id=900,
        series_name="魔法物语",
        series_index=1,
        char_count=1000,
        likes=50,
        views=200,
        create_time=t1,
        tags=["奇幻", "序"],
        download_dir=str(download_dir),
    )
    from dataclasses import replace

    draft_ch1 = replace(draft_ch1, path=str(p_ch1), has_epub=True, file_missing=False)
    assert (
        EpubBuilder()
        .create_epub(
            draft_ch1,
            cover_path=ch1_cover,
            image_map={"1": ch1_img},
            allow_missing_images=True,
        )
        .written
        is True
    )

    draft_ch2 = replace(
        build_novel(
            id=902,
            title="第二章 冒险",
            author_id=77,
            author_name="魔法作者",
            series_id=900,
            series_name="魔法物语",
            series_index=2,
            char_count=2000,
            likes=800,
            views=9000,
            create_time=t2,
            tags=["主线"],
            download_dir=str(download_dir),
        ),
        path=str(p_ch2),
        has_epub=False,
        file_missing=False,
    )
    draft_ch3 = replace(
        build_novel(
            id=903,
            title="番外篇",
            author_id=77,
            author_name="魔法作者",
            series_id=900,
            series_name="魔法物语",
            series_index=None,
            char_count=500,
            likes=120,
            views=400,
            create_time=t3,
            tags=["奇幻", "番外"],
            download_dir=str(download_dir),
        ),
        path=str(p_ch3),
        has_epub=False,
        file_missing=False,
    )
    draft_solo = replace(
        build_novel(
            id=100,
            title="独立短篇",
            author_id=88,
            author_name="短篇作者",
            char_count=300,
            likes=30,
            views=100,
            create_time=t1,
            tags=["日常"],
            download_dir=str(download_dir),
        ),
        path=str(p_solo),
        has_epub=False,
        file_missing=False,
    )

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        resolver = EntityResolver(uow.session)
        local_aid = resolver.resolve_author(SOURCE_LOCAL, "local_auth", name="本地作者")
        local_sid = resolver.resolve_series(SOURCE_LOCAL, "local_ser", name="本地系列书", author_id=local_aid)
        p_l1 = Path(
            build_path(
                11,
                "本地一",
                str(download_dir),
                source=SOURCE_LOCAL,
                series_id=local_sid,
                series_name="本地系列书",
                series_index=1,
            )
        )
        p_l2 = Path(
            build_path(
                12,
                "本地二",
                str(download_dir),
                source=SOURCE_LOCAL,
                series_id=local_sid,
                series_name="本地系列书",
                series_index=2,
            )
        )
        p_l1.parent.mkdir(parents=True, exist_ok=True)
        p_l1.write_text("本地第一章", encoding="utf-8")
        p_l2.write_text("本地第二章", encoding="utf-8")

        persist_novels(uow, [draft_ch1, draft_ch2, draft_ch3, draft_solo])
        srow = uow.session.get(models.Series, 900)
        assert srow is not None
        srow.series_name = "魔法物语"
        srow.author_id = 77
        ch3_row = uow.session.get(models.Novel, 903)
        assert ch3_row is not None
        ch3_row.is_favourite = True

        uow.session.add_all(
            [
                make_local_novel(
                    11,
                    title="本地一",
                    author_id=local_aid,
                    series_id=local_sid,
                    series_index=1,
                    path=str(p_l1),
                    likes=10,
                    views=20,
                    char_count=100,
                    tags=["本土"],
                ),
                make_local_novel(
                    12,
                    title="本地二",
                    author_id=local_aid,
                    series_id=local_sid,
                    series_index=2,
                    path=str(p_l2),
                    likes=25,
                    views=50,
                    char_count=200,
                    tags=["日常"],
                ),
            ]
        )
        uow.session.flush()
        engine_delta.record_novel_upserts(uow.session, [11, 12])

        esj_aid = resolver.resolve_author(SOURCE_ESJ, "uid:500", name="ESJ作者")
        esj_sid = resolver.resolve_series(SOURCE_ESJ, "500", name="ESJ奇幻录", author_id=esj_aid)
        p_e1 = Path(
            build_path(
                21,
                "ESJ第一章",
                str(download_dir),
                source=SOURCE_ESJ,
                series_id=esj_sid,
                series_name="ESJ奇幻录",
                series_index=1,
            )
        )
        p_e2 = Path(
            build_path(
                22,
                "ESJ第二章",
                str(download_dir),
                source=SOURCE_ESJ,
                series_id=esj_sid,
                series_name="ESJ奇幻录",
                series_index=2,
            )
        )
        p_e1.parent.mkdir(parents=True, exist_ok=True)
        p_e1.write_text("ESJ第一章正文。", encoding="utf-8")
        p_e2.write_text("ESJ第二章正文。", encoding="utf-8")
        uow.session.add_all(
            [
                models.Novel(
                    id=21,
                    title="ESJ第一章",
                    author_id=esj_aid,
                    series_id=esj_sid,
                    series_index=1,
                    path=str(p_e1),
                    likes=40,
                    views=400,
                    char_count=600,
                    has_epub=False,
                    file_missing=False,
                    create_time=t1,
                    tags=["异世界"],
                    source=SOURCE_ESJ,
                    source_key="500/21",
                ),
                models.Novel(
                    id=22,
                    title="ESJ第二章",
                    author_id=esj_aid,
                    series_id=esj_sid,
                    series_index=2,
                    path=str(p_e2),
                    likes=80,
                    views=900,
                    char_count=900,
                    has_epub=False,
                    file_missing=False,
                    create_time=t2,
                    tags=["魔法"],
                    source=SOURCE_ESJ,
                    source_key="500/22",
                ),
            ]
        )
        uow.session.flush()
        engine_delta.record_novel_upserts(uow.session, [21, 22])

    return {
        "local_sid": local_sid,
        "local_aid": local_aid,
        "esj_sid": esj_sid,
        "pixiv_dir": p_ch1.parent,
        "ch_paths": [p_ch1, p_ch2, p_ch3],
    }


def test_series_folding_drilldown_id_redirect_and_actions(
    committed_session_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    download_dir = tmp_path / "download"
    seeded = _seed_series_fixture(committed_session_factory, download_dir)
    local_sid = seeded["local_sid"]

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # 1a. Default per-source folding: ESJ folded (1), Pixiv unfolded (3+1=4), Local unfolded (2) -> 7 total
        assert client.get("/api/novels/count").json()["total"] == 7
        default_list = client.get("/api/novels", params={"order_by": "id", "order_direction": "DESC"})
        assert default_list.status_code == 200
        default_by_id = {n["id"]: n for n in default_list.json()["novels"]}
        assert set(default_by_id) == {903, 902, 901, 100, 11, 12, 22}

        esj_card = default_by_id[22]
        assert esj_card["is_series"] is True
        assert esj_card["chapter_count"] == 2
        assert esj_card["title"] == "ESJ奇幻录"
        assert esj_card["external_url"] == "https://www.esjzone.cc/detail/500.html"

        for pid in (901, 902, 903):
            assert default_by_id[pid]["is_series"] is False
            assert default_by_id[pid]["chapter_count"] == 1
            assert default_by_id[pid]["external_url"] == f"https://www.pixiv.net/novel/show.php?id={pid}"
        for lid in (11, 12):
            assert default_by_id[lid]["is_series"] is False
            assert default_by_id[lid]["chapter_count"] == 1
            assert default_by_id[lid]["external_url"] is None

        # Searching id:901 returns unfolded chapter directly; id:21 redirects to folded ESJ card 22
        direct_901 = client.get("/api/novels", params={"keyword": "id:901;"})
        assert [n["id"] for n in direct_901.json()["novels"]] == [901]
        assert direct_901.json()["novels"][0]["is_series"] is False
        esj_redirect = client.get("/api/novels", params={"keyword": "id:21;"})
        assert [n["id"] for n in esj_redirect.json()["novels"]] == [22]
        assert esj_redirect.json()["novels"][0]["is_series"] is True

        # 1b. Non-folding config change must NOT rebuild the Rust query engine
        rebuild_calls: list[str] = []
        engine_instance = app.state.query_engine
        orig_build = qe_sync.build_engine_from_store
        orig_swap = engine_instance.swap_from_staging

        def _spy_build(*args, **kwargs):
            rebuild_calls.append("build_engine_from_store")
            return orig_build(*args, **kwargs)

        def _spy_swap(*args, **kwargs):
            rebuild_calls.append("swap_from_staging")
            return orig_swap(*args, **kwargs)

        monkeypatch.setattr(qe_sync, "build_engine_from_store", _spy_build)
        monkeypatch.setattr(engine_instance, "swap_from_staging", _spy_swap)

        no_rebuild = client.put("/api/sources/pixiv/config", json={"config": {"min_interval": 2.5}})
        assert no_rebuild.status_code == 200
        assert rebuild_calls == []

        # Toggle ESJ fold_series=False -> unfolds ESJ via background rebuild, then restore fold_series=True
        esj_unfold = client.put("/api/sources/esj/config", json={"config": {"fold_series": False}})
        assert esj_unfold.status_code == 200
        assert esj_unfold.json()["config"]["fold_series"] is False
        assert engine_instance.wait_for_rebuild(timeout=10.0) is True
        assert len(rebuild_calls) >= 1
        esj_chapters = client.get(
            "/api/novels",
            params={"keyword": "source:esj;", "order_by": "id", "order_direction": "ASC"},
        ).json()["novels"]
        assert [c["id"] for c in esj_chapters] == [21, 22]
        assert all(c["is_series"] is False and c["chapter_count"] == 1 for c in esj_chapters)
        assert esj_chapters[0]["external_url"] == "https://www.esjzone.cc/forum/500/21.html"
        assert (
            client.put("/api/sources/esj/config", json={"config": {"fold_series": True}}).status_code == 200
        )

        # 1c. Enable fold_series=True on pixiv & local -> 4 folded books (903, 100, 12, 22)
        assert (
            client.put("/api/sources/pixiv/config", json={"config": {"fold_series": True}}).status_code == 200
        )
        assert (
            client.put("/api/sources/local/config", json={"config": {"fold_series": True}}).status_code == 200
        )

        count_res = client.get("/api/novels/count")
        assert count_res.status_code == 200
        assert count_res.json()["total"] == 4

        list_res = client.get("/api/novels", params={"order_by": "id", "order_direction": "DESC"})
        assert list_res.status_code == 200
        by_id = {n["id"]: n for n in list_res.json()["novels"]}
        assert set(by_id) == {903, 100, 12, 22}

        pixiv_card = by_id[903]
        assert pixiv_card["title"] == "魔法物语"
        assert pixiv_card["is_series"] is True
        assert pixiv_card["chapter_count"] == 3
        assert pixiv_card["like"] == 800  # peak across chapters (50, 800, 120)
        assert pixiv_card["view"] == 9000  # peak
        assert pixiv_card["text"] == 3500  # sum (1000 + 2000 + 500)
        assert pixiv_card["has_epub"] is True
        assert pixiv_card["file_missing"] is False
        assert pixiv_card["is_favourite"] is True
        assert pixiv_card["tags"] == ["主线", "奇幻", "序", "番外"]
        assert pixiv_card["external_url"] == "https://www.pixiv.net/novel/series/900"

        solo_card = by_id[100]
        assert solo_card["is_series"] is False
        assert solo_card["chapter_count"] == 1
        assert solo_card["external_url"] == "https://www.pixiv.net/novel/show.php?id=100"

        local_card = by_id[12]
        assert local_card["is_series"] is True
        assert local_card["chapter_count"] == 2
        assert local_card["like"] == 25
        assert local_card["text"] == 300
        assert local_card["external_url"] is None

        # 2. Explicit series_id:900; drilldown hits PG and returns individual chapters sorted by series_index
        drill = client.get(
            "/api/novels",
            params={"keyword": "series_id:900;", "order_by": "id", "order_direction": "ASC"},
        )
        assert drill.status_code == 200
        drill_items = drill.json()["novels"]
        assert [c["id"] for c in drill_items] == [901, 902, 903]
        assert all(c["is_series"] is False and c["chapter_count"] == 1 for c in drill_items)
        assert drill_items[0]["external_url"] == "https://www.pixiv.net/novel/show.php?id=901"

        # 3. Search non-representative chapter id:901 redirects to folded series card 903
        redirect = client.get("/api/novels", params={"keyword": "id:901;"})
        assert redirect.status_code == 200
        assert [n["id"] for n in redirect.json()["novels"]] == [903]
        assert redirect.json()["novels"][0]["is_series"] is True

        # 4. On-demand series TXT & EPUB3 download (+ single chapter ?format=epub fix)
        dl_txt = client.get("/api/novels/series/900/download", params={"format": "txt"})
        assert dl_txt.status_code == 200
        assert "魔法物语" in dl_txt.text
        assert "序章" in dl_txt.text
        assert "第二章 冒险" in dl_txt.text
        assert "番外篇" in dl_txt.text
        assert dl_txt.text.index("序章") < dl_txt.text.index("第二章 冒险") < dl_txt.text.index("番外篇")

        for fmt in ("epub", "prefer_epub"):
            dl_epub = client.get("/api/novels/series/900/download", params={"format": fmt})
            assert dl_epub.status_code == 200
            with zipfile.ZipFile(pytest.importorskip("io").BytesIO(dl_epub.content)) as zf:
                names = set(zf.namelist())
                assert {"EPUB/ch_0001.xhtml", "EPUB/ch_0002.xhtml", "EPUB/ch_0003.xhtml"} <= names
                assert "EPUB/images/c0001_1.jpg" in names

        single_epub = client.get("/api/novels/901/download", params={"format": "epub"})
        assert single_epub.status_code == 200
        assert single_epub.headers["content-type"] == "application/epub+zip"

        # Verify atomic chapter files on disk were NOT touched
        for p in seeded["ch_paths"]:
            assert p.is_file()

        # 5. Series favourite toggle applies uniformly across all chapters
        assert client.post("/api/novels/series/900/favourite").status_code == 204
        with committed_session_factory() as s:
            favs = {
                int(nid): fav
                for nid, fav in s.execute(
                    select(models.Novel.id, models.Novel.is_favourite).where(models.Novel.series_id == 900)
                ).all()
            }
            assert favs == {901: False, 902: False, 903: False}

        # 6. Series PATCH: tag union diff + field_policy enforcement
        assert client.patch("/api/novels/series/900", json={"title": "Blocked"}).status_code == 400
        patched_pixiv = client.patch("/api/novels/series/900", json={"tags": ["奇幻", "重构新标签"]})
        assert patched_pixiv.status_code == 200
        assert patched_pixiv.json()["tags"] == ["奇幻", "重构新标签"]

        # Local series PATCH allows title & author_id changes across series + all chapters
        patched_local = client.patch(
            f"/api/novels/series/{local_sid}",
            json={"title": "重命名本地合集", "tags": ["本地更新"]},
        )
        assert patched_local.status_code == 200
        assert patched_local.json()["title"] == "重命名本地合集"
        assert patched_local.json()["series_name"] == "重命名本地合集"
        assert patched_local.json()["tags"] == ["本地更新"]

        # 7. Series sync pulls newly added chapter 904 via Pixiv client outside write tx
        fake = FakePixivClient()
        fake.series_responses[900] = NovelListResponse(
            series=PixivSeries(id=900, title="魔法物语"),
            novels=[
                PixivNovelInfo(
                    id=904,
                    title="第四章 尾声",
                    user=PixivUser(id=77, name="魔法作者"),
                    series=PixivSeries(id=900, title="魔法物语"),
                    tags=[PixivTag(name="完结")],
                    text_length=600,
                    total_bookmarks=999,
                    total_view=12000,
                )
            ],
        )
        fake.webview_responses[904] = WebviewNovel(
            id=904,
            title="第四章 尾声",
            user_id=77,
            text="大结局正文",
            series_id=900,
            series_title="魔法物语",
            tags=["完结"],
            rating=PixivNovelRating(bookmark=999, view=12000),
        )
        app.state.client = fake

        synced = client.post("/api/novels/series/900/sync")
        assert synced.status_code == 200
        synced_json = synced.json()
        assert synced_json["id"] == 904
        assert synced_json["chapter_count"] == 4
        assert synced_json["like"] == 999
        assert "完结" in synced_json["tags"]

        # 8. DELETE /api/novels/series/900 removes DB rows + disk files + empty dir
        assert client.delete("/api/novels/series/900").status_code == 204
        with committed_session_factory() as s:
            assert s.execute(select(models.Novel).where(models.Novel.series_id == 900)).scalars().all() == []
            assert s.get(models.Series, 900) is None
        assert not seeded["pixiv_dir"].exists()

        # 9. Toggle local fold_series back to False -> local chapters unfold into individual cards
        assert (
            client.put("/api/sources/local/config", json={"config": {"fold_series": False}}).status_code
            == 200
        )
        local_unfolded = client.get(
            "/api/novels",
            params={"keyword": "source:local;", "order_by": "id", "order_direction": "ASC"},
        ).json()["novels"]
        assert [c["id"] for c in local_unfolded] == [11, 12]
        assert all(c["is_series"] is False and c["chapter_count"] == 1 for c in local_unfolded)


def test_batch_expand_series_and_merge_export_zip(
    committed_session_factory,
    tmp_path: Path,
):
    download_dir = tmp_path / "download"
    _seed_series_fixture(committed_session_factory, download_dir)

    app = make_test_app(committed_session_factory, tmp_path)
    exports_dir = Path(app.state.config.exports_dir)
    with TestClient(app, base_url="http://localhost") as client:
        # 1. Default mixed-source mode (pixiv=False, local=False, esj=True):
        #    expand_series=True expands ONLY folded ESJ (22 -> 21,22), NOT unfolded Pixiv (901 -> 901 only)
        mixed_tag_res = client.post(
            "/api/novels/batch",
            json={
                "operation": "add_tags",
                "scope": {"novel_ids": [901, 22]},
                "tags": ["混源批量标签"],
                "expand_series": True,
            },
        )
        assert mixed_tag_res.status_code == 200
        assert mixed_tag_res.json() == {"matched": 3, "affected": 3}
        with committed_session_factory() as s:
            tags_by_id = {
                int(nid): list(tags or [])
                for nid, tags in s.execute(
                    select(models.Novel.id, models.Novel.tags).where(
                        models.Novel.id.in_([901, 902, 903, 21, 22])
                    )
                ).all()
            }
            assert "混源批量标签" in tags_by_id[901]
            assert "混源批量标签" not in tags_by_id[902]
            assert "混源批量标签" not in tags_by_id[903]
            assert "混源批量标签" in tags_by_id[21]
            assert "混源批量标签" in tags_by_id[22]

        # Local is unfolded by default -> batch-metadata expand_series=True only counts selected 11
        local_meta_preview = client.post(
            "/api/novels/batch-metadata",
            json={
                "scope": {"novel_ids": [11]},
                "author_id": None,
                "apply": False,
                "expand_series": True,
            },
        )
        assert local_meta_preview.status_code == 200
        assert local_meta_preview.json()["matched"] == 1
        assert local_meta_preview.json()["applicable"] == 1

        # Preview with merge_series=True keeps unfolded Pixiv chapter path, merges folded ESJ book path
        prev_unfolded = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [901], "format_mode": "prefer_epub", "merge_series": True},
        )
        assert prev_unfolded.status_code == 200
        assert prev_unfolded.json()["path"] == "魔法作者/魔法物语/#1_序章_901.epub"

        prev_esj = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [22], "format_mode": "prefer_epub", "merge_series": True},
        )
        assert prev_esj.status_code == 200
        assert prev_esj.json()["path"] == "ESJ作者/ESJ奇幻录_22.txt"

        # Mixed-source batch_export merges ESJ (22) while exporting unfolded Pixiv chapter (901) individually
        mixed_ctx = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            file_storage=app.state.file_storage,
            exports_dir=str(exports_dir),
            source_service=app.state.source_service,
            task_id=54,
        )
        mixed_export = asyncio.run(
            batch_export(
                BatchExportArgs(
                    novel_ids=[901, 22],
                    format_mode="prefer_epub",
                    merge_series=True,
                ),
                mixed_ctx,
            )
        )
        assert "共 2 篇" in mixed_export.summary
        mixed_zip = exports_dir / "batch_export_54.zip"
        assert mixed_zip.is_file()
        with zipfile.ZipFile(mixed_zip) as zf:
            names = set(zf.namelist())
            assert "魔法作者/魔法物语/#1_序章_901.epub" in names
            assert "ESJ作者/ESJ奇幻录_22.txt" in names
            esj_text = zf.read("ESJ作者/ESJ奇幻录_22.txt").decode("utf-8")
            assert "ESJ第一章正文。" in esj_text
            assert "ESJ第二章正文。" in esj_text

        # Expand series delete under default mode deletes ONLY 901 (siblings 902/903 survive!) + all ESJ (21,22)
        mixed_del = client.post(
            "/api/novels/batch",
            json={
                "operation": "delete",
                "scope": {"novel_ids": [901, 22]},
                "expand_series": True,
            },
        )
        assert mixed_del.status_code == 200
        assert mixed_del.json() == {"matched": 3, "affected": 3}

        # 2. Enable fold_series=True on pixiv -> expand_series / merge_series now merge remaining Pixiv chapters
        assert (
            client.put("/api/sources/pixiv/config", json={"config": {"fold_series": True}}).status_code == 200
        )

        # Preview with merge_series=True omits nested series folder in ZIP
        prev = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [903], "format_mode": "prefer_epub", "merge_series": True},
        )
        assert prev.status_code == 200
        assert prev.json()["path"] == "魔法作者/魔法物语_903.txt"

        # Expand series on batch add_tags updates remaining 2 chapters (902, 903)
        tag_res = client.post(
            "/api/novels/batch",
            json={
                "operation": "add_tags",
                "scope": {"novel_ids": [903]},
                "tags": ["全卷标签"],
                "expand_series": True,
            },
        )
        assert tag_res.status_code == 200
        assert tag_res.json() == {"matched": 2, "affected": 2}

        # Enqueue & run batch_export with merge_series=True
        ctx = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            file_storage=app.state.file_storage,
            exports_dir=str(exports_dir),
            source_service=app.state.source_service,
            task_id=55,
        )
        export_res = asyncio.run(
            batch_export(
                BatchExportArgs(
                    novel_ids=[903, 100],
                    format_mode="prefer_epub",
                    merge_series=True,
                ),
                ctx,
            )
        )
        assert "共 2 篇" in export_res.summary
        out_zip = exports_dir / "batch_export_55.zip"
        assert out_zip.is_file()
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            assert "短篇作者/独立短篇_100.txt" in names
            assert "魔法作者/魔法物语_903.txt" in names

        # Expand series delete removes remaining chapters (902, 903) of series 900 when only rep 903 is selected
        del_res = client.post(
            "/api/novels/batch",
            json={
                "operation": "delete",
                "scope": {"novel_ids": [903]},
                "expand_series": True,
            },
        )
        assert del_res.status_code == 200
        assert del_res.json() == {"matched": 2, "affected": 2}
        assert client.get("/api/novels/count").json()["total"] == 3  # solo 100 + unfolded local (11, 12)
