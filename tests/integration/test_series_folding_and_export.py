"""Integration tests for series folding, chapter drilldown, series actions, and merged export."""

from __future__ import annotations

import asyncio
import io
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from tests.conftest import FakePixivClient
from tests.factories import make_image_bytes, make_local_novel, make_test_app, seed_novels

from copixiv.core.draft import build_novel
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.core.naming import build_path
from copixiv.db import delta as engine_delta
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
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


def _write_txt(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _seed_series_fixture(committed_session_factory, download_dir: Path) -> dict[str, Any]:
    t1, t2, t3 = (datetime(2025, m, 10, 12, 0, tzinfo=UTC) for m in (1, 2, 3))
    specs = [
        (901, "序章", 900, 1, 1000, 50, 200, t1, ["奇幻", "序"], "第一章正文。\n[uploadedimage:1]"),
        (902, "第二章 冒险", 900, 2, 2000, 800, 9000, t2, ["主线"], "第二章正文内容。"),
        (903, "番外篇", 900, None, 500, 120, 400, t3, ["奇幻", "番外"], "番外篇正文。"),
        (100, "独立短篇", None, None, 300, 30, 100, t1, ["日常"], "独立短篇正文。"),
    ]
    drafts = []
    ch_paths: list[Path] = []
    for nid, title, sid, idx, cc, likes, views, ct, tags, body in specs:
        p = _write_txt(
            Path(
                build_path(
                    nid,
                    title,
                    str(download_dir),
                    source=SOURCE_PIXIV,
                    series_id=sid,
                    series_name="魔法物语" if sid else None,
                    series_index=idx,
                )
            ),
            body,
        )
        if sid:
            ch_paths.append(p)
        d = build_novel(
            id=nid,
            title=title,
            author_id=77 if sid else 88,
            author_name="魔法作者" if sid else "短篇作者",
            series_id=sid,
            series_name="魔法物语" if sid else None,
            series_index=idx,
            char_count=cc,
            likes=likes,
            views=views,
            create_time=ct,
            tags=tags,
            download_dir=str(download_dir),
        )
        drafts.append(replace(d, path=str(p), has_epub=(nid == 901), file_missing=False))

    png = make_image_bytes("PNG", (40, 100, 180))
    cover, img = download_dir / "_tmp" / "901_c_cover.png", download_dir / "_tmp" / "901_u_1.png"
    cover.parent.mkdir(parents=True, exist_ok=True)
    cover.write_bytes(png)
    img.write_bytes(png)
    assert (
        EpubBuilder()
        .create_epub(drafts[0], cover_path=cover, image_map={"1": img}, allow_missing_images=True)
        .written
    )

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        er = EntityResolver(uow.session)
        local_aid = er.resolve_author(SOURCE_LOCAL, "local_auth", name="本地作者")
        local_sid = er.resolve_series(SOURCE_LOCAL, "local_ser", name="本地系列书", author_id=local_aid)
        esj_aid = er.resolve_author(SOURCE_ESJ, "uid:500", name="ESJ作者")
        esj_sid = er.resolve_series(SOURCE_ESJ, "500", name="ESJ奇幻录", author_id=esj_aid)

        seed_novels(uow, drafts)
        uow.session.get(models.Novel, 903).is_favourite = True  # type: ignore[union-attr]

        for nid, title, idx, likes, views, cc, tag in (
            (11, "本地一", 1, 10, 20, 100, "本土"),
            (12, "本地二", 2, 25, 50, 200, "日常"),
        ):
            p = _write_txt(
                Path(
                    build_path(
                        nid,
                        title,
                        str(download_dir),
                        source=SOURCE_LOCAL,
                        series_id=local_sid,
                        series_name="本地系列书",
                        series_index=idx,
                    )
                ),
                f"本地第{idx}章",
            )
            uow.session.add(
                make_local_novel(
                    nid,
                    title=title,
                    author_id=local_aid,
                    series_id=local_sid,
                    series_index=idx,
                    path=str(p),
                    likes=likes,
                    views=views,
                    char_count=cc,
                    tags=[tag],
                )
            )

        for nid, title, idx, likes, views, cc, ct, tag in (
            (21, "ESJ第一章", 1, 40, 400, 600, t1, "异世界"),
            (22, "ESJ第二章", 2, 80, 900, 900, t2, "魔法"),
        ):
            p = _write_txt(
                Path(
                    build_path(
                        nid,
                        title,
                        str(download_dir),
                        source=SOURCE_ESJ,
                        series_id=esj_sid,
                        series_name="ESJ奇幻录",
                        series_index=idx,
                    )
                ),
                f"ESJ第{idx}章正文。",
            )
            uow.session.add(
                models.Novel(
                    id=nid,
                    title=title,
                    author_id=esj_aid,
                    series_id=esj_sid,
                    series_index=idx,
                    path=str(p),
                    likes=likes,
                    views=views,
                    char_count=cc,
                    create_time=ct,
                    tags=[tag],
                    source=SOURCE_ESJ,
                    source_key=f"500/{nid}",
                )
            )
        uow.session.flush()
        engine_delta.record_novel_upserts(uow.session, [11, 12, 21, 22])

    return {"local_sid": local_sid, "esj_sid": esj_sid, "pixiv_dir": ch_paths[0].parent, "ch_paths": ch_paths}


def test_series_folding_drilldown_and_actions(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seeded = _seed_series_fixture(committed_session_factory, tmp_path / "download")
    local_sid = seeded["local_sid"]
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # Default folding: ESJ folded (1), Pixiv unfolded (4), Local unfolded (2) -> 7
        assert client.get("/api/novels/count").json()["total"] == 7
        by_id = {
            n["id"]: n
            for n in client.get("/api/novels", params={"order_by": "id", "order_direction": "DESC"}).json()[
                "novels"
            ]
        }
        assert set(by_id) == {903, 902, 901, 100, 11, 12, 22}
        assert (by_id[22]["is_series"], by_id[22]["chapter_count"], by_id[22]["external_url"]) == (
            True,
            2,
            "https://www.esjzone.cc/detail/500.html",
        )
        assert all(not by_id[i]["is_series"] for i in (901, 902, 903, 11, 12))
        assert [
            n["id"] for n in client.get("/api/novels", params={"source_key": "901"}).json()["novels"]
        ] == [901]
        assert [
            n["id"] for n in client.get("/api/novels", params={"source_key": "500"}).json()["novels"]
        ] == [22]

        # Non-folding config change must NOT rebuild Rust engine; fold toggle MUST rebuild.
        rebuilds: list[str] = []
        eng = app.state.query_engine
        orig_build, orig_swap = qe_sync.build_engine_from_store, eng.swap_from_staging
        monkeypatch.setattr(
            qe_sync,
            "build_engine_from_store",
            lambda *a, **kw: (rebuilds.append("b"), orig_build(*a, **kw))[1],
        )
        monkeypatch.setattr(
            eng, "swap_from_staging", lambda *a, **kw: (rebuilds.append("s"), orig_swap(*a, **kw))[1]
        )
        assert (
            client.put("/api/sources/pixiv/config", json={"config": {"min_interval": 2.5}}).status_code == 200
        )
        assert rebuilds == []

        assert (
            client.put("/api/sources/esj/config", json={"config": {"fold_series": False}}).status_code == 200
        )
        assert eng.wait_for_rebuild(timeout=10.0)
        assert len(rebuilds) >= 1
        assert [
            c["id"]
            for c in client.get(
                "/api/novels", params={"source": "esj", "order_by": "id", "order_direction": "ASC"}
            ).json()["novels"]
        ] == [21, 22]
        assert (
            client.put("/api/sources/esj/config", json={"config": {"fold_series": True}}).status_code == 200
        )

        # Fold Pixiv & Local -> 4 cards total
        assert (
            client.put("/api/sources/pixiv/config", json={"config": {"fold_series": True}}).status_code == 200
        )
        assert (
            client.put("/api/sources/local/config", json={"config": {"fold_series": True}}).status_code == 200
        )
        assert client.get("/api/novels/count").json()["total"] == 4
        cards = {
            n["id"]: n
            for n in client.get("/api/novels", params={"order_by": "id", "order_direction": "DESC"}).json()[
                "novels"
            ]
        }
        pcard = cards[903]
        assert (
            pcard["title"],
            pcard["is_series"],
            pcard["chapter_count"],
            pcard["like"],
            pcard["view"],
            pcard["text"],
            pcard["has_epub"],
            pcard["is_favourite"],
        ) == ("魔法物语", True, 3, 800, 9000, 3500, True, True)
        assert pcard["tags"] == ["主线", "奇幻", "序", "番外"]
        assert pcard["external_url"] == "https://www.pixiv.net/novel/series/900"

        # Drilldown & source_key hit
        assert [
            c["id"]
            for c in client.get(
                "/api/novels", params={"series_id": 900, "order_by": "id", "order_direction": "ASC"}
            ).json()["novels"]
        ] == [901, 902, 903]
        assert [
            n["id"] for n in client.get("/api/novels", params={"source_key": "900"}).json()["novels"]
        ] == [903]

        # On-demand series TXT/EPUB download & single-chapter EPUB
        txt = client.get("/api/novels/series/900/download", params={"format": "txt"}).text
        assert txt.index("序章") < txt.index("第二章 冒险") < txt.index("番外篇")
        for fmt in ("epub", "prefer_epub"):
            r = client.get("/api/novels/series/900/download", params={"format": fmt})
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                assert {
                    "EPUB/ch_0001.xhtml",
                    "EPUB/ch_0002.xhtml",
                    "EPUB/ch_0003.xhtml",
                    "EPUB/images/c0001_1.jpg",
                } <= set(zf.namelist())
        assert (
            client.get("/api/novels/901/download", params={"format": "epub"}).headers["content-type"]
            == "application/epub+zip"
        )
        assert all(p.is_file() for p in seeded["ch_paths"])

        # Favourite toggle, PATCH policy, sync, delete, and unfold local
        assert client.post("/api/novels/series/900/favourite").status_code == 204
        with committed_session_factory() as s:
            assert set(
                s.execute(select(models.Novel.is_favourite).where(models.Novel.series_id == 900)).scalars()
            ) == {False}
        assert client.patch("/api/novels/series/900", json={"title": "Blocked"}).status_code == 400
        assert client.patch("/api/novels/series/900", json={"tags": ["奇幻", "重构新标签"]}).json()[
            "tags"
        ] == ["奇幻", "重构新标签"]
        pl = client.patch(
            f"/api/novels/series/{local_sid}", json={"title": "重命名本地合集", "tags": ["本地更新"]}
        ).json()
        assert (pl["title"], pl["series_name"], pl["tags"]) == (
            "重命名本地合集",
            "重命名本地合集",
            ["本地更新"],
        )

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
        app.state.source_registry.get(SOURCE_PIXIV).set_client(fake)
        synced = client.post("/api/novels/series/900/sync").json()
        assert (synced["id"], synced["chapter_count"], synced["like"]) == (904, 4, 999)

        assert client.delete("/api/novels/series/900").status_code == 204
        assert not seeded["pixiv_dir"].exists()
        assert (
            client.put("/api/sources/local/config", json={"config": {"fold_series": False}}).status_code
            == 200
        )
        assert [
            c["id"]
            for c in client.get(
                "/api/novels", params={"source": "local", "order_by": "id", "order_direction": "ASC"}
            ).json()["novels"]
        ] == [11, 12]


def test_batch_expand_series_and_merge_export_zip(committed_session_factory, tmp_path: Path):
    esj_sid = _seed_series_fixture(committed_session_factory, tmp_path / "download")["esj_sid"]
    app = make_test_app(committed_session_factory, tmp_path)
    exports_dir = Path(app.state.config.exports_dir)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post(
            "/api/novels/batch",
            json={
                "operation": "add_tags",
                "scope": {"novel_ids": [901], "series_ids": [esj_sid]},
                "tags": ["混源批量标签"],
            },
        ).json() == {"matched": 3, "affected": 3}
        with committed_session_factory() as s:
            tmap = {
                int(i): list(t or [])
                for i, t in s.execute(
                    select(models.Novel.id, models.Novel.tags).where(
                        models.Novel.id.in_([901, 902, 903, 21, 22])
                    )
                )
            }
            assert all("混源批量标签" in tmap[i] for i in (901, 21, 22))
            assert all("混源批量标签" not in tmap[i] for i in (902, 903))

        assert (
            client.post(
                "/api/novels/batch-export/preview",
                json={"novel_ids": [901], "format_mode": "prefer_epub", "merge_series": True},
            ).json()["path"]
            == "魔法作者/魔法物语/#1_序章_901.epub"
        )
        assert (
            client.post(
                "/api/novels/batch-export/preview",
                json={"series_ids": [esj_sid], "format_mode": "prefer_epub", "merge_series": True},
            ).json()["path"]
            == "ESJ作者/ESJ奇幻录_22.txt"
        )

        ctx1 = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            file_storage=app.state.file_storage,
            exports_dir=str(exports_dir),
            source_service=app.state.source_service,
            task_id=54,
        )
        assert (
            "共 2 篇"
            in asyncio.run(
                batch_export(
                    BatchExportArgs(
                        novel_ids=[901], series_ids=[esj_sid], format_mode="prefer_epub", merge_series=True
                    ),
                    ctx1,
                )
            ).summary
        )
        with zipfile.ZipFile(exports_dir / "batch_export_54.zip") as zf:
            assert {"魔法作者/魔法物语/#1_序章_901.epub", "ESJ作者/ESJ奇幻录_22.txt"} <= set(zf.namelist())
            esj_text = zf.read("ESJ作者/ESJ奇幻录_22.txt").decode("utf-8")
            assert "ESJ第1章正文。" in esj_text
            assert "ESJ第2章正文。" in esj_text

        assert client.post(
            "/api/novels/batch",
            json={"operation": "delete", "scope": {"novel_ids": [901], "series_ids": [esj_sid]}},
        ).json() == {"matched": 3, "affected": 3}

        assert (
            client.put("/api/sources/pixiv/config", json={"config": {"fold_series": True}}).status_code == 200
        )
        assert (
            client.post(
                "/api/novels/batch-export/preview",
                json={"series_ids": [900], "format_mode": "prefer_epub", "merge_series": True},
            ).json()["path"]
            == "魔法作者/魔法物语_903.txt"
        )
        assert client.post(
            "/api/novels/batch",
            json={"operation": "add_tags", "scope": {"series_ids": [900]}, "tags": ["全卷标签"]},
        ).json() == {"matched": 2, "affected": 2}
        ctx2 = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            file_storage=app.state.file_storage,
            exports_dir=str(exports_dir),
            source_service=app.state.source_service,
            task_id=55,
        )
        assert (
            "共 2 篇"
            in asyncio.run(
                batch_export(
                    BatchExportArgs(
                        novel_ids=[100], series_ids=[900], format_mode="prefer_epub", merge_series=True
                    ),
                    ctx2,
                )
            ).summary
        )
        with zipfile.ZipFile(exports_dir / "batch_export_55.zip") as zf:
            assert {"短篇作者/独立短篇_100.txt", "魔法作者/魔法物语_903.txt"} <= set(zf.namelist())
        assert client.post(
            "/api/novels/batch", json={"operation": "delete", "scope": {"series_ids": [900]}}
        ).json() == {"matched": 2, "affected": 2}
        assert client.get("/api/novels/count").json()["total"] == 3
