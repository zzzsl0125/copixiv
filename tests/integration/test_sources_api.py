"""Integration tests for ``/api/sources``, source toggling/hot-reload, and multi-source services."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.conftest import FakePixivClient
from tests.factories import make_local_novel, make_pixiv_webview, make_test_app, seed_novels

from copixiv.core.draft import build_novel
from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.service import delete_author
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.ingest.asset_pipeline import NovelAssetPipeline
from copixiv.features.novels.use_cases.discovery import fetch_special_follow_novels, retry_failed_novels
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.sources.service import SourceService
from copixiv.features.tags.repo import SQLAlchemyTagRepository
from copixiv.features.tags.resolver import TagAliasResolver
from copixiv.pixiv.account import PIXIV_AUTH_URL
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceHttpManager, SourceRegistry
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.maintenance.series import FixSeriesIndexArgs, fix_series_index
from copixiv.tasks.novels import author_special_follow


class _RecordingPixivClient(FakePixivClient):
    def __init__(self) -> None:
        super().__init__()
        self.follow_rules: list[dict[str, bool]] = []
        self.max_concurrency: int = 5

    def reconfigure(self, *, max_concurrency: int | None = None) -> None:
        if max_concurrency is not None:
            self.max_concurrency = max(1, int(max_concurrency))

    @asynccontextmanager
    async def account_rule(self, **kwargs):
        self.follow_rules.append({k: bool(v) for k, v in kwargs.items()})
        yield self

    async def user_follow_delete(self, user_id: int) -> dict[str, Any]:
        self.calls.append(("user_follow_delete", user_id))
        self._maybe_raise("user_follow_delete", user_id)
        return {}


def _create_cred(client: TestClient, name: str, token: str, *, valid=True, premium=False, is_follow=False):
    resp = client.post(
        "/api/sources/pixiv/credentials",
        json={
            "name": name,
            "kind": "refresh_token",
            "secret": {"refresh_token": token},
            "valid": valid,
            "meta": {"premium": premium, "is_follow": is_follow},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_list_sources_seeded_manifests_and_credential_counts(committed_session_factory, tmp_path: Path):
    """``GET /api/sources`` returns seeded manifests, defaults, and credential counts."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        by_src = {i["source"]: i for i in client.get("/api/sources").json()}
        assert set(by_src) == {SOURCE_PIXIV, SOURCE_LOCAL, SOURCE_ESJ}
        assert (by_src[SOURCE_ESJ]["enabled"], by_src[SOURCE_ESJ]["config"]["fold_series"]) == (False, True)
        assert (by_src[SOURCE_PIXIV]["enabled"], by_src[SOURCE_PIXIV]["config"]["fold_series"]) == (
            True,
            False,
        )
        assert (by_src[SOURCE_LOCAL]["enabled"], by_src[SOURCE_LOCAL]["config"]["fold_series"]) == (
            True,
            False,
        )
        for s in by_src.values():
            assert "epub_policy" not in s["manifest"]
            assert "settings_schema" not in s["manifest"]
        assert by_src[SOURCE_PIXIV]["manifest"]["editable_fields"] == ["series_index", "tags", "create_time"]
        assert by_src[SOURCE_PIXIV]["manifest"]["credential_kinds"][0]["unique_meta_flags"] == ["is_follow"]
        assert set(by_src[SOURCE_PIXIV]["config"]) == {
            "proxy_mode",
            "proxy_url",
            "min_interval",
            "cooling_duration",
            "max_concurrency",
            "task_timeout_sec",
            "fold_series",
        }
        assert by_src[SOURCE_LOCAL]["manifest"]["editable_fields"] == [
            "title",
            "author_id",
            "series_id",
            "series_index",
            "tags",
            "create_time",
        ]
        assert set(by_src[SOURCE_LOCAL]["config"]) == {
            "parse_filename_metadata",
            "default_unknown_author",
            "fold_series",
        }

        _create_cred(client, "valid_acc", "tok_valid_1111", valid=True)
        _create_cred(client, "invalid_acc", "tok_invalid_2222", valid=False)
        px = {i["source"]: i for i in client.get("/api/sources").json()}[SOURCE_PIXIV]
        assert (px["credential_count"], px["valid_credential_count"]) == (2, 1)
        assert client.put("/api/sources/nonexistent/config", json={"enabled": False}).status_code == 404
        assert client.get("/api/sources/nonexistent/credentials").status_code == 404


def test_local_config_update_persists_and_controls_upload_metadata(committed_session_factory, tmp_path: Path):
    """Updating ``local`` settings persists to DB and controls filename/author parsing on upload."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        r1 = client.post(
            "/api/library/uploads",
            files=[("files", ("【作者X】默认解析.txt", b"\xe9\xbb\x98\xe8\xae\xa4", "text/plain"))],
        ).json()["results"][0]
        assert (r1["status"], r1["title"], r1["author_name"]) == ("created", "默认解析", "作者X")

        cfg = client.put(
            "/api/sources/local/config",
            json={"config": {"parse_filename_metadata": False, "default_unknown_author": "佚名"}},
        )
        assert cfg.status_code == 200
        assert cfg.json()["config"]["parse_filename_metadata"] is False
        with committed_session_factory() as s:
            row = s.get(models.SourceConfig, SOURCE_LOCAL)
            assert row is not None
            assert row.config["default_unknown_author"] == "佚名"

        r2 = client.post(
            "/api/library/uploads",
            files=[("files", ("【作者A】书名.txt", b"\xe6\xad\xa3\xe6\x96\x87", "text/plain"))],
        ).json()["results"][0]
        assert (r2["title"], r2["author_name"]) == ("【作者A】书名", "佚名")


def test_disable_local_source_blocks_upload_allows_offline_ops(committed_session_factory, tmp_path: Path):
    """Disabling ``local`` rejects new uploads (400) while browse/edit/download/export work."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        local_id = client.post(
            "/api/library/uploads",
            files=[("files", ("【原著】离线书.txt", "本地书正文".encode(), "text/plain"))],
        ).json()["results"][0]["novel_id"]
        assert client.put("/api/sources/local/config", json={"enabled": False}).json()["enabled"] is False

        blk = client.post("/api/library/uploads", files=[("files", ("new.txt", b"x", "text/plain"))])
        assert blk.status_code == 400
        assert "已禁用" in blk.json()["detail"]
        assert any(
            n["id"] == local_id
            for n in client.get("/api/novels", params={"source": "local"}).json()["novels"]
        )
        patched = client.patch(
            f"/api/novels/{local_id}", json={"title": "改名", "tags": ["本地"], "series_index": 3}
        ).json()
        assert (patched["title"], patched["tags"], patched["series_index"]) == ("改名", ["本地"], 3)
        assert "本地书正文" in client.get(f"/api/novels/{local_id}/download").text

        task_id = client.post("/api/novels/batch-export", json={"novel_ids": [local_id]}).json()["task_id"]
        ctx = TaskContext(
            uow=SqlUnitOfWork(committed_session_factory),
            file_storage=app.state.file_storage,
            exports_dir=str(app.state.config.exports_dir),
            task_id=task_id,
        )
        asyncio.run(batch_export(BatchExportArgs(novel_ids=[local_id]), ctx))
        assert (
            client.get(f"/api/novels/export/{task_id}/download")
            .headers["content-type"]
            .startswith("application/zip")
        )


def test_disable_pixiv_source_allows_offline_ops_blocks_network(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Disabling ``pixiv`` keeps offline ops working and prevents network/sync/repair calls."""
    dl = tmp_path / "download"
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=1001,
                    title="PixivBook1",
                    author_id=2001,
                    author_name="A",
                    series_id=3001,
                    series_name="S",
                    series_index=1,
                    download_dir=str(dl),
                ),
                build_novel(
                    id=1002,
                    title="PixivMissing",
                    author_id=2001,
                    author_name="A",
                    series_id=3001,
                    series_name="S",
                    series_index=None,
                    file_missing=True,
                    download_dir=str(dl),
                ),
            ],
        )
        pt = dl / "0000" / "PixivBook1_1001.txt"
        pt.parent.mkdir(parents=True, exist_ok=True)
        pt.write_text("Pixiv 离线正文内容", encoding="utf-8")
        uow.session.get(models.Novel, 1001).path = str(pt)  # type: ignore[union-attr]
        FailedNovelRepository(uow.session).record(SOURCE_PIXIV, "1003", "timeout", title="FailedPixiv")

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        pixiv_plugin = app.state.source_registry.get(SOURCE_PIXIV)
        net: list[Any] = []
        for fn in ("user_detail", "novel_series", "webview_novel"):
            monkeypatch.setattr(pixiv_plugin.client, fn, lambda *a, _fn=fn, **kw: net.append((_fn, a)))
        assert client.put("/api/sources/pixiv/config", json={"enabled": False}).json()["enabled"] is False

        assert {n["id"] for n in client.get("/api/novels").json()["novels"]} >= {1001, 1002}
        assert client.patch("/api/novels/1001", json={"tags": ["离线"], "series_index": 2}).status_code == 200
        assert client.patch("/api/novels/1001", json={"title": "Blocked"}).status_code == 400
        assert "Pixiv 离线正文内容" in client.get("/api/novels/1001/download").text
        failed_item = client.get("/api/failed-novels").json()["items"][0]
        assert failed_item["source_key"] == "1003"
        assert "novel_id" not in failed_item
        assert client.get("/api/novels/author/2001").status_code == 404
        assert client.get("/api/novels/series/3001").status_code == 405
        assert client.post("/api/novels/1001/sync").status_code == 400

        retry_res = asyncio.run(
            retry_failed_novels(
                ids=[failed_item["id"]],
                session_factory=committed_session_factory,
                file_storage=app.state.file_storage,
                image_downloader=None,
                source_service=app.state.source_service,
            )
        )
        assert "跳过 1 条" in retry_res.summary
        assert net == []
        with pytest.raises(ValidationError, match="已禁用"):
            asyncio.run(
                fix_series_index(
                    FixSeriesIndexArgs(),
                    TaskContext(
                        uow=SqlUnitOfWork(committed_session_factory),
                        source_service=app.state.source_service,
                    ),
                )
            )
        assert net == []


def test_pixiv_config_hot_reconfigure_closes_retired_clients(committed_session_factory, tmp_path: Path):
    """Updating Pixiv config hot-reconfigures Pool/Client/HttpManager and closes retired clients."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        _create_cred(client, "pool_acc", "tok_hot_1234")
        hm, pool = app.state.http_manager, app.state.source_registry.get(SOURCE_PIXIV).account_pool
        c0, ic0 = hm.get_client(SOURCE_PIXIV), hm.get_image_downloader(SOURCE_PIXIV)._http_client
        assert (
            client.put(
                "/api/sources/pixiv/config", json={"config": {"proxy_mode": "custom", "proxy_url": "  "}}
            ).status_code
            == 400
        )

        r1 = client.put(
            "/api/sources/pixiv/config",
            json={
                "config": {
                    "proxy_mode": "custom",
                    "proxy_url": "127.0.0.1:7890",
                    "min_interval": 4.5,
                    "cooling_duration": 240.0,
                    "max_concurrency": 3,
                }
            },
        )
        assert r1.status_code == 200
        assert r1.json()["config"]["proxy_url"] == "http://127.0.0.1:7890"
        c1, ic1 = hm.get_client(SOURCE_PIXIV), hm.get_image_downloader(SOURCE_PIXIV)._http_client
        assert c1 is not c0
        assert c0.is_closed
        assert not c1.is_closed
        assert ic0.is_closed
        assert ic1 is not ic0
        assert (pool._min_interval, pool._cooling_duration, pool.accounts[0]._http_client) == (4.5, 240.0, c1)

        assert (
            client.put(
                "/api/sources/pixiv/config", json={"config": {"proxy_mode": "direct", "min_interval": 1.5}}
            ).status_code
            == 200
        )
        c2 = hm.get_client(SOURCE_PIXIV)
        assert c2 is not c1
        assert c1.is_closed
        assert not c2.is_closed
        assert hm._retired == []
    assert c2.is_closed


def test_source_test_connection_endpoints(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``POST /api/sources/{source}/test`` enforces capability and maps auth outcomes."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/api/sources/local/test").status_code == 400
        assert client.post("/api/sources/unknown_src/test").status_code == 404
        assert client.post("/api/sources/pixiv/test").json()["ok"] is False

        _create_cred(client, "disabled_acc", "tok_dis_0000", valid=False)
        _create_cred(client, "active_acc", "tok_act_1111", valid=True)
        resps = [
            httpx.Response(200, json={"access_token": "ok"}, request=httpx.Request("POST", PIXIV_AUTH_URL)),
            httpx.Response(
                401, json={"error": "invalid_grant"}, request=httpx.Request("POST", PIXIV_AUTH_URL)
            ),
            httpx.Response(429, headers={"retry-after": "60"}, request=httpx.Request("POST", PIXIV_AUTH_URL)),
        ]

        async def _fake_post(_self, url: str, **_kw):
            assert str(url) == PIXIV_AUTH_URL
            return resps.pop(0)

        monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
        assert client.post("/api/sources/pixiv/test").json()["ok"] is True
        r401 = client.post("/api/sources/pixiv/test").json()
        assert not r401["ok"]
        assert "认证失败" in r401["message"]
        r429 = client.post("/api/sources/pixiv/test").json()
        assert not r429["ok"]
        assert "限流" in r429["message"]


def test_credentials_crud_unique_follow_masking_and_reorder(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Credential CRUD enforces ``unique_meta_flags``, masking/preservation, and reorder behavior."""
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert (
            client.post(
                "/api/sources/local/credentials", json={"name": "nope", "secret": {"token": "a"}}
            ).status_code
            == 400
        )
        c1 = _create_cred(client, "short_acc", "abcd", is_follow=True)
        assert c1["secret"]["refresh_token"] == "****"
        assert c1["meta"]["is_follow"] is True
        c2 = _create_cred(client, "long_acc", "tok_secret_1234", premium=True, is_follow=True)
        assert c2["secret"]["refresh_token"] == "****1234"
        assert {
            i["name"]: i["meta"]["is_follow"] for i in client.get("/api/sources/pixiv/credentials").json()
        } == {
            "short_acc": False,
            "long_acc": True,
        }
        assert (
            client.put(
                f"/api/sources/pixiv/credentials/{c2['id']}", json={"secret": {"refresh_token": ""}}
            ).json()["secret"]["refresh_token"]
            == "****1234"
        )
        assert (
            client.put(
                f"/api/sources/pixiv/credentials/{c2['id']}", json={"secret": {"refresh_token": "****9999"}}
            ).json()["secret"]["refresh_token"]
            == "****1234"
        )
        with committed_session_factory() as s:
            assert s.get(models.SourceCredential, c2["id"]).secret["refresh_token"] == "tok_secret_1234"  # type: ignore[union-attr]

        upd = client.put(
            f"/api/sources/pixiv/credentials/{c1['id']}",
            json={"secret": {"refresh_token": "tok_updated_5678"}, "meta": {"is_follow": True}},
        )
        assert upd.json()["secret"]["refresh_token"] == "****5678"
        pool = app.state.source_registry.get(SOURCE_PIXIV).account_pool
        assert {a.username: a.token_info.follow for a in pool.accounts} == {
            "short_acc": True,
            "long_acc": False,
        }

        reloads: list[Any] = []
        monkeypatch.setattr(pool, "reload_from_tokens", lambda t: reloads.append(t))
        assert client.post("/api/sources/pixiv/credentials/reorder", json=[c2["id"], c1["id"]]).json() == {
            "ok": True
        }
        assert len(reloads) == 1
        assert [row["name"] for row in reloads[0]] == ["long_acc", "short_acc"]
        monkeypatch.undo()
        assert [(i["id"], i["sort_index"]) for i in client.get("/api/sources/pixiv/credentials").json()] == [
            (c2["id"], 0),
            (c1["id"], 1),
        ]

        esj_c1 = client.post(
            "/api/sources/esj/credentials",
            json={"name": "esj1", "kind": "cookie", "secret": {"cookie": "PHPSESSID=1"}},
        ).json()
        esj_c2 = client.post(
            "/api/sources/esj/credentials",
            json={"name": "esj2", "kind": "cookie", "secret": {"cookie": "PHPSESSID=2"}},
        ).json()
        esj_http = app.state.http_manager.get_client(SOURCE_ESJ)
        esj_http.cookies.set("PHPSESSID", "stale", domain="www.esjzone.cc", path="/")
        esj_plugin = app.state.source_registry.get(SOURCE_ESJ)
        esj_plugin._client._session_set(esj_http).add(("https://www.esjzone.cc", esj_c1["id"], "u"))
        assert client.post(
            "/api/sources/esj/credentials/reorder", json=[esj_c2["id"], esj_c1["id"]]
        ).json() == {"ok": True}
        assert len(esj_http.cookies.jar) == 0
        assert len(esj_plugin._client._logged_in_sessions) == 0

        assert (
            client.put(f"/api/sources/pixiv/credentials/{c1['id']}", json={"valid": False}).status_code == 200
        )
        assert [a.username for a in pool.accounts] == ["long_acc"]
        assert client.delete(f"/api/sources/pixiv/credentials/{c1['id']}").status_code == 204


def test_entity_resolver_and_tag_alias_resolver(uow: SqlUnitOfWork):
    """EntityResolver allocates idempotent positive IDs; TagAliasResolver resolves chains/cycles safely."""
    with uow.begin():
        er = EntityResolver(uow.session)
        ap = er.resolve_author(SOURCE_PIXIV, "42001", name="P1")
        assert ap > 0
        assert er.resolve_author(SOURCE_PIXIV, "42001", name="P2") == ap
        assert uow.session.get(models.Author, ap).author_name == "P2"  # type: ignore[union-attr]
        sp = er.resolve_series(SOURCE_PIXIV, "84001", name="S1", author_id=ap)
        assert sp > 0
        assert er.resolve_series(SOURCE_PIXIV, "84001", name="S2", author_id=ap) == sp
        ae = er.resolve_author("esj", "ext_1", name="E1")
        assert ae > 0
        assert er.resolve_author("esj", "ext_1", name="E2") == ae
        assert er.resolve_author("esj", "ext_2", name="E3") != ae
        # Case-insensitive deduplication for ESJ name: keys without DB migration.
        alice_upper = er.resolve_author(SOURCE_ESJ, "name:Alice", name="Alice")
        alice_lower = er.resolve_author(SOURCE_ESJ, "name:alice", name="alice")
        assert alice_lower == alice_upper
        se = er.resolve_series("esj", "es_1", name="ES1", author_id=ae)
        assert se > 0
        assert er.resolve_series("esj", "es_1", name="ES2", author_id=ae) == se
        assert 0 < er.next_novel_id() < er.next_novel_id()

        tr = SQLAlchemyTagRepository(uow.session)
        tr.create_alias({"source": "alias_a", "target": "canon"})
        tr.create_alias({"source": "alias_b", "target": "canon"})
        tr.create_alias({"source": "guard_a", "target": "guard_b"})
        with pytest.raises(ValidationError, match="循环别名"):
            tr.create_alias({"source": "guard_b", "target": "guard_a"})
        with pytest.raises(ValidationError, match="多级别名"):
            tr.create_alias({"source": "guard_b", "target": "guard_c"})
        uow.session.add_all(
            [
                models.TagAlias(source="step1", target="step2"),
                models.TagAlias(source="step2", target="step3"),
                models.TagAlias(source="cyc_x", target="cyc_y"),
                models.TagAlias(source="cyc_y", target="cyc_x"),
            ]
        )
        uow.session.flush()
        ar = TagAliasResolver(uow.session)
        assert ar.resolve(["ALIAS_A", "alias_b/Canon", "(extra)"]) == ["canon", "extra"]
        assert ar.resolve(["(extra)", "alias_b", "alias_a"], sort=False) == ["extra", "canon"]
        assert ar.resolve([{"name": "alias_a"}, {"name": "canon"}]) == ["canon"]
        assert ar.resolve(["step1"]) == ["step2"]
        assert ar.resolve(["cyc_x", "cyc_y"]) == ["cyc_x", "cyc_y"]
        assert ar.resolve_set({"alias_a", "cyc_x", "plain"}) == {"canon", "cyc_y", "plain"}


@pytest.mark.asyncio
async def test_fetch_special_follow_and_delete_author_hooks(committed_session_factory, tmp_path: Path):
    """``fetch_special_follow_novels`` and ``delete_author`` honor source enablement hooks."""
    dl = tmp_path / "download"
    uow = SqlUnitOfWork(committed_session_factory)
    p1 = dl / "0000" / "A701_7011.txt"
    p2 = dl / "0000" / "A702_7021.txt"
    pl = dl / "0000" / "A703_7031.txt"
    p1.parent.mkdir(parents=True, exist_ok=True)
    for p in (p1, p2, pl):
        p.write_text("body", encoding="utf-8")

    with uow.begin():
        uow.session.add_all(
            [
                models.Author(
                    author_id=501,
                    author_name="FP",
                    is_special_follow=True,
                    source=SOURCE_PIXIV,
                    source_key="501",
                ),
                models.Author(
                    author_id=502,
                    author_name="FL",
                    is_special_follow=True,
                    source=SOURCE_LOCAL,
                    source_key="502",
                ),
                models.Author(
                    author_id=503,
                    author_name="NF",
                    is_special_follow=False,
                    source=SOURCE_PIXIV,
                    source_key="503",
                ),
                models.Author(author_id=703, author_name="LA703", source=SOURCE_LOCAL, source_key="703"),
            ]
        )
        seed_novels(
            uow,
            [
                build_novel(id=7011, title="A701", author_id=701, author_name="A701", path=str(p1)),
                build_novel(id=7021, title="A702", author_id=702, author_name="A702", path=str(p2)),
            ],
        )
        uow.session.add(make_local_novel(7031, title="A703", author_id=703, path=str(pl)))

    fake = _RecordingPixivClient()
    fake.user_novels_responses[501] = {
        "novels": [
            SimpleNamespace(
                id=5011,
                title="中文新作",
                caption="",
                tags=[SimpleNamespace(name="中文")],
                user=SimpleNamespace(id=501, name="FP"),
                series=None,
                total_bookmarks=10,
                total_view=100,
                text_length=20,
                create_date="2026-01-10T00:00:00+09:00",
            ),
            SimpleNamespace(
                id=5012,
                title="これは日本語です",
                caption="日本語",
                tags=[],
                user=SimpleNamespace(id=501, name="FP"),
                series=None,
                total_bookmarks=10,
                total_view=100,
                text_length=20,
                create_date="2026-01-10T00:00:00+09:00",
            ),
        ]
    }
    fake.webview_responses[5011] = make_pixiv_webview(5011, title="中文新作", author_id=501)
    hm = SourceHttpManager()
    reg = SourceRegistry([PixivSourcePlugin(http_manager=hm, client=fake), LocalSourcePlugin()])
    svc = SourceService(committed_session_factory, reg, hm)
    svc.bootstrap()
    storage = FileStorage(str(dl))
    dlr = NovelAssetPipeline(hm.get_image_downloader(SOURCE_PIXIV), download_root=storage.download_dir)

    try:
        res = await fetch_special_follow_novels(
            uow=uow, file_storage=storage, image_downloader=dlr, source_service=svc
        )
        assert "新增 1 本小说" in res.summary
        assert ("user_novels", (503, False)) not in fake.calls
        ctx = TaskContext(
            uow=uow,
            session_factory=committed_session_factory,
            file_storage=storage,
            image_downloader=dlr,
            source_registry=reg,
            source_service=svc,
        )
        fake.calls.clear()
        assert "特别关注" in (await author_special_follow(ctx)).summary
        assert ("user_novels", (501, False)) in fake.calls

        # delete_author invokes on_author_deleted for enabled Pixiv, no-op for Local
        fake.calls.clear()
        await delete_author(701, uow=uow, file_storage=storage, source_service=svc)
        assert ("user_follow_delete", 701) in fake.calls
        assert {"force_follow": True} in fake.follow_rules
        assert not p1.exists()
        fake.calls.clear()
        await delete_author(703, uow=uow, file_storage=storage, source_service=svc)
        assert fake.calls == []
        assert not pl.exists()

        # Disabled Pixiv skips both fetch_special_follow_novels and on_author_deleted
        svc.update_config(uow, SOURCE_PIXIV, enabled=False)
        fake.calls.clear()
        assert (
            "新增 0 本小说"
            in (
                await fetch_special_follow_novels(
                    uow=uow, file_storage=storage, image_downloader=dlr, source_service=svc
                )
            ).summary
        )
        await delete_author(702, uow=uow, file_storage=storage, source_service=svc)
        assert fake.calls == []
        assert not p2.exists()
    finally:
        await dlr.aclose()
        await hm.aclose()


def test_source_service_parse_ref_uses_cached_runtime_config_without_on_reload(
    committed_session_factory,
):
    from copixiv.core.sources import ParsedSourceRef, SourceRuntimeConfig
    from copixiv.sources import build_default_source_registry

    hm = SourceHttpManager()
    reg = build_default_source_registry(http_manager=hm)
    svc = SourceService(committed_session_factory, reg, hm)
    svc._runtime_cache[SOURCE_ESJ] = SourceRuntimeConfig.from_values(
        SOURCE_ESJ, True, {"base_url": "https://alt-mirror.example"}
    )
    esj_plugin = reg.get(SOURCE_ESJ)
    assert esj_plugin is not None
    assert esj_plugin.parse_ref("https://alt-mirror.example/detail/555.html") is None
    assert svc.parse_ref("https://alt-mirror.example/detail/555.html") == ParsedSourceRef(
        source=SOURCE_ESJ,
        kind="book",
        series_key="555",
        chapter_key=None,
        normalized_ref="https://alt-mirror.example/detail/555.html",
    )
    asyncio.run(hm.aclose())
