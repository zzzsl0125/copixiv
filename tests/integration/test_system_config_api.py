"""Layer 3 integration tests: ``/api/system/config``, proxy/notifier hot-reload, naming integration, and restart persistence."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from tests.factories import make_test_app

from copixiv.app import create_app
from copixiv.config import (
    AppConfig,
    BackupConfig,
    BatchDownloadConfig,
    NotificationBackendConfig,
    PathConfig,
    ProxyConfig,
    SecurityConfig,
)
from copixiv.core.draft import NovelDraft
from copixiv.core.models import SOURCE_ESJ, SOURCE_PIXIV
from copixiv.core.naming import DEFAULT_NAMING_TEMPLATE
from copixiv.core.settings import (
    BROWSE_MIN_LIKE_MAX,
    BROWSE_MIN_TEXT_MAX,
    BROWSE_PAGE_SIZE_MAX,
    BROWSE_PAGE_SIZE_MIN,
    DEFAULT_BROWSE_MIN_LIKE,
    DEFAULT_BROWSE_MIN_TEXT,
    DEFAULT_BROWSE_ORDER_BY,
    DEFAULT_BROWSE_PAGE_SIZE,
)
from copixiv.core.time import resolve_local_timezone, timezone_display_name
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext


def _make_configured_app(
    session_factory,
    tmp_path: Path,
    *,
    proxy_url: str = "",
    batch_naming: str = DEFAULT_NAMING_TEMPLATE,
    notifications: list[NotificationBackendConfig] | None = None,
    api_key: str = "",
):
    cfg = AppConfig(
        path=PathConfig(download=str(tmp_path / "download")),
        backup=BackupConfig(dir=str(tmp_path / "backups")),
        proxy=ProxyConfig(url=proxy_url),
        batch_download=BatchDownloadConfig(naming=batch_naming),
        security=SecurityConfig(api_key=api_key, allowed_hosts=["localhost"]),
        notifications=list(notifications or []),
    )
    return create_app(
        config=cfg,
        log_dir=str(tmp_path / "logs"),
        session_factory=session_factory,
        skip_init_db=True,
        mount_spa=False,
        run_background_tasks=False,
    )


def _client_proxy_url(client: httpx.AsyncClient) -> str | None:
    if not client._mounts:
        return None
    transport = next(iter(client._mounts.values()))
    pool = getattr(transport, "_pool", None)
    proxy_url = getattr(pool, "_proxy_url", None)
    if proxy_url is None:
        return None
    scheme = proxy_url.scheme.decode("ascii")
    host = proxy_url.host.decode("ascii")
    port = proxy_url.port
    return f"{scheme}://{host}:{port}" if port is not None else f"{scheme}://{host}"


def test_get_system_config_returns_defaults_and_runtime_info(
    committed_session_factory,
    tmp_path: Path,
):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        resp = client.get("/api/system/config")
        assert resp.status_code == 200
        body = resp.json()

        assert body["global_proxy_url"] == ""
        assert body["batch_download_naming"] == DEFAULT_NAMING_TEMPLATE
        assert body["exclude_blocked_tag_novels"] is True
        assert body["telegram_enabled"] is False
        assert body["telegram_bot_token"] == ""
        assert body["telegram_bot_token_configured"] is False
        assert body["telegram_chat_id"] == ""
        assert body["default_min_like"] == DEFAULT_BROWSE_MIN_LIKE == 500
        assert body["default_min_text"] == DEFAULT_BROWSE_MIN_TEXT == 3000
        assert body["like_filter_tiers"] == [
            {"value": 500, "color": "#bbf7d0"},
            {"value": 2500, "color": "#fef08a"},
            {"value": 5000, "color": "#fecaca"},
        ]
        assert body["text_filter_tiers"] == [3000, 10000, 30000]
        assert body["default_order_by"] == DEFAULT_BROWSE_ORDER_BY == "random"
        assert body["default_page_size"] == DEFAULT_BROWSE_PAGE_SIZE == 30
        assert body["default_export_format"] == "txt"
        assert body["export_retention_hours"] == 24
        assert body["search_history_limit"] == 50
        assert body["failed_max_retries"] == 3
        assert body["author_update_cooldown_hours"] == 23
        assert body["default_task_timeout_sec"] == 1800
        assert "epub_stale_days" not in body

        runtime = body["runtime_info"]
        assert runtime["data_dir"] == str(tmp_path)
        assert runtime["download_dir"] == str(tmp_path / "download")
        assert runtime["exports_dir"] == str(tmp_path / "exports")
        assert runtime["backup_dir"] == str(tmp_path / "backups")
        assert runtime["cron_timezone"] == timezone_display_name(resolve_local_timezone())
        assert runtime["api_key_enabled"] is False
        assert "Pixiv" in runtime["inheriting_proxy_sources"]
        assert "ESJZone" not in runtime["inheriting_proxy_sources"]
        assert isinstance(runtime["allowed_hosts"], list)
        assert "Pixiv" in runtime["enabled_sources"]
        assert "本地上传" in runtime["enabled_sources"]

    # When API key is enabled, runtime_info reflects it and endpoints require X-API-Key
    authed_app = make_test_app(committed_session_factory, tmp_path, api_key="sys-secret")
    with TestClient(authed_app, base_url="http://localhost") as client:
        assert client.get("/api/system/config").status_code == 401
        authed_resp = client.get("/api/system/config", headers={"X-API-Key": "sys-secret"})
        assert authed_resp.status_code == 200
        assert authed_resp.json()["runtime_info"]["api_key_enabled"] is True


def test_yaml_fallback_and_explicit_clear_global_proxy_overrides_yaml_across_restart(
    committed_session_factory,
    tmp_path: Path,
):
    yaml_kwargs: dict[str, Any] = {
        "proxy_url": "127.0.0.1:20172",
        "batch_naming": "yaml/{id}",
        "notifications": [
            NotificationBackendConfig(type="telegram", token="tok_yaml_9876", chat_id="4242"),
        ],
    }

    app1 = _make_configured_app(committed_session_factory, tmp_path, **yaml_kwargs)
    with TestClient(app1, base_url="http://localhost") as client1:
        res = client1.get("/api/system/config")
        assert res.status_code == 200
        body = res.json()
        assert body["global_proxy_url"] == "http://127.0.0.1:20172"
        assert body["batch_download_naming"] == "yaml/{id}"
        assert body["telegram_bot_token"] == "****9876"
        assert body["telegram_bot_token_configured"] is True
        assert body["telegram_enabled"] is True
        assert body["telegram_chat_id"] == "4242"
        assert app1.state.http_manager.global_proxy_url == "http://127.0.0.1:20172"
        assert app1.state.notifier.snapshot() == (True, "tok_yaml_9876", "4242")

        # Explicitly clearing global_proxy_url writes "" to DB and clears active HTTP proxy
        cleared = client1.put("/api/system/config", json={"global_proxy_url": ""})
        assert cleared.status_code == 200
        assert cleared.json()["global_proxy_url"] == ""
        assert app1.state.http_manager.global_proxy_url is None

    # Rebuilding a new app with the exact same YAML config must keep DB "" instead of falling back
    app2 = _make_configured_app(committed_session_factory, tmp_path, **yaml_kwargs)
    with TestClient(app2, base_url="http://localhost") as client2:
        after_restart = client2.get("/api/system/config")
        assert after_restart.status_code == 200
        body2 = after_restart.json()
        assert body2["global_proxy_url"] == ""
        assert body2["batch_download_naming"] == "yaml/{id}"
        assert body2["telegram_bot_token"] == "****9876"
        assert app2.state.http_manager.global_proxy_url is None


def test_global_proxy_hot_reload_rotates_inheriting_sources_and_notifier_client(
    committed_session_factory,
    tmp_path: Path,
):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        old_pixiv_client = app.state.http_manager.get_client(SOURCE_PIXIV)
        old_esj_client = app.state.http_manager.get_client(SOURCE_ESJ)
        old_global_client = app.state.http_manager.get_global_client()
        assert _client_proxy_url(old_pixiv_client) is None
        assert _client_proxy_url(old_esj_client) is None
        assert _client_proxy_url(old_global_client) is None

        # Invalid proxy URLs reject with 400 and leave active clients untouched
        for bad_proxy in (
            "socks5://127.0.0.1:1080",
            "http://",
            "http://127.0.0.1:99999",
            "http://127.0.0.1 :7890",
        ):
            bad_res = client.put("/api/system/config", json={"global_proxy_url": bad_proxy})
            assert bad_res.status_code == 400
        assert app.state.http_manager.global_proxy_url is None
        assert app.state.http_manager.get_client(SOURCE_PIXIV) is old_pixiv_client
        assert app.state.http_manager.get_client(SOURCE_ESJ) is old_esj_client
        assert app.state.http_manager.get_global_client() is old_global_client

        # Valid global proxy update rotates Pixiv (inherit) and global/notifier client, leaving ESJ (direct) untouched
        upd_res = client.put("/api/system/config", json={"global_proxy_url": "127.0.0.1:7890"})
        assert upd_res.status_code == 200
        assert upd_res.json()["global_proxy_url"] == "http://127.0.0.1:7890"
        assert app.state.http_manager.global_proxy_url == "http://127.0.0.1:7890"

        new_pixiv_client = app.state.http_manager.get_client(SOURCE_PIXIV)
        assert new_pixiv_client is not old_pixiv_client
        assert old_pixiv_client.is_closed is True
        assert new_pixiv_client.is_closed is False
        assert _client_proxy_url(new_pixiv_client) == "http://127.0.0.1:7890"
        assert app.state.account_pool._http_client is new_pixiv_client

        new_esj_client = app.state.http_manager.get_client(SOURCE_ESJ)
        assert new_esj_client is old_esj_client
        assert new_esj_client.is_closed is False
        assert _client_proxy_url(new_esj_client) is None

        new_global_client = app.state.http_manager.get_global_client()
        assert new_global_client is not old_global_client
        assert old_global_client.is_closed is True
        assert new_global_client.is_closed is False
        assert _client_proxy_url(new_global_client) == "http://127.0.0.1:7890"
        assert app.state.notifier._http_client_getter() is new_global_client


def test_partial_update_preserves_previously_saved_settings(
    committed_session_factory,
    tmp_path: Path,
):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        seed = client.put(
            "/api/system/config",
            json={
                "global_proxy_url": "http://127.0.0.1:7890",
                "batch_download_naming": "saved/{author_name}/{id}",
                "exclude_blocked_tag_novels": True,
                "telegram_enabled": True,
                "telegram_bot_token": "tok_keep_9999",
                "telegram_chat_id": "5566",
                "default_min_like": 1200,
                "default_min_text": 8000,
                "default_order_by": "like",
                "default_page_size": 50,
            },
        )
        assert seed.status_code == 200

        partial = client.put("/api/system/config", json={"exclude_blocked_tag_novels": False})
        assert partial.status_code == 200
        body = partial.json()

        assert body["exclude_blocked_tag_novels"] is False
        assert body["global_proxy_url"] == "http://127.0.0.1:7890"
        assert body["batch_download_naming"] == "saved/{author_name}/{id}"
        assert body["telegram_enabled"] is True
        assert body["telegram_bot_token"] == "****9999"
        assert body["telegram_bot_token_configured"] is True
        assert body["telegram_chat_id"] == "5566"
        assert body["default_min_like"] == 1200
        assert body["default_min_text"] == 8000
        assert body["default_order_by"] == "like"
        assert body["default_page_size"] == 50
        assert app.state.notifier.snapshot() == (True, "tok_keep_9999", "5566")
        assert app.state.http_manager.global_proxy_url == "http://127.0.0.1:7890"


def test_telegram_token_lifecycle_mask_preserve_reject_blank_and_clear_over_yaml(
    committed_session_factory,
    tmp_path: Path,
):
    yaml_notifications = [
        NotificationBackendConfig(type="telegram", token="tok_yaml_9876", chat_id="4242"),
    ]

    app1 = _make_configured_app(
        committed_session_factory,
        tmp_path,
        notifications=yaml_notifications,
    )
    with TestClient(app1, base_url="http://localhost") as client1:
        # Update token -> masked response, raw secret in notifier
        upd = client1.put(
            "/api/system/config",
            json={"telegram_bot_token": "  tok_secret_abcd  ", "telegram_chat_id": " 9001 "},
        )
        assert upd.status_code == 200
        upd_body = upd.json()
        assert upd_body["telegram_bot_token"] == "****abcd"
        assert upd_body["telegram_bot_token_configured"] is True
        assert upd_body["telegram_chat_id"] == "9001"
        assert app1.state.notifier.snapshot() == (True, "tok_secret_abcd", "9001")

        # Empty string and masked placeholder preserve stored secret
        for preserved_input in ("", "****abcd"):
            keep = client1.put("/api/system/config", json={"telegram_bot_token": preserved_input})
            assert keep.status_code == 200
            assert keep.json()["telegram_bot_token"] == "****abcd"
            assert keep.json()["telegram_bot_token_configured"] is True
            assert app1.state.notifier.snapshot() == (True, "tok_secret_abcd", "9001")

        # Whitespace-only token is rejected with 400
        blank = client1.put("/api/system/config", json={"telegram_bot_token": "   "})
        assert blank.status_code == 400
        assert app1.state.notifier.snapshot() == (True, "tok_secret_abcd", "9001")

        # clear_telegram_bot_token=True clears DB token even when config.yaml defines one
        cleared = client1.put("/api/system/config", json={"clear_telegram_bot_token": True})
        assert cleared.status_code == 200
        clr_body = cleared.json()
        assert clr_body["telegram_bot_token"] == ""
        assert clr_body["telegram_bot_token_configured"] is False
        assert app1.state.notifier.snapshot() == (True, "", "9001")

    # Rebuilt app with same YAML seed still observes cleared token from DB
    app2 = _make_configured_app(
        committed_session_factory,
        tmp_path,
        notifications=yaml_notifications,
    )
    with TestClient(app2, base_url="http://localhost") as client2:
        persisted = client2.get("/api/system/config")
        assert persisted.status_code == 200
        assert persisted.json()["telegram_bot_token"] == ""
        assert persisted.json()["telegram_bot_token_configured"] is False
        assert app2.state.notifier.snapshot() == (True, "", "9001")


def test_telegram_test_endpoint_unsaved_stored_redaction_and_proxy(
    committed_session_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # Whitespace-only bot_token -> 400
        bad_blank = client.post(
            "/api/system/notifications/telegram/test",
            json={"bot_token": "   ", "chat_id": "123"},
        )
        assert bad_blank.status_code == 400

        # No stored or supplied credentials -> ok=False diagnostic payload
        empty_res = client.post("/api/system/notifications/telegram/test", json={})
        assert empty_res.status_code == 200
        assert empty_res.json() == {
            "ok": False,
            "message": "请先填写 Telegram Bot Token",
            "latency_ms": None,
        }

        # Unsaved bot_token & chat_id work without persisting to DB
        unsaved_token = "111222:UNSAVED_TOKEN"
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            unsaved_route = mock.post(f"https://api.telegram.org/bot{unsaved_token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            unsaved_res = client.post(
                "/api/system/notifications/telegram/test",
                json={"bot_token": unsaved_token, "chat_id": "8888"},
            )
            assert unsaved_res.status_code == 200
            unsaved_body = unsaved_res.json()
            assert unsaved_body["ok"] is True
            assert unsaved_body["message"] == "Telegram 测试通知发送成功"
            assert isinstance(unsaved_body["latency_ms"], int)
            assert unsaved_body["latency_ms"] >= 0
            assert unsaved_route.call_count == 1
            sent_payload = json.loads(unsaved_route.calls[0].request.content)
            assert sent_payload["chat_id"] == "8888"

        assert client.get("/api/system/config").json()["telegram_bot_token_configured"] is False

        # Save credentials + global proxy, then test stored/masked fallback, proxy client usage, and redaction
        saved_token = "333444:SAVED_SECRET_9876"
        save_res = client.put(
            "/api/system/config",
            json={
                "global_proxy_url": "127.0.0.1:20172",
                "telegram_enabled": True,
                "telegram_bot_token": saved_token,
                "telegram_chat_id": "7777",
            },
        )
        assert save_res.status_code == 200

        used_clients: list[httpx.AsyncClient] = []
        orig_getter = app.state.notifier._http_client_getter

        def _spy_getter() -> httpx.AsyncClient:
            c = orig_getter()
            used_clients.append(c)
            return c

        monkeypatch.setattr(app.state.notifier, "_http_client_getter", _spy_getter)

        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            saved_route = mock.post(f"https://api.telegram.org/bot{saved_token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )

            # Omitted bot_token/chat_id falls back to stored secret & uses rotated proxied global client
            res_omitted = client.post("/api/system/notifications/telegram/test")
            assert res_omitted.status_code == 200
            assert res_omitted.json()["ok"] is True
            assert saved_route.call_count == 1
            assert len(used_clients) == 1
            assert used_clients[0] is app.state.http_manager.get_global_client()
            assert _client_proxy_url(used_clients[0]) == "http://127.0.0.1:20172"

            # Masked bot_token ("****9876") also falls back to stored secret
            res_masked = client.post(
                "/api/system/notifications/telegram/test",
                json={"bot_token": "****9876"},
            )
            assert res_masked.status_code == 200
            assert res_masked.json()["ok"] is True
            assert saved_route.call_count == 2

        # Telegram error response redacts raw token
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            mock.post(f"https://api.telegram.org/bot{saved_token}/sendMessage").mock(
                return_value=httpx.Response(
                    400,
                    json={"ok": False, "description": f"Unauthorized bot{saved_token}"},
                )
            )
            err_res = client.post("/api/system/notifications/telegram/test", json={})
            assert err_res.status_code == 200
            err_body = err_res.json()
            assert err_body["ok"] is False
            assert "***" in err_body["message"]
            assert saved_token not in err_body["message"]

        # Network error redacts raw token
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            mock.post(f"https://api.telegram.org/bot{saved_token}/sendMessage").mock(
                side_effect=httpx.ConnectError(f"proxy error reaching bot{saved_token}")
            )
            net_res = client.post("/api/system/notifications/telegram/test", json={})
            assert net_res.status_code == 200
            net_body = net_res.json()
            assert net_body["ok"] is False
            assert "***" in net_body["message"]
            assert saved_token not in net_body["message"]


def test_batch_download_naming_validation_and_export_integration(
    committed_session_factory,
    tmp_path: Path,
):
    novel_txt = tmp_path / "download" / "0000" / "PixivBook_501.txt"
    novel_txt.parent.mkdir(parents=True, exist_ok=True)
    novel_txt.write_text("Batch naming body", encoding="utf-8")

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        SQLAlchemyNovelRepository(uow.session).upsert_novels(
            [
                NovelDraft(
                    id=501,
                    title="PixivBook",
                    path=str(novel_txt),
                    author_id=7,
                    author_name="Auth7",
                    likes=100,
                    char_count=500,
                    tags=["tagA"],
                )
            ]
        )

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # Invalid naming templates rejected with 400
        for bad_template in ("", "   ", "{author_name}/{title}"):
            bad = client.put("/api/system/config", json={"batch_download_naming": bad_template})
            assert bad.status_code == 400

        # Valid template is stripped, persisted, and applied automatically when naming_template is omitted
        saved = client.put(
            "/api/system/config",
            json={"batch_download_naming": "  custom/{author_name}/{title}_{id}  "},
        )
        assert saved.status_code == 200
        assert saved.json()["batch_download_naming"] == "custom/{author_name}/{title}_{id}"

        preview = client.post("/api/novels/batch-export/preview", json={"novel_ids": [501]})
        assert preview.status_code == 200
        assert preview.json() == {"path": "custom/Auth7/PixivBook_501.txt"}

        # Explicit naming_template still overrides system default
        override_prev = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [501], "naming_template": "{id}_{title}"},
        )
        assert override_prev.status_code == 200
        assert override_prev.json() == {"path": "501_PixivBook.txt"}

        # Batch export enqueue resolves system default naming_template and builds matching ZIP
        exp_res = client.post("/api/novels/batch-export", json={"novel_ids": [501]})
        assert exp_res.status_code == 200
        task_id = exp_res.json()["task_id"]

        hist = client.get("/api/tasks/history?limit=20&offset=0").json()
        task_row = next(item for item in hist["items"] if item["id"] == task_id)
        assert task_row["arguments"]["naming_template"] == "custom/{author_name}/{title}_{id}"

        asyncio.run(
            batch_export(
                BatchExportArgs(**task_row["arguments"]),
                TaskContext(
                    uow=SqlUnitOfWork(committed_session_factory),
                    file_storage=app.state.file_storage,
                    exports_dir=str(app.state.config.exports_dir),
                    task_id=task_id,
                ),
            )
        )
        dl = client.get(f"/api/novels/export/{task_id}/download")
        assert dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            assert zf.namelist() == ["custom/Auth7/PixivBook_501.txt"]


def test_browse_defaults_persistence_and_validation(
    committed_session_factory,
    tmp_path: Path,
):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # Valid boundary values persist
        upd = client.put(
            "/api/system/config",
            json={
                "default_min_like": 0,
                "default_min_text": BROWSE_MIN_TEXT_MAX,
                "default_order_by": "id",
                "default_page_size": BROWSE_PAGE_SIZE_MAX,
            },
        )
        assert upd.status_code == 200
        body = upd.json()
        assert body["default_min_like"] == 0
        assert body["default_min_text"] == BROWSE_MIN_TEXT_MAX
        assert body["default_order_by"] == "id"
        assert body["default_page_size"] == BROWSE_PAGE_SIZE_MAX

        fetched = client.get("/api/system/config").json()
        assert fetched["default_min_like"] == 0
        assert fetched["default_min_text"] == BROWSE_MIN_TEXT_MAX
        assert fetched["default_order_by"] == "id"
        assert fetched["default_page_size"] == BROWSE_PAGE_SIZE_MAX

        # Out-of-range integer settings rejected with 400
        for invalid_payload in (
            {"default_min_like": -1},
            {"default_min_like": BROWSE_MIN_LIKE_MAX + 1},
            {"default_min_text": -1},
            {"default_min_text": BROWSE_MIN_TEXT_MAX + 1},
            {"default_page_size": BROWSE_PAGE_SIZE_MIN - 1},
            {"default_page_size": BROWSE_PAGE_SIZE_MAX + 1},
            {"failed_max_retries": 99},
        ):
            res = client.put("/api/system/config", json=invalid_payload)
            assert res.status_code == 400

        # Unsupported Literal value rejected with 422
        bad_order = client.put("/api/system/config", json={"default_order_by": "views"})
        assert bad_order.status_code == 422


def test_system_settings_persist_across_restart_overriding_yaml(
    committed_session_factory,
    tmp_path: Path,
):
    yaml_kwargs: dict[str, Any] = {
        "proxy_url": "127.0.0.1:20172",
        "batch_naming": "yaml/{id}",
        "notifications": [
            NotificationBackendConfig(type="telegram", token="tok_yaml_9999", chat_id="1001"),
        ],
    }

    app1 = _make_configured_app(committed_session_factory, tmp_path, **yaml_kwargs)
    with TestClient(app1, base_url="http://localhost") as client1:
        upd = client1.put(
            "/api/system/config",
            json={
                "global_proxy_url": "http://127.0.0.1:10808",
                "batch_download_naming": "db/{author_name}/{id}",
                "exclude_blocked_tag_novels": False,
                "telegram_enabled": False,
                "telegram_bot_token": "tok_db_7777",
                "telegram_chat_id": "2002",
                "default_min_like": 888,
                "default_min_text": 4444,
                "default_order_by": "like",
                "default_page_size": 60,
                "default_export_format": "prefer_epub",
                "export_retention_hours": 48,
                "search_history_limit": 80,
                "failed_max_retries": 5,
                "author_update_cooldown_hours": 12,
                "default_task_timeout_sec": 3600,
            },
        )
        assert upd.status_code == 200

    # New app with same YAML defaults must load DB values into runtime singletons and API responses
    app2 = _make_configured_app(committed_session_factory, tmp_path, **yaml_kwargs)
    with TestClient(app2, base_url="http://localhost") as client2:
        assert app2.state.http_manager.global_proxy_url == "http://127.0.0.1:10808"
        assert _client_proxy_url(app2.state.http_manager.get_global_client()) == "http://127.0.0.1:10808"
        assert _client_proxy_url(app2.state.http_manager.get_client(SOURCE_PIXIV)) == "http://127.0.0.1:10808"
        assert app2.state.notifier.snapshot() == (False, "tok_db_7777", "2002")

        body = client2.get("/api/system/config").json()
        assert body["global_proxy_url"] == "http://127.0.0.1:10808"
        assert body["batch_download_naming"] == "db/{author_name}/{id}"
        assert body["exclude_blocked_tag_novels"] is False
        assert body["telegram_enabled"] is False
        assert body["telegram_bot_token"] == "****7777"
        assert body["telegram_bot_token_configured"] is True
        assert body["telegram_chat_id"] == "2002"
        assert body["default_min_like"] == 888
        assert body["default_min_text"] == 4444
        assert body["default_order_by"] == "like"
        assert body["default_page_size"] == 60
        assert body["default_export_format"] == "prefer_epub"
        assert body["export_retention_hours"] == 48
        assert body["search_history_limit"] == 80
        assert body["failed_max_retries"] == 5
        assert body["author_update_cooldown_hours"] == 12
        assert body["default_task_timeout_sec"] == 3600
        assert "epub_stale_days" not in body


def test_filter_tiers_update_cascade_and_validation(
    committed_session_factory,
    tmp_path: Path,
):
    app1 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app1, base_url="http://localhost") as client:
        # Preserves default_min_like=500 when 500 remains in the updated like_filter_tiers
        res1 = client.put(
            "/api/system/config",
            json={
                "like_filter_tiers": [
                    {"value": 3000, "color": "#ABC"},
                    {"value": 500, "color": "#BBF7D0"},
                ],
                "text_filter_tiers": [20000, 3000],
            },
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1["like_filter_tiers"] == [
            {"value": 500, "color": "#bbf7d0"},
            {"value": 3000, "color": "#aabbcc"},
        ]
        assert body1["text_filter_tiers"] == [3000, 20000]
        assert body1["default_min_like"] == 500
        assert body1["default_min_text"] == 3000

        # Cascades default_min_like and default_min_text to 0 when old defaults are dropped
        res2 = client.put(
            "/api/system/config",
            json={
                "like_filter_tiers": [
                    {"value": 1000, "color": "#112233"},
                    {"value": 4000, "color": "#445566"},
                ],
                "text_filter_tiers": [5000, 15000],
            },
        )
        assert res2.status_code == 200
        body2 = res2.json()
        assert body2["like_filter_tiers"] == [
            {"value": 1000, "color": "#112233"},
            {"value": 4000, "color": "#445566"},
        ]
        assert body2["text_filter_tiers"] == [5000, 15000]
        assert body2["default_min_like"] == 0
        assert body2["default_min_text"] == 0

        # Invalid payloads rejected with 400
        for bad_payload in (
            {"like_filter_tiers": []},
            {
                "like_filter_tiers": [
                    {"value": 100, "color": "#111"},
                    {"value": 200, "color": "#222"},
                    {"value": 300, "color": "#333"},
                    {"value": 400, "color": "#444"},
                    {"value": 500, "color": "#555"},
                ]
            },
            {"like_filter_tiers": [{"value": 0, "color": "#bbf7d0"}]},
            {
                "like_filter_tiers": [
                    {"value": 500, "color": "#bbf7d0"},
                    {"value": 500, "color": "#fef08a"},
                ]
            },
            {"like_filter_tiers": [{"value": 500, "color": "green"}]},
            {"text_filter_tiers": []},
            {"text_filter_tiers": [100, 200, 300, 400, 500]},
            {"text_filter_tiers": [0, 3000]},
            {"text_filter_tiers": [3000, 3000]},
        ):
            bad_res = client.put("/api/system/config", json=bad_payload)
            assert bad_res.status_code == 400

    # Persists across app restart
    app2 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app2, base_url="http://localhost") as client2:
        fetched = client2.get("/api/system/config").json()
        assert fetched["like_filter_tiers"] == [
            {"value": 1000, "color": "#112233"},
            {"value": 4000, "color": "#445566"},
        ]
        assert fetched["text_filter_tiers"] == [5000, 15000]
        assert fetched["default_min_like"] == 0
        assert fetched["default_min_text"] == 0
