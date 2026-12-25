"""Integration tests: FastAPI middleware, route contracts, error mapping, and AccountPool reload."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import DEFAULT_TEST_DB_URL
from tests.factories import make_local_novel, make_test_app, seed_novels

from copixiv.app import create_app
from copixiv.config import AppConfig, ServerConfig
from copixiv.core.draft import build_novel
from copixiv.db import models
from copixiv.db.engine import create_database_engine
from copixiv.db.novel_snapshot import PgSnapshotStore
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.middleware import AllowedCidrMiddleware, HostValidationMiddleware


def test_security_middlewares_cidr_host_and_csrf(db_session_factory, tmp_path: Path):
    app = make_test_app(
        db_session_factory,
        tmp_path,
        allowed_cidrs=["127.0.0.0/8", "::1/128", "10.144.0.0/16"],
        allowed_hosts=["nas.local"],
    )
    with TestClient(app, base_url="http://localhost") as client:
        for host, status in (
            ("evil.example", 400),
            ("8.8.8.8", 400),
            ("10.144.1.5", 200),
            ("nas.local", 200),
        ):
            assert client.get("/api/novels", headers={"Host": host}).status_code == status
        assert (
            client.options(
                "/api/novels",
                headers={
                    "Host": "evil.example",
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "GET",
                },
            ).status_code
            == 400
        )
        assert client.get("/api/novels/999999/download").status_code == 404
        assert client.get("/api/novels/export/999999/download").status_code == 404

        for hdrs in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            assert (
                client.post(
                    "/api/tag-preferences", json={"tag": "csrf_test", "preference": "blocked"}, headers=hdrs
                ).status_code
                == 403
            )
        assert (
            client.post(
                "/api/tag-preferences",
                json={"tag": "csrf_ok", "preference": "blocked"},
                headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"},
            ).status_code
            == 200
        )

    async def _asgi() -> tuple[int, int, int]:
        async def _ok(_s, _r, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})

        async def _recv():
            return {"type": "http.request"}

        async def _call(mw, scope) -> int:
            sent: list[dict] = []
            await mw(scope, _recv, lambda m: _append(sent, m))
            return sent[0]["status"]

        async def _append(lst, m):
            lst.append(m)

        dup = await _call(
            HostValidationMiddleware(_ok),
            {"type": "http", "headers": [(b"host", b"localhost"), (b"host", b"evil.example")]},
        )
        cmw = AllowedCidrMiddleware(_ok, allowed_cidrs=["127.0.0.0/8", "10.144.0.0/16"])
        blk = await _call(cmw, {"type": "http", "client": ("198.51.100.7", 1), "headers": []})
        et = await _call(cmw, {"type": "http", "client": ("::ffff:10.144.2.9", 1), "headers": []})
        return dup, blk, et

    assert asyncio.run(_asgi()) == (400, 403, 200)


def test_novels_query_validation_and_patch_policy(db_session_factory, uow: SqlUnitOfWork, tmp_path: Path):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=4242, title="PixivBook", author_id=7, author_name="Auth7", download_dir=str(tmp_path)
                )
            ],
        )
    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        assert client.get("/api/novels", params={"author_id": "notanint"}).status_code == 422
        assert client.get("/api/novels", params={"cursor": "[]"}).status_code == 400
        assert client.get("/api/novels", params={"order_by": "invalid_col"}).status_code == 422
        assert client.patch("/api/novels/4242", json={"author_id": 99}).status_code == 400


def test_scheduled_tasks_lifecycle_notify_and_legacy_cron(db_session_factory, tmp_path: Path):
    uow = SqlUnitOfWork(db_session_factory)
    with uow.begin():
        leg = models.ScheduledTask(
            name="legacy", task="check_epub", cron="invalid cron", params={"old": 1}, is_enabled=False
        )
        uow.session.add(leg)
        uow.session.flush()
        leg_id = leg.id

    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        assert any(r["id"] == leg_id for r in client.get("/api/tasks/scheduled").json())
        created = client.post(
            "/api/tasks/scheduled",
            json={
                "name": "s1",
                "task": "source_fetch",
                "cron": "0 3 * * *",
                "params": {"refs": ["pixiv:12345"]},
                "is_enabled": False,
                "notify": False,
            },
        ).json()
        tid = created["id"]
        assert created["notify"] is False

        # Switching task func clears old params while preserving notify=False
        sw = client.put(f"/api/tasks/scheduled/{tid}", json={"task": "check_epub"}).json()
        assert (sw["task"], sw["params"], sw["notify"]) == ("check_epub", None, False)
        assert client.put(f"/api/tasks/scheduled/{tid}", json={"notify": True}).json()["notify"] is True
        assert client.put(f"/api/tasks/scheduled/{tid}", json={"cron": "15 4 * * *"}).json()["notify"] is True
        assert client.delete(f"/api/tasks/scheduled/{tid}").status_code == 204


def test_credentials_validation_masking_and_reorder_reloads(
    db_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = make_test_app(db_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert (
            client.post(
                "/api/sources/pixiv/credentials",
                json={
                    "name": "blank",
                    "kind": "refresh_token",
                    "secret": {"refresh_token": "   "},
                    "valid": True,
                },
            ).status_code
            == 400
        )
        d1 = client.post(
            "/api/sources/pixiv/credentials",
            json={
                "name": "acc1",
                "kind": "refresh_token",
                "secret": {"refresh_token": "  tok_abcdef1234  "},
                "valid": True,
                "meta": {"premium": False, "is_follow": False},
            },
        ).json()
        d2 = client.post(
            "/api/sources/pixiv/credentials",
            json={
                "name": "acc2",
                "kind": "refresh_token",
                "secret": {"refresh_token": "tok_secret9999"},
                "valid": True,
                "meta": {"premium": True, "is_follow": True},
            },
        ).json()
        assert d1["secret"]["refresh_token"] == "****1234"
        assert d2["secret"]["refresh_token"] == "****9999"
        assert (
            client.put(
                f"/api/sources/pixiv/credentials/{d1['id']}", json={"secret": {"refresh_token": "   "}}
            ).status_code
            == 400
        )
        assert (
            client.put(
                f"/api/sources/pixiv/credentials/{d1['id']}", json={"secret": {"refresh_token": ""}}
            ).json()["secret"]["refresh_token"]
            == "****1234"
        )

        client.put(f"/api/sources/pixiv/credentials/{d1['id']}", json={"meta": {"is_follow": True}})
        pool = app.state.source_registry.get("pixiv").account_pool
        assert {a.username: a.token_info.follow for a in pool.accounts} == {
            "acc1": True,
            "acc2": False,
        }

        reloads: list[list[dict[str, object]]] = []
        monkeypatch.setattr(pool, "reload_from_tokens", lambda t: reloads.append(t))
        assert (
            client.post("/api/sources/pixiv/credentials/reorder", json=[d2["id"], d1["id"]]).status_code
            == 200
        )
        assert len(reloads) == 1
        assert [row["name"] for row in reloads[0]] == ["acc2", "acc1"]
        monkeypatch.undo()
        assert client.delete(f"/api/sources/pixiv/credentials/{d2['id']}").status_code == 204
        assert [a.username for a in pool.accounts] == ["acc1"]


def test_lifespan_defers_runtime_init_and_cleans_up_resources(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = make_test_app(committed_session_factory, tmp_path)
    assert hasattr(app.state, "config")
    assert not hasattr(app.state, "http_manager")
    assert not hasattr(app.state, "query_engine")
    detached: list[bool] = []
    orig_detach = PgSnapshotStore.detach_runtime
    monkeypatch.setattr(
        PgSnapshotStore, "detach_runtime", lambda self: (detached.append(True), orig_detach(self))[1]
    )
    with TestClient(app, base_url="http://localhost"):
        gc = app.state.http_manager.get_global_client()
        assert not gc.is_closed
        assert app.state.query_engine.ready()
    assert gc.is_closed
    assert detached == [True]

    test_db_url = os.environ.get("COPIXIV_TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
    eng = create_database_engine(test_db_url)
    disposed: list[bool] = []
    orig_disp = eng.dispose
    monkeypatch.setattr(eng, "dispose", lambda: (disposed.append(True), orig_disp())[1])
    monkeypatch.setattr("copixiv.lifespan.create_database_engine", lambda _u: eng)
    owned = create_app(
        config=AppConfig(
            database_url=test_db_url, data_dir=str(tmp_path), server=ServerConfig(allowed_hosts=["localhost"])
        ),
        log_dir=str(tmp_path / "logs"),
        skip_init_db=True,
        mount_spa=False,
        run_background_tasks=False,
    )
    with TestClient(owned, base_url="http://localhost"):
        assert owned.state.engine is eng
    assert disposed == [True]


def test_integrity_errors_map_to_chinese_400(db_session_factory, tmp_path: Path):
    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        for url, payload, msg in (
            (
                "/api/sources/pixiv/credentials",
                {
                    "name": "dup_acc",
                    "kind": "refresh_token",
                    "secret": {"refresh_token": "tok_dup_1234"},
                    "valid": True,
                    "meta": {"premium": False},
                },
                "同名账号已存在",
            ),
            (
                "/api/tag-preferences",
                {"tag": "dup_tag", "preference": "favourite", "sort_index": 0},
                "该标签偏好已存在",
            ),
            ("/api/tag-aliases/batch", {"sources": ["dup_src"], "target": "dup_tgt"}, "该标签别名已存在"),
        ):
            assert client.post(url, json=payload).status_code == 200
            dup = client.post(url, json=payload)
            assert dup.status_code == 400
            assert msg in dup.json()["detail"]


def test_tasks_history_cancel_logs_and_uniform_204_deletes(db_session_factory, tmp_path: Path):
    now = datetime.now(UTC)
    uow = SqlUnitOfWork(db_session_factory)
    with uow.begin():
        pending = models.TaskHistory(name="p", task_func="source_fetch", status="pending", start_time=now)
        done = models.TaskHistory(
            name="d",
            task_func="check_epub",
            arguments={"dry_run": False},
            status="success",
            start_time=now,
            result={"summary": "完成", "log": "line 1\nline 2"},
        )
        uow.session.add_all(
            [pending, done, models.SearchHistory(type="keyword", value="clear_me", timestamp=now)]
        )
        uow.session.flush()
        pid, did = pending.id, done.id

    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        methods = {m["name"]: m for m in client.get("/api/tasks/methods").json()}
        assert "novel_fetch" not in methods
        assert "refetch_missing_source" not in methods
        assert methods["fix_series_index"]["default_notify"] is False
        assert methods["novel_follow"]["default_notify"] is True
        assert client.post(f"/api/tasks/history/{pid}/cancel").json() == {
            "task_id": pid,
            "status": "cancelled",
        }
        assert client.post("/api/tasks/history/999999/cancel").status_code == 404
        items = {i["id"]: i for i in client.get("/api/tasks/history?limit=50&offset=0").json()["items"]}
        assert items[did]["has_log"] is True
        assert items[pid]["result"] == {"summary": "任务已手动取消"}
        assert client.get(f"/api/tasks/history/{did}/log").json() == {"id": did, "log": "line 1\nline 2"}
        assert client.get(f"/api/tasks/history/{pid}/log").status_code == 404

        pref_id = client.post(
            "/api/tag-preferences", json={"tag": "tmp", "preference": "blocked", "sort_index": 0}
        ).json()["id"]
        assert client.delete(f"/api/tag-preferences/{pref_id}").status_code == 204
        assert (
            client.post("/api/tag-aliases/batch", json={"sources": ["s1"], "target": "t1"}).status_code == 200
        )
        assert (
            client.put(
                "/api/tag-aliases/groups", json={"old_target": "t1", "target": "t2", "sources": ["s1"]}
            ).json()[0]["target"]
            == "t2"
        )
        assert client.delete("/api/tag-aliases/groups", params={"target": "t2"}).status_code == 204
        assert client.delete("/api/search-history").status_code == 204


def test_failed_novels_list_join_removed_endpoints_and_batch_contracts(
    db_session_factory, uow: SqlUnitOfWork, tmp_path: Path
):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=501, title="PixivBook", author_id=7, author_name="Auth7", download_dir=str(tmp_path)
                )
            ],
        )
        uow.session.add(make_local_novel(1501, title="LocalBook", author_id=7, path=str(tmp_path / "l.txt")))
        repo = FailedNovelRepository(uow.session)
        repo.record("pixiv", "501", "network timeout", title=None)
        repo.record("pixiv", "502", "not found", title="Explicit Title")

    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        data = client.get("/api/failed-novels").json()
        assert [i["source_key"] for i in data["items"]] == ["501", "502"]
        assert data["items"][0]["title"] == "PixivBook"
        assert "novel_id" not in data["items"][0]
        assert client.post(f"/api/failed-novels/{data['items'][0]['id']}/reset-count").status_code == 204
        assert client.post("/api/failed-novels/reset-count").status_code == 204
        assert client.get("/api/failed-novels/count").status_code == 404
        assert client.delete("/api/failed-novels/501").status_code == 404
        assert client.delete("/api/failed-novels").status_code == 405

        assert (
            client.post(
                "/api/novels/batch", json={"operation": "add_tags", "scope": {"novel_ids": []}, "tags": ["t"]}
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/novels/batch-metadata", json={"scope": {"novel_ids": []}, "apply": False}
            ).status_code
            == 400
        )
        assert client.post("/api/novels/batch-export", json={"novel_ids": []}).status_code == 400
        assert client.post(
            "/api/novels/batch",
            json={"operation": "add_tags", "scope": {"novel_ids": [501, 501]}, "tags": ["batch_ok"]},
        ).json() == {"matched": 1, "affected": 1}
        assert client.post(
            "/api/novels/batch-metadata", json={"scope": {"novel_ids": [1501, 501, 501]}, "apply": False}
        ).json() == {"matched": 2, "applicable": 1, "skipped": 1, "affected": 0}
        assert (
            client.post(
                "/api/novels/batch-export/preview", json={"novel_ids": [501], "naming_template": "{title}"}
            ).status_code
            == 400
        )
        assert client.post("/api/novels/batch-export/preview", json={"novel_ids": [501]}).json() == {
            "path": "Auth7/PixivBook_501.txt"
        }
        assert (
            client.post("/api/novels/batch-export", json={"novel_ids": [501, 1501, 501]}).json()["matched"]
            == 2
        )


def test_novels_exclude_tags_favourite_tags_alias_resolution_and_upload_tags(
    db_session_factory,
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    from sqlalchemy import select
    from tests.factories import make_minimal_epub

    from copixiv.features.tags.repo import SQLAlchemyTagRepository

    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=7101,
                    title="YuriScifi",
                    author_id=7,
                    author_name="Auth7",
                    tags=["百合", "科幻"],
                    download_dir=str(tmp_path),
                ),
                build_novel(
                    id=7102,
                    title="YuriDaily",
                    author_id=7,
                    author_name="Auth7",
                    tags=["百合", "日常"],
                    download_dir=str(tmp_path),
                ),
                build_novel(
                    id=7103,
                    title="OnlyFantasy",
                    author_id=7,
                    author_name="Auth7",
                    tags=["奇幻"],
                    download_dir=str(tmp_path),
                ),
            ],
        )
        tag_repo = SQLAlchemyTagRepository(uow.session)
        tag_repo.create_alias({"source": "old_yuri", "target": "百合"})
        tag_repo.create_alias({"source": "old_scifi", "target": "科幻"})

    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        # 1. Alias resolution on tags & exclude_tags across all 4 query endpoints
        r_list = client.get(
            "/api/novels",
            params={"tags": ["old_yuri"], "exclude_tags": ["old_scifi"], "order_by": "id"},
        )
        assert r_list.status_code == 200
        assert [n["id"] for n in r_list.json()["novels"]] == [7102]
        assert (
            client.get(
                "/api/novels/count",
                params={"tags": ["old_yuri"], "exclude_tags": ["old_scifi"]},
            ).json()["total"]
            == 1
        )
        assert client.get(
            "/api/novels/ids",
            params={"tags": ["old_yuri"], "exclude_tags": ["old_scifi"]},
        ).json() == {"novel_ids": [7102], "series_ids": [], "total": 1}
        assert client.post(
            "/api/novels/match-ids",
            json={
                "novel_ids": [7101, 7102, 7103],
                "tags": ["old_yuri"],
                "exclude_tags": ["old_scifi"],
            },
        ).json() == {"matching_novel_ids": [7102], "matching_series_ids": []}

        # Canonical tag ("百合") recorded in search_history, not raw alias "old_yuri"
        with uow.begin(read_only=True):
            hist = uow.session.execute(select(models.SearchHistory.type, models.SearchHistory.value)).all()
            assert ("tags", "百合") in hist
            assert ("tags", "old_yuri") not in hist

        # 2. only_favourite_tags=true with ZERO favourite tags returns 0 across all 4 endpoints
        assert client.get("/api/novels", params={"only_favourite_tags": "true"}).json()["novels"] == []
        assert client.get("/api/novels/count", params={"only_favourite_tags": "true"}).json()["total"] == 0
        assert client.get("/api/novels/ids", params={"only_favourite_tags": "true"}).json() == {
            "novel_ids": [],
            "series_ids": [],
            "total": 0,
        }
        assert client.post(
            "/api/novels/match-ids",
            json={"novel_ids": [7101, 7102, 7103], "only_favourite_tags": True},
        ).json() == {"matching_novel_ids": [], "matching_series_ids": []}

        # 3. With favourite tags configured, only_favourite_tags matches union and honors exclude_tags
        assert (
            client.post("/api/tag-preferences", json={"tag": "日常", "preference": "favourite"}).status_code
            == 200
        )
        assert (
            client.post("/api/tag-preferences", json={"tag": "奇幻", "preference": "favourite"}).status_code
            == 200
        )
        fav_list = client.get(
            "/api/novels",
            params={"only_favourite_tags": "true", "order_by": "id", "order_direction": "ASC"},
        ).json()
        assert [n["id"] for n in fav_list["novels"]] == [7102, 7103]
        assert (
            client.get(
                "/api/novels/count",
                params={"only_favourite_tags": "true", "exclude_tags": ["奇幻"]},
            ).json()["total"]
            == 1
        )

        # 4. POST /api/library/uploads accepts multipart tags + extracts EPUB <dc:subject> + resolves aliases
        opf = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            b"<dc:title>UploadTagged</dc:title>"
            b"<dc:creator>UpAuth</dc:creator>"
            b"<dc:subject>old_scifi</dc:subject>"
            b"</metadata>"
            b'<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            b'<spine><itemref idref="c1"/></spine>'
            b"</package>"
        )
        epub_bytes = make_minimal_epub(
            opf_xml=opf,
            chapters={"OEBPS/ch1.xhtml": "<html><body><p>本地上传标签测试正文</p></body></html>".encode()},
        )
        upload_resp = client.post(
            "/api/library/uploads",
            files=[("files", ("upload_tagged.epub", epub_bytes, "application/epub+zip"))],
            data={"tags": "sci-fi sf, old_yuri，校园"},
        )
        assert upload_resp.status_code == 200
        up_data = upload_resp.json()
        assert up_data["created"] == 1
        uploaded_id = up_data["results"][0]["novel_id"]
        with uow.begin(read_only=True):
            uploaded_row = uow.session.get(models.Novel, uploaded_id)
            assert uploaded_row is not None
            assert uploaded_row.tags == ["sci-fi sf", "校园", "百合", "科幻"]
