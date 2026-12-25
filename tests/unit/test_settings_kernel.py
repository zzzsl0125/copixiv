"""Layer 1 unit tests: system settings validation, masking, timezone resolution, HTTP proxy rotation, and Telegram runtime notifier."""

from __future__ import annotations

from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import TaskResult
from copixiv.core.settings import (
    BROWSE_MIN_LIKE_MAX,
    BROWSE_MIN_TEXT_MAX,
    BROWSE_PAGE_SIZE_MAX,
    BROWSE_PAGE_SIZE_MIN,
    is_masked_secret,
    mask_secret_value,
    parse_bounded_int_setting,
    validate_batch_naming_template,
    validate_browse_min_like,
    validate_browse_min_text,
    validate_browse_order_by,
    validate_browse_page_size,
    validate_global_proxy_url,
)
from copixiv.core.time import resolve_local_timezone, timezone_display_name
from copixiv.notify.telegram import RuntimeTelegramNotifier
from copixiv.sources.http import SourceHttpManager


def _client_proxy_url(client: httpx.AsyncClient) -> str | None:
    """Inspect the active proxy URL mounted on an ``httpx.AsyncClient``, or ``None``."""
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


# ---------------------------------------------------------------------------
# 1. Proxy, naming template, secret masking, and browse validation helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("\t\n ", ""),
        ("127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("  127.0.0.1:7890  ", "http://127.0.0.1:7890"),
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("https://proxy.example:8443", "https://proxy.example:8443"),
        ("http://user:pass@127.0.0.1:7890", "http://user:pass@127.0.0.1:7890"),
    ],
)
def test_validate_global_proxy_url_accepts_and_normalizes(raw: str | None, expected: str):
    assert validate_global_proxy_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
        "ftp://127.0.0.1:21",
        "http://",
        "https://",
        "http://127.0.0.1:7890 /bad",
        "127.0.0.1 :7890",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:0",
        "http://127.0.0.1:notaport",
    ],
)
def test_validate_global_proxy_url_rejects_invalid(raw: str):
    with pytest.raises(ValidationError):
        validate_global_proxy_url(raw)


def test_validate_batch_naming_template():
    assert validate_batch_naming_template("  {author_name}/{title}_{id}  ") == "{author_name}/{title}_{id}"
    assert validate_batch_naming_template("{id}") == "{id}"

    for invalid in ("", "   ", "{author_name}/{title}", "{title}_{series_index}"):
        with pytest.raises(ValidationError):
            validate_batch_naming_template(invalid)


def test_mask_secret_value_and_is_masked_secret():
    assert mask_secret_value(None) == ""
    assert mask_secret_value("") == ""
    assert mask_secret_value("a") == "****"
    assert mask_secret_value("1234") == "****"
    assert mask_secret_value("12345") == "****2345"
    assert mask_secret_value("tok_secret_abcd") == "****abcd"

    assert is_masked_secret("****") is True
    assert is_masked_secret("****abcd") is True
    assert is_masked_secret(None) is False
    assert is_masked_secret("") is False
    assert is_masked_secret("***abcd") is False
    assert is_masked_secret("tok_secret_abcd") is False


def test_browse_validation_helpers():
    # Valid boundary values
    assert validate_browse_min_like(0) == 0
    assert validate_browse_min_like(500) == 500
    assert validate_browse_min_like(BROWSE_MIN_LIKE_MAX) == BROWSE_MIN_LIKE_MAX

    assert validate_browse_min_text(0) == 0
    assert validate_browse_min_text(3000) == 3000
    assert validate_browse_min_text(BROWSE_MIN_TEXT_MAX) == BROWSE_MIN_TEXT_MAX

    assert validate_browse_order_by("random") == "random"
    assert validate_browse_order_by("like") == "like"
    assert validate_browse_order_by("create_time") == "create_time"
    assert validate_browse_order_by("  like  ") == "like"

    assert validate_browse_page_size(BROWSE_PAGE_SIZE_MIN) == BROWSE_PAGE_SIZE_MIN
    assert validate_browse_page_size(30) == 30
    assert validate_browse_page_size(BROWSE_PAGE_SIZE_MAX) == BROWSE_PAGE_SIZE_MAX

    # Out-of-bounds and wrong-type rejections (including bools for ints)
    for bad_like in (-1, BROWSE_MIN_LIKE_MAX + 1, True, False, "500"):
        with pytest.raises(ValidationError):
            validate_browse_min_like(bad_like)  # type: ignore[arg-type]

    for bad_text in (-1, BROWSE_MIN_TEXT_MAX + 1, True, False, 12.5):
        with pytest.raises(ValidationError):
            validate_browse_min_text(bad_text)  # type: ignore[arg-type]

    for bad_order in ("", "   ", "view", "title", 123):
        with pytest.raises(ValidationError):
            validate_browse_order_by(bad_order)  # type: ignore[arg-type]

    for bad_page in (BROWSE_PAGE_SIZE_MIN - 1, BROWSE_PAGE_SIZE_MAX + 1, True, False, "30"):
        with pytest.raises(ValidationError):
            validate_browse_page_size(bad_page)  # type: ignore[arg-type]

    # Bounded int fallback parsing
    assert parse_bounded_int_setting(None, default=30, min_value=10, max_value=100) == 30
    assert parse_bounded_int_setting("   ", default=30, min_value=10, max_value=100) == 30
    assert parse_bounded_int_setting("abc", default=30, min_value=10, max_value=100) == 30
    assert parse_bounded_int_setting("9", default=30, min_value=10, max_value=100) == 30
    assert parse_bounded_int_setting("101", default=30, min_value=10, max_value=100) == 30
    assert parse_bounded_int_setting(" 45 ", default=30, min_value=10, max_value=100) == 45


# ---------------------------------------------------------------------------
# 2. Timezone resolution helpers
# ---------------------------------------------------------------------------


def test_resolve_local_timezone_and_display_name(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TZ", "UTC")
    tz_utc = resolve_local_timezone()
    assert isinstance(tz_utc, ZoneInfo)
    assert tz_utc.key == "UTC"
    assert timezone_display_name(tz_utc) == "UTC"

    monkeypatch.setenv("TZ", "Asia/Tokyo")
    tz_tokyo = resolve_local_timezone()
    assert isinstance(tz_tokyo, ZoneInfo)
    assert timezone_display_name(tz_tokyo) == "Asia/Tokyo"

    # Invalid TZ must fall back gracefully without raising
    monkeypatch.setenv("TZ", "Invalid/No_Such_Timezone")
    fallback_tz = resolve_local_timezone()
    assert fallback_tz is not None
    assert timezone_display_name(fallback_tz)

    # Non-ZoneInfo tzinfo display name
    assert timezone_display_name(timezone(timedelta(hours=8))) == "UTC+08:00"


# ---------------------------------------------------------------------------
# 3. SourceHttpManager global client & proxy rotation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_http_manager_global_client_rotation_and_cleanup():
    manager = SourceHttpManager(global_proxy_url="127.0.0.1:7890")
    assert manager.global_proxy_url == "http://127.0.0.1:7890"

    # Changing proxy before global client is initialized updates URL without retiring anything
    assert manager.set_global_proxy("http://127.0.0.1:7890") is False
    assert manager.set_global_proxy("127.0.0.1:8888") is True
    assert manager.global_proxy_url == "http://127.0.0.1:8888"
    assert manager._retired == []

    # Lazily create global client
    c1 = manager.get_global_client()
    assert not c1.is_closed
    assert manager.get_global_client() is c1
    assert _client_proxy_url(c1) == "http://127.0.0.1:8888"

    # Equivalent normalized proxy returns False and does not rotate
    assert manager.set_global_proxy("  http://127.0.0.1:8888 ") is False
    assert manager.get_global_client() is c1
    assert manager._retired == []

    # Different proxy returns True, retires c1, and rotates to a fresh open c2
    assert manager.set_global_proxy("127.0.0.1:20172") is True
    assert manager.global_proxy_url == "http://127.0.0.1:20172"
    assert manager._retired == [c1]
    c2 = manager.get_global_client()
    assert c2 is not c1
    assert not c2.is_closed
    assert _client_proxy_url(c2) == "http://127.0.0.1:20172"

    # aclose_retired closes c1 while leaving c2 open
    await manager.aclose_retired()
    assert c1.is_closed is True
    assert c2.is_closed is False
    assert manager._retired == []

    # Clearing global proxy rotates c2 and opens a direct client c3
    assert manager.set_global_proxy("") is True
    assert manager.global_proxy_url is None
    assert manager.set_global_proxy(None) is False
    assert manager._retired == [c2]
    c3 = manager.get_global_client()
    assert c3 is not c2
    assert not c3.is_closed
    assert _client_proxy_url(c3) is None

    # Also register a source client and verify aclose() shuts down everything
    src_client = manager.configure_source("pixiv", proxy_mode="inherit")
    assert not src_client.is_closed

    await manager.aclose()
    assert c2.is_closed is True
    assert c3.is_closed is True
    assert src_client.is_closed is True
    assert manager._retired == []
    assert manager._global_client is None
    assert manager._entries == {}


# ---------------------------------------------------------------------------
# 4. RuntimeTelegramNotifier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_telegram_notifier_reconfigure_send_and_test_message():
    token = "123456:SECRET_RUNTIME_TOKEN"
    chat_id = "999900"

    async with httpx.AsyncClient() as client1, httpx.AsyncClient() as client2:
        active_client = client1
        getter_calls = 0

        def _get_client() -> httpx.AsyncClient:
            nonlocal getter_calls
            getter_calls += 1
            return active_client

        notifier = RuntimeTelegramNotifier(
            http_client_getter=_get_client,
            enabled=False,
            token=token,
            chat_id=chat_id,
        )
        assert notifier.snapshot() == (False, token, chat_id)

        # Disabled notifier skips HTTP calls completely
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            await notifier.send_task_result("t_disabled", "success", result=TaskResult(summary="ok"))
            assert route.call_count == 0
            assert getter_calls == 0

        # Enabled but missing token/chat_id skips HTTP calls
        notifier.reconfigure(enabled=True, token="   ", chat_id=chat_id)
        assert notifier.snapshot() == (True, "", chat_id)
        await notifier.send_task_result("t_no_token", "success", result=TaskResult(summary="ok"))
        assert getter_calls == 0

        notifier.reconfigure(enabled=True, token=f"  {token}  ", chat_id=f" {chat_id} ")
        assert notifier.snapshot() == (True, token, chat_id)

        # Enabled + configured sends via http_client_getter
        with respx.mock(assert_all_called=True) as mock:
            route = mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            await notifier.send_task_result("t_enabled", "success", result=TaskResult(summary="done"))
            assert route.call_count == 1
            assert getter_calls == 1

        # Swapping client returned by getter takes effect on subsequent calls
        active_client = client2
        with respx.mock(assert_all_called=True) as mock:
            route = mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            await notifier.send_task_result("t_swapped", "success", result=TaskResult(summary="done2"))
            assert route.call_count == 1
            assert getter_calls == 2

        # send_test_message: missing token / chat_id validation tuples
        notifier.reconfigure(enabled=False, token="", chat_id="")
        ok, msg, latency = await notifier.send_test_message()
        assert (ok, msg, latency) == (False, "请先填写 Telegram Bot Token", None)

        ok, msg, latency = await notifier.send_test_message(token=token, chat_id="")
        assert (ok, msg, latency) == (False, "请先填写 Telegram Chat ID", None)

        # Masked token without stored secret still reports missing token
        ok, msg, latency = await notifier.send_test_message(token="****OKEN", chat_id=chat_id)
        assert (ok, msg, latency) == (False, "请先填写 Telegram Bot Token", None)

        # Restore stored credentials and verify 200 OK
        notifier.reconfigure(enabled=True, token=token, chat_id=chat_id)
        with respx.mock(assert_all_called=True) as mock:
            route = mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            ok, msg, latency = await notifier.send_test_message()
            assert ok is True
            assert msg == "Telegram 测试通知发送成功"
            assert isinstance(latency, int)
            assert latency >= 0
            assert route.call_count == 1

        # Telegram 400 JSON error redacts token
        with respx.mock(assert_all_called=True) as mock:
            mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                return_value=httpx.Response(
                    400,
                    json={"ok": False, "description": f"Bad Request: invalid bot{token}"},
                )
            )
            ok, msg, latency = await notifier.send_test_message()
            assert ok is False
            assert msg.startswith("发送失败：")
            assert "***" in msg
            assert token not in msg
            assert isinstance(latency, int)
            assert latency >= 0

        # Network ConnectError redacts token
        with respx.mock(assert_all_called=True) as mock:
            mock.post(f"https://api.telegram.org/bot{token}/sendMessage").mock(
                side_effect=httpx.ConnectError(
                    f"failed reaching https://api.telegram.org/bot{token}/sendMessage"
                )
            )
            ok, msg, latency = await notifier.send_test_message()
            assert ok is False
            assert msg.startswith("网络错误：")
            assert "***" in msg
            assert token not in msg
            assert isinstance(latency, int)
            assert latency >= 0
