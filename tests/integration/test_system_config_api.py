"""Integration tests: ``/api/system/config``, proxy/notifier hot-reload, naming, tiers, and persistence."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

import httpx
import respx
from fastapi.testclient import TestClient
from tests.factories import make_test_app, seed_novels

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
from copixiv.db.uow import SqlUnitOfWork
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext


def _proxy_of(client: httpx.AsyncClient) -> str | None:
    if not client._mounts:
        return None
    purl = getattr(getattr(next(iter(client._mounts.values())), "_pool", None), "_proxy_url", None)
    if purl is None:
        return None
    base = f"{purl.scheme.decode('ascii')}://{purl.host.decode('ascii')}"
    return f"{base}:{purl.port}" if purl.port is not None else base


def test_get_system_config_defaults_and_runtime_info(committed_session_factory, tmp_path: Path):
    with TestClient(
        make_test_app(committed_session_factory, tmp_path), base_url="http://localhost"
    ) as client:
        b = client.get("/api/system/config").json()
        assert (b["global_proxy_url"], b["batch_download_naming"], b["default_export_format"]) == (
            "",
            DEFAULT_NAMING_TEMPLATE,
            "txt",
        )
        assert (
            b["default_min_like"],
            b["default_min_text"],
            b["default_order_by"],
            b["default_page_size"],
        ) == (
            DEFAULT_BROWSE_MIN_LIKE,
            DEFAULT_BROWSE_MIN_TEXT,
            DEFAULT_BROWSE_ORDER_BY,
            DEFAULT_BROWSE_PAGE_SIZE,
        )
        assert b["telegram_enabled"] is False
        assert b["telegram_bot_token_configured"] is False
        assert "epub_stale_days" not in b
        assert "api_key_enabled" not in b["runtime_info"]
        rt = b["runtime_info"]
        assert rt["data_dir"] == str(tmp_path)
        assert "Pixiv" in rt["inheriting_proxy_sources"]
        assert "ESJZone" not in rt["inheriting_proxy_sources"]


def test_global_proxy_hot_reload_and_persistence(committed_session_factory, tmp_path: Path):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        op, oe, og = (
            app.state.http_manager.get_client(SOURCE_PIXIV),
            app.state.http_manager.get_client(SOURCE_ESJ),
            app.state.http_manager.get_global_client(),
        )
        for bad in ("socks5://127.0.0.1:1080", "http://", "http://127.0.0.1:99999", "http://127.0.0.1 :7890"):
            assert client.put("/api/system/config", json={"global_proxy_url": bad}).status_code == 400
        assert app.state.http_manager.get_client(SOURCE_PIXIV) is op

        assert (
            client.put("/api/system/config", json={"global_proxy_url": "127.0.0.1:7890"}).json()[
                "global_proxy_url"
            ]
            == "http://127.0.0.1:7890"
        )
        np, ne, ng = (
            app.state.http_manager.get_client(SOURCE_PIXIV),
            app.state.http_manager.get_client(SOURCE_ESJ),
            app.state.http_manager.get_global_client(),
        )
        assert np is not op
        assert op.is_closed
        assert _proxy_of(np) == "http://127.0.0.1:7890"
        assert ne is oe
        assert _proxy_of(ne) is None
        assert ng is not og
        assert og.is_closed
        assert _proxy_of(ng) == "http://127.0.0.1:7890"

        assert (
            client.put("/api/system/config", json={"global_proxy_url": ""}).json()["global_proxy_url"] == ""
        )
        assert app.state.http_manager.global_proxy_url is None

    app2 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app2, base_url="http://localhost") as c2:
        assert c2.get("/api/system/config").json()["global_proxy_url"] == ""
        assert app2.state.http_manager.global_proxy_url is None


def test_partial_update_and_telegram_token_lifecycle(committed_session_factory, tmp_path: Path):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert (
            client.put(
                "/api/system/config",
                json={
                    "global_proxy_url": "http://127.0.0.1:7890",
                    "batch_download_naming": "saved/{author_name}/{id}",
                    "telegram_enabled": True,
                    "telegram_bot_token": "  tok_secret_abcd  ",
                    "telegram_chat_id": " 9001 ",
                    "default_min_like": 1200,
                    "default_order_by": "like",
                },
            ).status_code
            == 200
        )
        b = client.put("/api/system/config", json={"exclude_blocked_tag_novels": False}).json()
        assert (
            b["exclude_blocked_tag_novels"],
            b["telegram_bot_token"],
            b["telegram_chat_id"],
            b["default_min_like"],
            b["default_order_by"],
        ) == (False, "****abcd", "9001", 1200, "like")
        for keep in ("", "****abcd"):
            assert (
                client.put("/api/system/config", json={"telegram_bot_token": keep}).json()[
                    "telegram_bot_token"
                ]
                == "****abcd"
            )
        assert client.put("/api/system/config", json={"telegram_bot_token": "   "}).status_code == 400
        clr = client.put("/api/system/config", json={"clear_telegram_bot_token": True}).json()
        assert clr["telegram_bot_token"] == ""
        assert clr["telegram_bot_token_configured"] is False

    app2 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app2, base_url="http://localhost") as c2:
        assert c2.get("/api/system/config").json()["telegram_bot_token_configured"] is False
        assert app2.state.notifier.snapshot() == (True, "", "9001")


def test_telegram_test_endpoint_unsaved_stored_redaction_and_proxy(committed_session_factory, tmp_path: Path):
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        assert (
            client.post("/api/system/notifications/telegram/test", json={"bot_token": "   "}).status_code
            == 400
        )
        assert client.post("/api/system/notifications/telegram/test", json={}).json()["ok"] is False

        unsaved = "111222:UNSAVED_TOKEN"
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            r = mock.post(f"https://api.telegram.org/bot{unsaved}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            assert (
                client.post(
                    "/api/system/notifications/telegram/test", json={"bot_token": unsaved, "chat_id": "8888"}
                ).json()["ok"]
                is True
            )
            assert json.loads(r.calls[0].request.content)["chat_id"] == "8888"
        assert client.get("/api/system/config").json()["telegram_bot_token_configured"] is False

        saved = "333444:SAVED_SECRET_9876"
        client.put(
            "/api/system/config",
            json={
                "global_proxy_url": "127.0.0.1:20172",
                "telegram_enabled": True,
                "telegram_bot_token": saved,
                "telegram_chat_id": "7777",
            },
        )
        with respx.mock(assert_all_called=False) as mock:
            mock.route(host="localhost").pass_through()
            sr = mock.post(f"https://api.telegram.org/bot{saved}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            assert client.post("/api/system/notifications/telegram/test").json()["ok"] is True
            assert (
                client.post("/api/system/notifications/telegram/test", json={"bot_token": "****9876"}).json()[
                    "ok"
                ]
                is True
            )
            assert sr.call_count == 2
            assert _proxy_of(app.state.http_manager.get_global_client()) == "http://127.0.0.1:20172"

        for resp in (
            httpx.Response(400, json={"ok": False, "description": f"bot{saved}"}),
            httpx.ConnectError(f"err bot{saved}"),
        ):
            with respx.mock(assert_all_called=False) as mock:
                mock.route(host="localhost").pass_through()
                route = mock.post(f"https://api.telegram.org/bot{saved}/sendMessage")
                if isinstance(resp, Exception):
                    route.mock(side_effect=resp)
                else:
                    route.mock(return_value=resp)
                err = client.post("/api/system/notifications/telegram/test", json={}).json()
                assert not err["ok"]
                assert "***" in err["message"]
                assert saved not in err["message"]


def test_batch_naming_browse_defaults_restart_and_filter_tiers(committed_session_factory, tmp_path: Path):
    txt = tmp_path / "download" / "0000" / "PixivBook_501.txt"
    txt.parent.mkdir(parents=True, exist_ok=True)
    txt.write_text("body", encoding="utf-8")
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        seed_novels(
            uow,
            [
                NovelDraft(
                    id=501,
                    source_key="501",
                    title="PixivBook",
                    path=str(txt),
                    author_id=7,
                    author_name="Auth7",
                    likes=100,
                    char_count=500,
                )
            ],
        )

    app1 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app1, base_url="http://localhost") as client:
        for bad in ("", "   ", "{author_name}/{title}"):
            assert client.put("/api/system/config", json={"batch_download_naming": bad}).status_code == 400
        assert (
            client.put(
                "/api/system/config", json={"batch_download_naming": " custom/{author_name}/{title}_{id} "}
            ).json()["batch_download_naming"]
            == "custom/{author_name}/{title}_{id}"
        )
        assert client.post("/api/novels/batch-export/preview", json={"novel_ids": [501]}).json() == {
            "path": "custom/Auth7/PixivBook_501.txt"
        }
        assert client.post(
            "/api/novels/batch-export/preview", json={"novel_ids": [501], "naming_template": "{id}_{title}"}
        ).json() == {"path": "501_PixivBook.txt"}
        tid = client.post("/api/novels/batch-export", json={"novel_ids": [501]}).json()["task_id"]
        row = next(
            i for i in client.get("/api/tasks/history?limit=20&offset=0").json()["items"] if i["id"] == tid
        )
        asyncio.run(
            batch_export(
                BatchExportArgs(**row["arguments"]),
                TaskContext(
                    uow=uow,
                    file_storage=app1.state.file_storage,
                    exports_dir=str(app1.state.config.exports_dir),
                    task_id=tid,
                ),
            )
        )
        with zipfile.ZipFile(io.BytesIO(client.get(f"/api/novels/export/{tid}/download").content)) as zf:
            assert zf.namelist() == ["custom/Auth7/PixivBook_501.txt"]

        for bad_int in (
            {"default_min_like": -1},
            {"default_min_like": BROWSE_MIN_LIKE_MAX + 1},
            {"default_min_text": BROWSE_MIN_TEXT_MAX + 1},
            {"default_page_size": BROWSE_PAGE_SIZE_MIN - 1},
            {"default_page_size": BROWSE_PAGE_SIZE_MAX + 1},
            {"failed_max_retries": 99},
        ):
            assert client.put("/api/system/config", json=bad_int).status_code == 400
        assert client.put("/api/system/config", json={"default_order_by": "views"}).status_code == 422

        # Filter tier normalization, cascade reset to 0, and validation
        r1 = client.put(
            "/api/system/config",
            json={
                "like_filter_tiers": [{"value": 3000, "color": "#ABC"}, {"value": 500, "color": "#BBF7D0"}],
                "text_filter_tiers": [20000, 3000],
            },
        ).json()
        assert r1["like_filter_tiers"] == [
            {"value": 500, "color": "#bbf7d0"},
            {"value": 3000, "color": "#aabbcc"},
        ]
        assert r1["default_min_like"] == 500
        r2 = client.put(
            "/api/system/config",
            json={
                "like_filter_tiers": [
                    {"value": 1000, "color": "#112233"},
                    {"value": 4000, "color": "#445566"},
                ],
                "text_filter_tiers": [5000, 15000],
                "default_order_by": "create_time",
                "default_export_format": "prefer_epub",
            },
        ).json()
        assert (
            r2["default_min_like"],
            r2["default_min_text"],
            r2["default_order_by"],
            r2["default_export_format"],
        ) == (0, 0, "create_time", "prefer_epub")
        for bad_tier in (
            {"like_filter_tiers": []},
            {"like_filter_tiers": [{"value": 0, "color": "#bbf7d0"}]},
            {"like_filter_tiers": [{"value": 500, "color": "green"}]},
            {"text_filter_tiers": [3000, 3000]},
        ):
            assert client.put("/api/system/config", json=bad_tier).status_code == 400

    app2 = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app2, base_url="http://localhost") as c2:
        b = c2.get("/api/system/config").json()
        assert (
            b["default_min_like"],
            b["default_min_text"],
            b["default_order_by"],
            b["default_export_format"],
        ) == (0, 0, "create_time", "prefer_epub")
        assert b["like_filter_tiers"] == [
            {"value": 1000, "color": "#112233"},
            {"value": 4000, "color": "#445566"},
        ]
