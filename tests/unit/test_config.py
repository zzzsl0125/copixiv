"""Layer 1 unit tests: two-layer deployment config, ServerConfig origin derivation, and offline OpenAPI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

import copixiv.config as config_mod
from copixiv.config import AppConfig, ServerConfig, load_config


def test_env_overrides_yaml_deep_merge_lists_and_ignores_unrelated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cfg_file = tmp_path / "app.yaml"
    cfg_file.write_text(
        "data_dir: ./yaml_runtime\nserver:\n  bind_host: 0.0.0.0\n  port: 9100\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COPIXIV_SERVER__ALLOWED_HOSTS", '["nas.local", "box.local"]')
    monkeypatch.setenv("COPIXIV_SERVER__ALLOWED_CIDRS", '["127.0.0.0/8", "10.144.0.0/16"]')
    monkeypatch.setenv("COPIXIV_DATABASE_URL", "postgresql+psycopg2://u@localhost:5433/db")
    monkeypatch.setenv("COPIXIV_LOG_DIR", "/tmp/copixiv_logs")

    cfg = load_config(str(cfg_file))
    assert cfg.data_dir == "./yaml_runtime"
    assert cfg.server.bind_host == "0.0.0.0"
    assert cfg.server.port == 9100
    assert cfg.server.allowed_hosts == ["nas.local", "box.local"]
    assert cfg.server.allowed_cidrs == ["127.0.0.0/8", "10.144.0.0/16"]
    assert cfg.database_url == "postgresql+psycopg2://u@localhost:5433/db"

    # Direct AppConfig() does not implicitly read config.yaml from CWD
    direct = AppConfig()
    assert direct.data_dir == "./runtime"
    assert direct.server.bind_host == "127.0.0.1"
    assert direct.download_dir == str(Path("./runtime") / "download")

    monkeypatch.setenv("COPIXIV_DATA_DIR", str(tmp_path / "custom_data"))
    custom_data_cfg = AppConfig()
    assert custom_data_cfg.download_dir == str(tmp_path / "custom_data" / "download")
    assert custom_data_cfg.exports_dir == str(tmp_path / "custom_data" / "exports")
    assert custom_data_cfg.backup_dir == str(tmp_path / "custom_data" / "backups")


@pytest.mark.parametrize(
    ("yaml_body", "expected_fragment"),
    [
        ("telegram:\n  token: abc\n", "telegram"),
        ("security:\n  api_key: secret\n", "security"),
        ("proxy:\n  url: http://127.0.0.1:7890\n", "proxy"),
        ("server:\n  allowed_cidrs:\n    - not-a-cidr\n", "CIDR"),
    ],
)
def test_unknown_or_legacy_config_fails_fast(
    tmp_path: Path,
    yaml_body: str,
    expected_fragment: str,
):
    cfg_file = tmp_path / "legacy.yaml"
    cfg_file.write_text(yaml_body, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        load_config(str(cfg_file))
    assert expected_fragment in str(exc_info.value)


def test_removed_query_engine_setting_fails_fast(tmp_path: Path):
    with pytest.raises(ValidationError, match="query_engine"):
        AppConfig.model_validate({"query_engine": "pg"})

    cfg_file = tmp_path / "with_engine.yaml"
    cfg_file.write_text("query_engine: pg\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="query_engine"):
        load_config(str(cfg_file))


def test_server_config_derives_allowed_origins_preserving_localhost_and_default_ports():
    default_srv = ServerConfig()
    assert default_srv.bind_host == "127.0.0.1"
    assert default_srv.allowed_cidrs == ["127.0.0.0/8", "::1/128"]
    origins = default_srv.allowed_origins or []
    assert "http://localhost" in origins
    assert "https://localhost" in origins
    assert "http://localhost:9000" in origins
    assert "http://127.0.0.1:5173" in origins

    hosted = ServerConfig(allowed_hosts=["nas.local"], port=9200)
    hosted_origins = hosted.allowed_origins or []
    # Preserves localhost & 80/443 default ports alongside custom host & port
    assert "http://localhost" in hosted_origins
    assert "https://localhost" in hosted_origins
    assert "http://nas.local" in hosted_origins
    assert "https://nas.local" in hosted_origins
    assert "http://nas.local:9200" in hosted_origins
    assert "http://nas.local:5173" in hosted_origins

    explicit = ServerConfig(
        allowed_hosts=["nas.local"],
        allowed_origins=["https://custom.example"],
    )
    assert explicit.allowed_origins == ["https://custom.example"]

    disabled_cors = ServerConfig(allowed_hosts=["nas.local"], allowed_origins=[])
    assert disabled_cors.allowed_origins == []


def test_no_singleton_and_offline_export_openapi_in_broken_cwd(tmp_path: Path):
    with pytest.raises(ValidationError):
        ServerConfig.model_validate({"bind_host": "127.0.0.1", "unknown_field": True})

    assert not hasattr(config_mod, "_config")
    assert not hasattr(config_mod, "get_config")

    # Broken config.yaml in cwd must NOT break importing lifespan or exporting OpenAPI
    (tmp_path / "config.yaml").write_text("telegram:\n  token: old\n", encoding="utf-8")
    res_lifespan = subprocess.run(
        [sys.executable, "-c", "import copixiv.lifespan, copixiv.app"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_lifespan.returncode == 0, res_lifespan.stderr

    res_openapi = subprocess.run(
        [sys.executable, "-m", "copixiv.export_openapi"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_openapi.returncode == 0, res_openapi.stderr
    schema = json.loads(res_openapi.stdout)
    assert "paths" in schema
    assert "/api/novels" in schema["paths"]


def test_extract_legacy_settings_from_v2_config(tmp_path: Path):
    import importlib.util

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "migrate_to_v3.py"
    spec = importlib.util.spec_from_file_location("migrate_to_v3", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["migrate_to_v3"] = mod
    spec.loader.exec_module(mod)

    cfg = tmp_path / "legacy.yaml"
    cfg.write_text(
        "\n".join(
            [
                "database_url: postgresql+psycopg2://postgres@127.0.0.1:5433/copixiv",
                "proxy:",
                "  url: 127.0.0.1:20172",
                "batch_download:",
                "  naming: '{author_name}/{series_name}/#{series_index}_{title}_{id}'",
                "notifications:",
                "  - type: telegram",
                "    token: '123456:TESTTOKEN'",
                "    chat_id: 5947378292",
            ]
        ),
        encoding="utf-8",
    )
    extracted = mod._extract_legacy_settings(cfg)
    assert extracted == {
        "global_proxy_url": "http://127.0.0.1:20172",
        "batch_download_naming": "{author_name}/{series_name}/#{series_index}_{title}_{id}",
        "telegram_enabled": "true",
        "telegram_bot_token": "123456:TESTTOKEN",
        "telegram_chat_id": "5947378292",
    }


def test_load_config_raises_for_missing_explicit_path(tmp_path: Path):
    with pytest.raises(FileNotFoundError, match="Config file not found"):
        load_config(tmp_path / "does_not_exist.yaml")


@pytest.mark.asyncio
async def test_cidr_rejects_missing_peer_and_csrf_checks_all_fetch_site_headers():
    from copixiv.middleware import AllowedCidrMiddleware, CsrfProtectionMiddleware

    async def _ok(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def _noop_receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _invoke(mw, scope) -> int:
        sent: list[dict] = []

        async def _send(msg):
            sent.append(msg)

        await mw(scope, _noop_receive, _send)
        return int(sent[0]["status"])

    cidr = AllowedCidrMiddleware(_ok, allowed_cidrs=["127.0.0.0/8", "::1/128"])
    assert await _invoke(cidr, {"type": "http", "headers": []}) == 403
    assert await _invoke(cidr, {"type": "http", "client": (None, 0), "headers": []}) == 403
    assert await _invoke(cidr, {"type": "http", "client": ("", 0), "headers": []}) == 403
    assert await _invoke(cidr, {"type": "http", "client": ("127.0.0.1", 1234), "headers": []}) == 200

    csrf = CsrfProtectionMiddleware(_ok)
    assert (
        await _invoke(
            csrf,
            {
                "type": "http",
                "method": "POST",
                "headers": [
                    (b"sec-fetch-site", b"same-origin"),
                    (b"sec-fetch-site", b"cross-site"),
                ],
            },
        )
        == 403
    )
