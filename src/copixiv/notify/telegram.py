"""Telegram notifier — pure message formatting + httpx client with tenacity."""

from __future__ import annotations

import asyncio
import html
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
)

from copixiv.core.models import TaskResult
from copixiv.core.settings import is_masked_secret, mask_secret_value
from copixiv.log import logger

TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_MAX_CAPTION_LEN = 1024

_MAX_TASK_NAME_LEN = 120
_MAX_DETAIL_LEN = 3000
_TRUNCATED_NOTE = "…（已截断，请在任务历史查看完整信息）"


def _escape(text: str) -> str:
    """Escape user-provided text for Telegram HTML parse mode."""
    return html.escape(text, quote=False)


def _truncate(text: str, limit: int) -> str:
    """Truncate *text* to *limit* chars, appending a task-history note when cut."""
    if len(text) <= limit:
        return text
    keep = max(limit - len(_TRUNCATED_NOTE), 0)
    return text[:keep] + _TRUNCATED_NOTE


def _truncate_html(text: str, limit: int) -> str:
    """Truncate Telegram HTML to at most *limit* chars without splitting tags or entities."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    out: list[str] = []
    out_len = 0
    open_tags: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        closing_len = sum(len(t) + 3 for t in open_tags)
        if text[i] == "<":
            end = text.find(">", i + 1)
            if end == -1:
                break
            token = text[i : end + 1]
            is_close = token.startswith("</")
            tag_body = token[2:-1] if is_close else token[1:-1]
            tag_name = tag_body.split()[0].rstrip("/").lower() if tag_body.strip() else ""
            if is_close:
                if out_len + len(token) > limit:
                    break
                out.append(token)
                out_len += len(token)
                if open_tags and open_tags[-1] == tag_name:
                    open_tags.pop()
                elif tag_name in open_tags:
                    while open_tags and open_tags.pop() != tag_name:
                        pass
            else:
                self_closing = token.endswith("/>") or tag_name in ("br",)
                extra_close = 0 if self_closing else len(tag_name) + 3
                if out_len + len(token) + closing_len + extra_close > limit:
                    break
                out.append(token)
                out_len += len(token)
                if tag_name and not self_closing:
                    open_tags.append(tag_name)
            i = end + 1
            continue
        if text[i] == "&":
            semi = text.find(";", i + 1)
            token = text[i : semi + 1] if (semi != -1 and semi - i <= 10) else text[i]
        else:
            token = text[i]
        if out_len + len(token) + closing_len > limit:
            break
        out.append(token)
        out_len += len(token)
        i += len(token)
    for tag_name in reversed(open_tags):
        out.append(f"</{tag_name}>")
    return "".join(out)


@dataclass(frozen=True)
class TelegramMessagePayload:
    """Formatted notification ready for transport."""

    text: str
    document_content: str | None = None
    document_name: str | None = None


def format_task_notification(
    task_name: str,
    status: str,
    duration: float | None = None,
    error: str | None = None,
    result: TaskResult | None = None,
) -> TelegramMessagePayload:
    """Render a :class:`TaskResult` or failure notice into Telegram HTML payload."""
    safe_task_name = _escape(_truncate(task_name, _MAX_TASK_NAME_LEN))
    if status != "success":
        safe_error = _escape(_truncate(error or "Unknown error", _MAX_DETAIL_LEN))
        text = "\n".join(
            [
                "❌ <b>Task Failed</b>",
                f"<b>Task:</b> <code>{safe_task_name}</code>",
                "<b>Status:</b> failed",
                f"<b>Error:</b> <code>{safe_error}</code>",
            ]
        )
        return TelegramMessagePayload(text=text)

    dur = f"{duration:.2f}s" if duration is not None else "N/A"
    titles = result.new_novel_titles if result else []
    count = result.new_novel_count if result else 0
    summary = result.summary if result else ""
    failed_count = len(result.failed_ids) if result else 0

    lines = [
        "✅ <b>Task Completed</b>",
        f"<b>Task:</b> <code>{safe_task_name}</code>",
        "<b>Status:</b> success",
        f"<b>Duration:</b> <code>{dur}</code>",
    ]

    if titles:
        lines.append(f"<b>New Novels:</b> <code>{count}</code>")
        if failed_count:
            lines.append(f"<b>Failed:</b> <code>{failed_count}</code>")
        text = "\n".join(lines)
        if len(titles) > 10:
            from copixiv.core.naming import safe_filename

            file_content = "\n".join(titles)
            file_name = safe_filename(f"{task_name}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}") + ".txt"
            return TelegramMessagePayload(
                text=text,
                document_content=file_content,
                document_name=file_name,
            )
        lines.append("<b>Novels:</b>")
        for title in titles:
            lines.append(f"- <code>{_escape(title)}</code>")
        return TelegramMessagePayload(text="\n".join(lines))

    if summary:
        lines.append(f"<b>Result:</b> {_escape(_truncate(summary, _MAX_DETAIL_LEN))}")
    else:
        lines.append(f"<b>New Novels:</b> <code>{count}</code>")
    return TelegramMessagePayload(text="\n".join(lines))


class _RetryableTelegramError(RuntimeError):
    def __init__(self, msg: str, *, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(msg)


def _extract_retry_after(resp: httpx.Response) -> float | None:
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            params = payload.get("parameters")
            if isinstance(params, dict) and params.get("retry_after") is not None:
                return min(max(float(params["retry_after"]), 0.1), 60.0)
    except ValueError:
        pass
    header = resp.headers.get("retry-after")
    if header:
        try:
            return min(max(float(header.strip()), 0.1), 60.0)
        except ValueError:
            pass
    return None


class TelegramNotifier:
    """Sends task-completion notifications to a Telegram chat."""

    def __init__(
        self,
        token: str,
        chat_id: str | int,
        http_client: httpx.AsyncClient,
        *,
        max_attempts: int = 3,
    ) -> None:
        self._token: str = token
        self._chat_id: str = str(chat_id).strip() if chat_id is not None else ""
        self._message_url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        self._document_url = f"https://api.telegram.org/bot{self._token}/sendDocument"
        self._client = http_client
        self._max_attempts = max(max_attempts, 1)

    async def send_task_result(
        self,
        task_name: str,
        status: str,
        duration: float | None = None,
        error: str | None = None,
        result: TaskResult | None = None,
    ) -> None:
        """Send a formatted task-completion notification via Telegram."""
        if not self._token or not self._chat_id:
            logger.debug("Telegram not configured — skipping notification.")
            return

        payload = format_task_notification(
            task_name=task_name,
            status=status,
            duration=duration,
            error=error,
            result=result,
        )
        if payload.document_content is not None and payload.document_name is not None:
            await self._send_document(
                _truncate_html(payload.text, TELEGRAM_MAX_CAPTION_LEN),
                payload.document_content,
                payload.document_name,
            )
            return

        await self._send_message(_truncate_html(payload.text, TELEGRAM_MAX_MESSAGE_LEN))

    async def _post_with_retry(
        self,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> None:
        client = self._client

        def _wait(retry_state: RetryCallState) -> float:
            exc = retry_state.outcome.exception() if retry_state.outcome else None
            if isinstance(exc, _RetryableTelegramError) and exc.retry_after is not None:
                return exc.retry_after
            attempt = max(retry_state.attempt_number - 1, 0)
            return min(1.0 * (2**attempt), 16.0)

        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._max_attempts),
            retry=retry_if_exception_type(
                (_RetryableTelegramError, httpx.TransportError, httpx.TimeoutException)
            ),
            wait=_wait,
            sleep=asyncio.sleep,
            reraise=True,
        ):
            with attempt:
                resp = await client.post(
                    url,
                    json=json_body,
                    data=data,
                    files=files,
                    timeout=timeout,
                )
                if resp.status_code == 429:
                    retry_after = _extract_retry_after(resp)
                    raise _RetryableTelegramError(
                        "Telegram 429 rate limit",
                        retry_after=retry_after,
                    )
                if resp.status_code >= 500:
                    raise _RetryableTelegramError(f"Telegram HTTP {resp.status_code}")
                resp.raise_for_status()

    async def _send_message(self, text: str) -> None:
        try:
            await self._post_with_retry(
                self._message_url,
                json_body={
                    "chat_id": self._chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                },
                timeout=10.0,
            )
            logger.info("Telegram notification sent successfully.")
        except Exception as exc:
            logger.error(
                "Failed to send Telegram message: {}",
                self._redact(str(exc) or type(exc).__name__),
            )

    async def _send_document(
        self,
        caption: str,
        file_content: str,
        file_name: str,
    ) -> None:
        try:
            await self._post_with_retry(
                self._document_url,
                data={
                    "chat_id": self._chat_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                },
                files={
                    "document": (
                        file_name,
                        file_content.encode("utf-8"),
                        "text/plain",
                    )
                },
                timeout=20.0,
            )
            logger.info("Telegram document sent successfully.")
        except Exception as exc:
            logger.error(
                "Failed to send Telegram document: {}",
                self._redact(str(exc) or type(exc).__name__),
            )

    def _redact(self, message: str) -> str:
        if not self._token:
            return message
        mask = mask_secret_value(self._token)
        redacted = message.replace(self._token, mask)
        encoded = quote(self._token, safe="")
        if encoded != self._token:
            redacted = redacted.replace(encoded, mask)
        return redacted

    async def send_test_message(self) -> tuple[bool, str, int]:
        """Send a single unretried test notification and return ``(ok, message, latency_ms)``."""
        started = time.monotonic()
        try:
            resp = await self._client.post(
                self._message_url,
                json={
                    "chat_id": self._chat_id,
                    "text": "✅ <b>Copixiv 通知测试</b>\nTelegram 通知配置正常。",
                    "parse_mode": "HTML",
                },
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return False, f"网络错误：{self._redact(str(exc) or type(exc).__name__)}", latency_ms

        latency_ms = max(0, round((time.monotonic() - started) * 1000))
        payload: dict[str, Any] | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            payload = None

        if resp.status_code == 200 and payload is not None and payload.get("ok") is True:
            return True, "Telegram 测试通知发送成功", latency_ms

        detail = ""
        if payload is not None and isinstance(payload.get("description"), str):
            detail = payload["description"].strip()
        if not detail:
            body_text = resp.text.strip()
            detail = f"Telegram HTTP {resp.status_code}" + (f": {body_text[:200]}" if body_text else "")
        return False, f"发送失败：{self._redact(detail)}", latency_ms


class RuntimeTelegramNotifier:
    """Thread-safe hot-reconfigurable Telegram notifier delegating HTTP client lookup."""

    def __init__(
        self,
        *,
        http_client_getter: Callable[[], httpx.AsyncClient],
        enabled: bool = False,
        token: str = "",
        chat_id: str = "",
    ) -> None:
        self._http_client_getter = http_client_getter
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._token = token.strip() if isinstance(token, str) else ""
        self._chat_id = str(chat_id).strip() if chat_id is not None else ""

    def reconfigure(self, *, enabled: bool, token: str, chat_id: str) -> None:
        """Atomically update active notification credentials and enabled state."""
        cleaned_token = token.strip()
        cleaned_chat_id = str(chat_id).strip() if chat_id is not None else ""
        with self._lock:
            self._enabled = bool(enabled)
            self._token = cleaned_token
            self._chat_id = cleaned_chat_id

    def snapshot(self) -> tuple[bool, str, str]:
        """Return the current ``(enabled, token, chat_id)`` snapshot."""
        with self._lock:
            return self._enabled, self._token, self._chat_id

    async def send_task_result(
        self,
        task_name: str,
        status: str,
        duration: float | None = None,
        error: str | None = None,
        result: TaskResult | None = None,
    ) -> None:
        """Send task completion notification if Telegram is enabled and configured."""
        enabled, token, chat_id = self.snapshot()
        if not enabled or not token or not chat_id:
            logger.debug("Telegram disabled or unconfigured — skipping notification.")
            return
        notifier = TelegramNotifier(
            token=token,
            chat_id=chat_id,
            http_client=self._http_client_getter(),
        )
        await notifier.send_task_result(
            task_name=task_name,
            status=status,
            duration=duration,
            error=error,
            result=result,
        )

    async def send_test_message(
        self,
        *,
        token: str | None = None,
        chat_id: str | None = None,
    ) -> tuple[bool, str, int | None]:
        """Send a live test message using explicit inputs (if non-masked) or stored snapshot."""
        _, stored_token, stored_chat_id = self.snapshot()
        cleaned_token = token.strip() if isinstance(token, str) else ""
        eff_token = cleaned_token if cleaned_token and not is_masked_secret(cleaned_token) else stored_token
        cleaned_chat_id = str(chat_id).strip() if chat_id is not None else ""
        eff_chat_id = cleaned_chat_id if cleaned_chat_id else stored_chat_id

        if not eff_token:
            return False, "请先填写 Telegram Bot Token", None
        if not eff_chat_id:
            return False, "请先填写 Telegram Chat ID", None

        notifier = TelegramNotifier(
            token=eff_token,
            chat_id=eff_chat_id,
            http_client=self._http_client_getter(),
        )
        return await notifier.send_test_message()


__all__ = [
    "RuntimeTelegramNotifier",
    "TELEGRAM_MAX_CAPTION_LEN",
    "TELEGRAM_MAX_MESSAGE_LEN",
    "TelegramMessagePayload",
    "TelegramNotifier",
    "format_task_notification",
]
