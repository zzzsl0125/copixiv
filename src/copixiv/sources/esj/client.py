"""Async HTTP transport client for ESJZone with pacing, auth, and unlock flow."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import MappingProxyType
from typing import TypeVar
from urllib.parse import quote, urljoin
from weakref import WeakKeyDictionary

import httpx
from pydantic import JsonValue
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt

from copixiv.core.exceptions import DomainError, NotFoundError, SourceChallengeError, ValidationError
from copixiv.core.models import SOURCE_ESJ
from copixiv.core.sources import (
    SourceCredentialRecord,
    SourceRuntimeConfig,
    SourceTestResult,
    validate_esj_base_url,
)
from copixiv.log import logger
from copixiv.pixiv.http import parse_retry_after
from copixiv.sources.esj.parser import (
    extract_jinjing_token,
    is_challenge_html,
    is_password_challenge_html,
)
from copixiv.sources.http import SourceHttpManager

_RETRYABLE_HTTP_STATUS: frozenset[int] = frozenset({429, 500, 502, 504})
_MAX_RETRIES = 2
_BACKOFF_BASE = 0.5
_BACKOFF_CAP = 10.0

_T = TypeVar("_T")

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PROFILE_NAME_RE = re.compile(r"""href=["'][^"']*/my/profile\?uid=(\d+)[^"']*["'][^>]*>([^<]+)<""")

ESJ_CATEGORY_LABELS: Mapping[int, str] = MappingProxyType(
    {
        0: "全部",
        1: "日轻",
        2: "原创",
        3: "韩轻",
    }
)
ESJ_SORT_LABELS: Mapping[int, str] = MappingProxyType(
    {
        1: "最新更新",
        2: "最新上架",
        3: "最高评分",
        4: "最多观看",
        5: "最多文章",
        6: "最多讨论",
        7: "最多收藏",
        8: "最多字数",
    }
)
ESJ_SORT_DISPLAY_ORDER: tuple[int, ...] = (7, 1, 8, 3, 4, 5, 6, 2)

ESJ_CATEGORIES: frozenset[int] = frozenset(ESJ_CATEGORY_LABELS)
ESJ_SORTS: frozenset[int] = frozenset(ESJ_SORT_LABELS)

ESJ_CATEGORY_OPTIONS: tuple[JsonValue, ...] = tuple(
    {"value": code, "label": f"{label} ({code})"} for code, label in ESJ_CATEGORY_LABELS.items()
)
ESJ_SORT_OPTIONS: tuple[JsonValue, ...] = tuple(
    {"value": code, "label": f"{ESJ_SORT_LABELS[code]} ({code})"} for code in ESJ_SORT_DISPLAY_ORDER
)


def validate_esj_list_params(category: int, sort: int, page: int = 1) -> None:
    """Validate ESJ category, sort, and page parameters."""
    if category not in ESJ_CATEGORIES:
        raise ValidationError("ESJ 分类仅支持 0（全部）/ 1（日轻）/ 2（原创）/ 3（韩轻）")
    if sort not in ESJ_SORTS:
        raise ValidationError("ESJ 排序仅支持 1 ~ 8（推荐 7=最多收藏、1=最新更新）")
    if page < 1:
        raise ValidationError("ESJ 页码必须大于等于 1")


class EsjError(DomainError):
    """Base domain/transport error raised by the ESJZone client."""


class EsjChallengeError(EsjError, SourceChallengeError):
    """Raised when Cloudflare Turnstile, WAF, or HTTP 403/503 blocks access."""


class EsjPasswordRequiredError(EsjError):
    """Raised when a chapter requires a password or password unlock fails."""


class EsjNotFoundError(EsjError, NotFoundError):
    """Raised when an ESJZone book or chapter does not exist (HTTP 404)."""


class EsjRequestError(EsjError):
    """Raised on non-404/403/503 HTTP errors or network failures."""

    def __init__(self, detail: str = "", *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(detail)


def normalize_esj_base_url(raw: str | None) -> str:
    """Validate and normalize an ESJZone base URL (defaulting blank input, blocking SSRF targets)."""
    return validate_esj_base_url(raw)


def resolve_esj_base_url(runtime: SourceRuntimeConfig) -> str:
    """Resolve the effective normalized ESJZone base URL from *runtime*."""
    raw = runtime.values.get("base_url")
    return normalize_esj_base_url(raw if isinstance(raw, str) else None)


def resolve_chapter_password(
    book_id: str,
    chapter_id: str,
    runtime: SourceRuntimeConfig,
    explicit_password: str | None = None,
) -> str | None:
    """Resolve chapter password: explicit arg > ``book/chapter`` > ``book/*`` > ``book`` > ``*``."""
    if explicit_password is not None and explicit_password.strip():
        return explicit_password
    raw_map = runtime.values.get("chapter_passwords")
    if not isinstance(raw_map, Mapping):
        return None
    for candidate in (f"{book_id}/{chapter_id}", f"{book_id}/*", book_id, "*"):
        val = raw_map.get(candidate)
        if isinstance(val, str) and val != "":
            return val
    return None


def _select_credential(credentials: Sequence[SourceCredentialRecord]) -> SourceCredentialRecord | None:
    ordered = sorted((c for c in credentials if c.valid), key=lambda c: (c.sort_index, c.id))
    for cred in ordered:
        if cred.kind == "cookie":
            cookie_val = cred.secret.get("cookie")
            if isinstance(cookie_val, str) and cookie_val.strip():
                return cred
        elif cred.kind == "password":
            user_val = cred.secret.get("username")
            pass_val = cred.secret.get("password")
            if (
                isinstance(user_val, str)
                and bool(user_val.strip())
                and isinstance(pass_val, str)
                and bool(pass_val)
            ):
                return cred
    return None


def _parse_cookie_items(cookie_str: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for segment in cookie_str.split(";"):
        part = segment.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        clean_name = name.strip()
        if clean_name:
            items.append((clean_name, value.strip()))
    return items


def _parse_cookie_pairs(cookie_str: str) -> dict[str, str]:
    return dict(_parse_cookie_items(cookie_str))


def _extract_client_cookie_items(client: httpx.AsyncClient, request_url: str) -> list[tuple[str, str]]:
    if not client.cookies.jar:
        return []
    probe = httpx.Request("GET", request_url)
    client.cookies.set_cookie_header(probe)
    header_val = probe.headers.get("cookie")
    return _parse_cookie_items(header_val) if header_val else []


def _build_request_headers(
    base_url: str,
    client: httpx.AsyncClient,
    cookie_str: str | None,
    extra_headers: Mapping[str, str] | None = None,
    *,
    request_url: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Referer": f"{base_url}/",
        "Accept-Language": "zh-TW,zh-CN;q=0.9,zh;q=0.8,en;q=0.7",
    }
    if cookie_str:
        parsed_cred = _parse_cookie_pairs(cookie_str)
        target_url = request_url or f"{base_url}/"
        client_items = _extract_client_cookie_items(client, target_url)
        client_names = {name for name, _ in client_items}
        merged_items = [
            *((k, v) for k, v in parsed_cred.items() if k not in client_names),
            *client_items,
        ]
        if merged_items:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in merged_items)
        else:
            headers["Cookie"] = cookie_str.strip()
    if extra_headers:
        headers.update(extra_headers)
    return headers


def _has_cf_challenge_header(resp: httpx.Response) -> bool:
    return resp.headers.get("cf-mitigated", "").strip().lower() == "challenge"


def _check_response(resp: httpx.Response, *, url: str) -> str:
    if resp.status_code in (403, 503):
        raise EsjChallengeError(
            f"ESJZone 返回 HTTP {resp.status_code}（可能触发 Cloudflare/WAF 验证或节点被屏蔽），"
            f"请检查代理或 Cookie：{url}"
        )
    if _has_cf_challenge_header(resp):
        raise EsjChallengeError(
            f"ESJZone 返回 Cloudflare Turnstile/人机验证页面，请检查代理或更新 Cookie：{url}"
        )
    if resp.status_code == 404:
        raise EsjNotFoundError(f"ESJZone 页面不存在（HTTP 404）：{url}")
    text = resp.text
    if is_challenge_html(text):
        raise EsjChallengeError(
            f"ESJZone 返回 Cloudflare Turnstile/人机验证页面，请检查代理或更新 Cookie：{url}"
        )
    if resp.status_code >= 400:
        raise EsjRequestError(
            f"ESJZone 请求失败（HTTP {resp.status_code}）：{url}",
            status_code=resp.status_code,
        )
    return text


def _is_logged_in_profile_html(html: str) -> bool:
    lowered = html.lower()
    has_logout = "/my/logout" in lowered or "登出" in html
    has_login_cue = "inc/mem_login" in lowered or 'name="pwd"' in lowered or "/my/login" in lowered
    return not (has_login_cue and not has_logout)


def _extract_profile_summary(html: str, fallback: str) -> str:
    match = _PROFILE_NAME_RE.search(html)
    if match:
        uid, name = match.group(1), match.group(2).strip()
        if name:
            return f"{name} (uid:{uid})"
        return f"uid:{uid}"
    return fallback


class _RetryableEsjStatusError(Exception):
    """Internal signal for tenacity to retry transient HTTP 429/500/502/504 responses."""

    def __init__(self, response: httpx.Response, *, retry_after: float | None = None) -> None:
        self.response = response
        self.retry_after = retry_after
        super().__init__(f"HTTP {response.status_code}")


def _is_retryable_esj_exc(exc: BaseException) -> bool:
    return isinstance(exc, (_RetryableEsjStatusError, httpx.HTTPError))


def _is_login_redirect_response(resp: httpx.Response) -> bool:
    """True when *resp* redirected to (or landed on) an ESJZone login page."""
    if "/my/login" in str(resp.url).lower() or "inc/mem_login" in str(resp.url).lower():
        return True
    return any("login" in r.headers.get("location", "").lower() for r in resp.history)


def _response_has_new_cookie(resp: httpx.Response) -> bool:
    return bool(resp.cookies) or bool(resp.headers.get_list("set-cookie"))


def _verify_login_response(resp: httpx.Response, url: str) -> None:
    """Verify ``POST /inc/mem_login.php`` actually established a session."""
    text = _check_response(resp, url=url)
    if text.lstrip().startswith("{"):
        try:
            payload = resp.json()
        except ValueError as exc:
            raise EsjRequestError(f"ESJZone 登录失败：响应 JSON 无效 ({url})") from exc
        if not isinstance(payload, dict):
            raise EsjRequestError(f"ESJZone 登录失败：响应格式异常 ({url})")
        status_val = payload.get("status")
        if status_val is not None and str(status_val) != "200":
            msg = str(payload.get("msg") or "账号或密码错误")
            raise EsjRequestError(f"ESJZone 登录失败：{msg}")
        if payload.get("success") is False or payload.get("error"):
            msg = str(payload.get("msg") or payload.get("error") or "登录失败")
            raise EsjRequestError(f"ESJZone 登录失败：{msg}")
        return

    # Non-JSON HTML response: require positive proof of login rather than assuming HTTP 200 succeeded.
    if _is_login_redirect_response(resp) or not _is_logged_in_profile_html(text):
        raise EsjRequestError("ESJZone 登录失败：返回登录页面或账号密码错误")
    lowered = text.lower()
    has_logout = "/my/logout" in lowered or "登出" in text
    if not (_response_has_new_cookie(resp) or has_logout):
        raise EsjRequestError("ESJZone 登录失败：响应未包含有效的登录状态或会话 Cookie")


class EsjClient:
    """Rate-limited async HTTP client for ESJZone HTML fetching and auth."""

    def __init__(
        self,
        http_manager: SourceHttpManager | None = None,
        *,
        default_request_interval: float = 1.0,
    ) -> None:
        self._http_manager = http_manager if http_manager is not None else SourceHttpManager()
        self._owns_http_manager = http_manager is None
        self._default_request_interval = max(0.0, float(default_request_interval))
        self._last_request_end: float = 0.0
        self._locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
        self._logged_in_sessions: WeakKeyDictionary[httpx.AsyncClient, set[tuple[str, int, str]]] = (
            WeakKeyDictionary()
        )

    @property
    def http_manager(self) -> SourceHttpManager:
        """Return the underlying :class:`SourceHttpManager`."""
        return self._http_manager

    def reconfigure(self, *, request_interval_sec: float | None = None) -> None:
        """Update default request pacing interval."""
        if request_interval_sec is not None:
            self._default_request_interval = max(0.0, float(request_interval_sec))

    def reset_session(self) -> None:
        """Clear cached password-login session markers and client cookies."""
        self._logged_in_sessions.clear()
        self._http_manager.clear_cookies(SOURCE_ESJ)

    async def aclose(self) -> None:
        """Close the internal ``SourceHttpManager`` if owned by this client."""
        if self._owns_http_manager:
            await self._http_manager.aclose()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    def _resolve_interval(self, runtime: SourceRuntimeConfig) -> float:
        raw = runtime.values.get("request_interval_sec", self._default_request_interval)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return self._default_request_interval

    async def _throttled(
        self,
        runtime: SourceRuntimeConfig,
        call: Callable[[], Awaitable[_T]],
    ) -> _T:
        async with self._get_lock():
            interval = self._resolve_interval(runtime)
            if interval > 0 and self._last_request_end > 0:
                elapsed = time.monotonic() - self._last_request_end
                if elapsed < interval:
                    await asyncio.sleep(interval - elapsed)
            try:
                return await call()
            finally:
                self._last_request_end = time.monotonic()

    @staticmethod
    def _esj_wait_seconds(retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if isinstance(exc, _RetryableEsjStatusError) and exc.retry_after is not None:
            return exc.retry_after
        attempt = max(retry_state.attempt_number - 1, 0)
        return min(_BACKOFF_BASE * (2**attempt), _BACKOFF_CAP)

    async def _send(
        self,
        client: httpx.AsyncClient,
        runtime: SourceRuntimeConfig,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> httpx.Response:
        total_attempts = _MAX_RETRIES + 1

        def _log_retry(retry_state: RetryCallState) -> None:
            exc = retry_state.outcome.exception() if retry_state.outcome else None
            logger.debug(
                "ESJZone 请求重试 ({}/{}) {} {}: {}",
                retry_state.attempt_number,
                total_attempts,
                method,
                url,
                exc,
            )

        async def _do_request() -> httpx.Response:
            return await client.request(
                method,
                url,
                headers=headers,
                data=data,
                follow_redirects=follow_redirects,
            )

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(total_attempts),
                retry=retry_if_exception(_is_retryable_esj_exc),
                wait=self._esj_wait_seconds,
                before_sleep=_log_retry,
                sleep=asyncio.sleep,
                reraise=True,
            ):
                with attempt:
                    resp = await self._throttled(runtime, _do_request)
                    if resp.status_code in _RETRYABLE_HTTP_STATUS:
                        retry_after = None
                        if resp.status_code == 429:
                            attempt_no = max(attempt.retry_state.attempt_number - 1, 0)
                            default_wait = min(_BACKOFF_BASE * (2**attempt_no), _BACKOFF_CAP)
                            retry_after = parse_retry_after(
                                resp.headers.get("retry-after"),
                                default=default_wait,
                                max_wait=_BACKOFF_CAP,
                            )
                        raise _RetryableEsjStatusError(resp, retry_after=retry_after)
                    return resp
        except _RetryableEsjStatusError as exc:
            return exc.response
        except httpx.HTTPError as exc:
            detail = str(exc) or type(exc).__name__
            raise EsjRequestError(f"ESJZone 网络请求异常：{detail}") from exc

        raise AssertionError("unreachable")

    def _session_set(self, client: httpx.AsyncClient) -> set[tuple[str, int, str]]:
        sessions = self._logged_in_sessions.get(client)
        if sessions is None:
            sessions = set()
            self._logged_in_sessions[client] = sessions
        return sessions

    def _invalidate_session(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        cred: SourceCredentialRecord,
    ) -> None:
        sessions = self._logged_in_sessions.get(client)
        if sessions is not None:
            username = str(cred.secret.get("username", ""))
            sessions.discard((base_url, cred.id, username))

    async def _ensure_auth(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
        *,
        force_relogin: bool = False,
    ) -> tuple[SourceCredentialRecord | None, str | None]:
        cred = _select_credential(credentials)
        if cred is None:
            return None, None
        if cred.kind == "cookie":
            return cred, str(cred.secret["cookie"]).strip()

        username = str(cred.secret["username"])
        password = str(cred.secret["password"])
        session_key = (base_url, cred.id, username)
        existing_sessions = self._logged_in_sessions.get(client)
        if existing_sessions is not None:
            if not force_relogin and session_key in existing_sessions:
                return cred, None
            if force_relogin:
                existing_sessions.discard(session_key)

        login_url = f"{base_url}/inc/mem_login.php"
        headers = _build_request_headers(base_url, client, None, request_url=login_url)
        resp = await self._send(
            client,
            runtime,
            "POST",
            login_url,
            headers=headers,
            data={"email": username, "pwd": password, "remember_me": "on"},
        )
        _verify_login_response(resp, login_url)
        self._session_set(client).add(session_key)
        return cred, None

    async def _get_with_reauth(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
        url: str,
    ) -> str:
        cred, cookie_str = await self._ensure_auth(client, base_url, runtime, credentials)
        headers = _build_request_headers(base_url, client, cookie_str, request_url=url)
        resp = await self._send(client, runtime, "GET", url, headers=headers)
        html = _check_response(resp, url=url)

        # If a password-authenticated session expired server-side, re-authenticate once and retry.
        if (
            cred is not None
            and cred.kind == "password"
            and (_is_login_redirect_response(resp) or not _is_logged_in_profile_html(html))
        ):
            logger.warning("ESJZone 会话已失效，尝试重新登录一次: {}", url)
            self._invalidate_session(client, base_url, cred)
            _, cookie_str = await self._ensure_auth(
                client,
                base_url,
                runtime,
                credentials,
                force_relogin=True,
            )
            retry_headers = _build_request_headers(base_url, client, cookie_str, request_url=url)
            retry_resp = await self._send(client, runtime, "GET", url, headers=retry_headers)
            return _check_response(retry_resp, url=url)

        return html

    async def fetch_book_html(
        self,
        book_id: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> str:
        """Fetch raw HTML for an ESJZone book detail page."""
        base_url = resolve_esj_base_url(runtime)
        async with self._http_manager.borrow(SOURCE_ESJ) as client:
            url = f"{base_url}/detail/{book_id}.html"
            return await self._get_with_reauth(client, base_url, runtime, credentials, url)

    async def fetch_list_html(
        self,
        *,
        category: int = 2,
        sort: int = 7,
        page: int = 1,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> str:
        """Fetch raw HTML for an ESJZone ``/list-{category}{sort}/`` page."""
        validate_esj_list_params(category, sort, page)
        base_url = resolve_esj_base_url(runtime)
        async with self._http_manager.borrow(SOURCE_ESJ) as client:
            suffix = "" if page == 1 else f"{page}.html"
            url = f"{base_url}/list-{category}{sort}/{suffix}"
            return await self._get_with_reauth(client, base_url, runtime, credentials, url)

    async def fetch_tag_html(
        self,
        query: str,
        *,
        category: int = 0,
        sort: int = 7,
        page: int = 1,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> str:
        """Fetch raw HTML for an ESJZone ``/tags-{category}{sort}/{query}/{page}.html`` page."""
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            raise ValidationError("ESJ 标签/关键词/作者查询不能为空")
        validate_esj_list_params(category, sort, page)
        base_url = resolve_esj_base_url(runtime)
        async with self._http_manager.borrow(SOURCE_ESJ) as client:
            encoded = quote(cleaned_query, safe="")
            url = f"{base_url}/tags-{category}{sort}/{encoded}/{page}.html"
            return await self._get_with_reauth(client, base_url, runtime, credentials, url)

    async def fetch_chapter_html(
        self,
        book_id: str,
        chapter_id: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
        *,
        password: str | None = None,
        unlock_token_url: str | None = None,
    ) -> str:
        """Fetch raw HTML for an ESJZone chapter, unlocking password protection once if needed."""
        base_url = resolve_esj_base_url(runtime)
        async with self._http_manager.borrow(SOURCE_ESJ) as client:
            chapter_url = f"{base_url}/forum/{book_id}/{chapter_id}.html"
            html = await self._get_with_reauth(client, base_url, runtime, credentials, chapter_url)
            if not is_password_challenge_html(html):
                return html

            _, cookie_str = await self._ensure_auth(client, base_url, runtime, credentials)

            pw = resolve_chapter_password(book_id, chapter_id, runtime, password)
            if pw is None:
                raise EsjPasswordRequiredError(
                    f"章节 {book_id}/{chapter_id} 需要访问密码，请配置 chapter_passwords 或传入密码"
                )

            # Single unlock attempt guard (max_unlock_attempts=1) prevents infinite loops on HTTP 200 locks.
            token_url = (
                urljoin(f"{base_url}/", unlock_token_url)
                if unlock_token_url
                else f"{base_url}/forum/{chapter_id}/{book_id}.html"
            )
            token_headers = _build_request_headers(base_url, client, cookie_str, request_url=token_url)
            token_resp = await self._send(
                client,
                runtime,
                "POST",
                token_url,
                headers=token_headers,
                data={"plxf": "getAuthToken"},
            )
            token_html = _check_response(token_resp, url=token_url)
            token = extract_jinjing_token(token_html)
            if not token:
                raise EsjPasswordRequiredError(
                    f"章节 {book_id}/{chapter_id} 密码解锁失败：未能提取 JinJing 令牌"
                )

            pw_url = f"{base_url}/inc/forum_pw.php"
            pw_headers = _build_request_headers(
                base_url,
                client,
                cookie_str,
                extra_headers={"authorization": token},
                request_url=pw_url,
            )
            pw_resp = await self._send(
                client,
                runtime,
                "POST",
                pw_url,
                headers=pw_headers,
                data={"pw": pw},
            )
            _check_response(pw_resp, url=pw_url)

            refetch_headers = _build_request_headers(base_url, client, cookie_str, request_url=chapter_url)
            unlocked_resp = await self._send(client, runtime, "GET", chapter_url, headers=refetch_headers)
            unlocked_html = _check_response(unlocked_resp, url=chapter_url)
            if is_password_challenge_html(unlocked_html):
                raise EsjPasswordRequiredError(f"章节 {book_id}/{chapter_id} 密码错误或解锁后仍处于锁定状态")
            return unlocked_html

    async def test_connection(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> SourceTestResult:
        """Probe ``GET {base_url}/my/profile`` to verify reachability, WAF status, and login state."""
        base_url = resolve_esj_base_url(runtime)
        profile_url = f"{base_url}/my/profile"
        started = time.monotonic()
        cred: SourceCredentialRecord | None = _select_credential(credentials)

        try:
            async with self._http_manager.borrow(SOURCE_ESJ) as client:
                cred, cookie_str = await self._ensure_auth(client, base_url, runtime, credentials)
                headers = _build_request_headers(base_url, client, cookie_str, request_url=profile_url)
                resp = await self._send(
                    client,
                    runtime,
                    "GET",
                    profile_url,
                    headers=headers,
                    follow_redirects=False,
                )
            latency_ms = max(0, round((time.monotonic() - started) * 1000))

            if resp.status_code in (301, 302, 303, 307, 308):
                if _has_cf_challenge_header(resp) or is_challenge_html(resp.text):
                    raise EsjChallengeError(f"ESJZone 返回 Cloudflare Turnstile/人机验证页面：{profile_url}")
                location = resp.headers.get("location", "")
                if "login" in location.lower():
                    if cred is not None:
                        return SourceTestResult(
                            ok=False,
                            latency_ms=latency_ms,
                            message="ESJZone 站点可达，但当前凭据未登录或已失效（跳转至登录页）",
                            account_summary=f"{cred.name}（未登录）",
                        )
                    return SourceTestResult(
                        ok=True,
                        latency_ms=latency_ms,
                        message="ESJZone 站点可达（匿名访问模式，未配置凭据）",
                        account_summary="匿名访问",
                    )
                if location:
                    return SourceTestResult(
                        ok=True,
                        latency_ms=latency_ms,
                        message=f"ESJZone 站点可达（重定向至 {location}）",
                        account_summary=cred.name if cred is not None else "匿名访问",
                    )

            html = _check_response(resp, url=profile_url)
            if _is_logged_in_profile_html(html):
                fallback_name = cred.name if cred is not None else "已登录"
                return SourceTestResult(
                    ok=True,
                    latency_ms=latency_ms,
                    message="ESJZone 连接测试成功（已登录）",
                    account_summary=_extract_profile_summary(html, fallback_name),
                )

            if cred is not None:
                return SourceTestResult(
                    ok=False,
                    latency_ms=latency_ms,
                    message="ESJZone 站点可达，但当前凭据未登录或已失效",
                    account_summary=f"{cred.name}（未登录）",
                )
            return SourceTestResult(
                ok=True,
                latency_ms=latency_ms,
                message="ESJZone 站点可达（匿名访问模式，未配置凭据）",
                account_summary="匿名访问",
            )
        except EsjChallengeError as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return SourceTestResult(
                ok=False,
                latency_ms=latency_ms,
                message=exc.detail,
                account_summary=cred.name if cred is not None else None,
            )
        except (EsjError, httpx.HTTPError) as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            detail = str(exc) or type(exc).__name__
            return SourceTestResult(
                ok=False,
                latency_ms=latency_ms,
                message=f"ESJZone 连接失败：{detail}",
                account_summary=cred.name if cred is not None else None,
            )


__all__ = [
    "ESJ_CATEGORIES",
    "ESJ_CATEGORY_LABELS",
    "ESJ_CATEGORY_OPTIONS",
    "ESJ_SORTS",
    "ESJ_SORT_DISPLAY_ORDER",
    "ESJ_SORT_LABELS",
    "ESJ_SORT_OPTIONS",
    "EsjChallengeError",
    "EsjClient",
    "EsjError",
    "EsjNotFoundError",
    "EsjPasswordRequiredError",
    "EsjRequestError",
    "normalize_esj_base_url",
    "resolve_chapter_password",
    "resolve_esj_base_url",
    "validate_esj_list_params",
]
