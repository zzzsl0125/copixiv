"""PixivSourcePlugin — adapter wrapping Pixiv App API transport and account pool."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import httpx

from copixiv.core.draft import safe_get
from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_PIXIV
from copixiv.core.sources import (
    CredentialFieldSpec,
    CredentialKindSpec,
    ParsedSourceRef,
    PixivConfig,
    SourceCapability,
    SourceCredentialRecord,
    SourceManifest,
    SourceRuntimeConfig,
    SourceShelfDef,
    SourceTestResult,
    normalize_proxy_url,
)
from copixiv.core.text import filter_chinese
from copixiv.log import logger
from copixiv.pixiv.account import (
    AccountInvalidError,
    PixivAccount,
    PixivApiError,
    RateLimitError,
    TokenInfo,
)
from copixiv.pixiv.accounts import AccountPool
from copixiv.pixiv.client import PixivClient
from copixiv.pixiv.http import PIXIV_IMAGE_HEADERS
from copixiv.sources.base import BaseSourcePlugin
from copixiv.sources.http import SourceHttpManager

_PIXIV_PREFIX_RE = re.compile(r"^pixiv:(\d+)$", re.IGNORECASE)
_PIXIV_SERIES_PREFIX_RE = re.compile(r"^pixiv:series:(\d+)$", re.IGNORECASE)
_PIXIV_SERIES_PATH_RE = re.compile(r"^(?:/en)?/novel/series/(\d+)/?$", re.IGNORECASE)
_DIGITS_RE = re.compile(r"^\d+$")
_PIXIV_HOSTS = frozenset({"pixiv.net", "www.pixiv.net"})


def _pixiv_novel_ref(novel_id: int) -> ParsedSourceRef:
    key = str(novel_id)
    return ParsedSourceRef(
        source=SOURCE_PIXIV,
        kind="chapter",
        series_key="",
        chapter_key=key,
        normalized_ref=f"https://www.pixiv.net/novel/show.php?id={key}",
    )


def _pixiv_series_ref(series_id: int) -> ParsedSourceRef:
    key = str(series_id)
    return ParsedSourceRef(
        source=SOURCE_PIXIV,
        kind="book",
        series_key=key,
        chapter_key=None,
        normalized_ref=f"https://www.pixiv.net/novel/series/{key}",
    )


class PixivSourcePlugin(BaseSourcePlugin):
    """Source plugin for Pixiv novels, wrapping ``AccountPool`` and ``PixivClient``."""

    config_model = PixivConfig

    def __init__(
        self,
        http_manager: SourceHttpManager | None = None,
        account_pool: AccountPool | None = None,
        client: PixivClient | None = None,
        default_min_interval: float = 2.0,
        default_cooling_duration: float = 120.0,
        default_max_concurrency: int = 5,
        default_task_timeout: int = 1800,
    ) -> None:
        self._http_manager = http_manager
        self._account_pool = account_pool
        self._client = client
        self._default_min_interval = default_min_interval
        self._default_cooling_duration = default_cooling_duration
        self._default_max_concurrency = default_max_concurrency
        self._default_task_timeout = default_task_timeout

        self.manifest = SourceManifest(
            source=SOURCE_PIXIV,
            display_name="Pixiv",
            badge_label="",
            badge_class="",
            capabilities=frozenset(
                {
                    SourceCapability.FETCH_BY_REF,
                    SourceCapability.SYNC_NOVEL,
                    SourceCapability.RETRY_FAILURE,
                    SourceCapability.AUTH_POOL,
                    SourceCapability.AUTHOR_FEED,
                    SourceCapability.LOOKUP_ENTITY,
                    SourceCapability.TEST_CONNECTION,
                }
            ),
            editable_fields=("series_index", "tags", "create_time"),
            allow_proxy_config=True,
            strict_image_epub=True,
            shelf=SourceShelfDef(
                section_id="source_pixiv",
                label="Pixiv",
                source=SOURCE_PIXIV,
                min_like=0,
                min_text=0,
                order_by="create_time",
                order_direction="DESC",
                icon="pixiv",
                intake_action="ref_fetch",
                intake_placeholder="粘贴 Pixiv 小说/系列链接或作品 ID（如 12345678）",
                intake_button_text="抓取",
            ),
            credential_kinds=(
                CredentialKindSpec(
                    kind="refresh_token",
                    label="Refresh Token",
                    secret_fields=(
                        CredentialFieldSpec(
                            key="refresh_token",
                            label="Refresh Token",
                            field_type="secret",
                            required=True,
                        ),
                    ),
                    meta_fields=(
                        CredentialFieldSpec(
                            key="premium",
                            label="Pixiv 会员",
                            field_type="boolean",
                            default=False,
                        ),
                        CredentialFieldSpec(
                            key="is_follow",
                            label="追更账号",
                            field_type="boolean",
                            default=False,
                        ),
                    ),
                    supports_reorder=True,
                    unique_meta_flags=("is_follow",),
                ),
            ),
        )

    @classmethod
    def create_default(
        cls,
        *,
        http_manager: SourceHttpManager,
        default_min_interval: float = 2.0,
        default_cooling_duration: float = 120.0,
        default_max_concurrency: int = 5,
        default_task_timeout: int = 1800,
    ) -> PixivSourcePlugin:
        """Construct a :class:`PixivSourcePlugin` owning its own pool and client."""
        account_pool = AccountPool(
            http_client=http_manager.get_client(SOURCE_PIXIV),
            http_client_borrower=lambda: http_manager.borrow(SOURCE_PIXIV),
        )
        client = PixivClient(account_pool=account_pool)
        return cls(
            http_manager=http_manager,
            account_pool=account_pool,
            client=client,
            default_min_interval=default_min_interval,
            default_cooling_duration=default_cooling_duration,
            default_max_concurrency=default_max_concurrency,
            default_task_timeout=default_task_timeout,
        )

    @property
    def client(self) -> PixivClient | None:
        """Return the bound :class:`PixivClient`, if configured."""
        return self._client

    @property
    def account_pool(self) -> AccountPool | None:
        """Return the bound :class:`AccountPool`, if configured."""
        return self._account_pool

    @property
    def has_client(self) -> bool:
        """Return whether this plugin instance is bound to a live ``PixivClient``."""
        return self._client is not None

    def set_client(self, client: PixivClient | None) -> None:
        """Bind or replace the active :class:`PixivClient` (used by tests and wiring)."""
        self._client = client

    def require_client(self) -> PixivClient:
        """Return the bound :class:`PixivClient`, raising :class:`ValidationError` if absent."""
        if self._client is None:
            raise ValidationError("Pixiv 客户端未配置")
        return self._client

    async def lookup_author(self, source_key: str) -> str | None:
        """Fetch an author's display name from Pixiv by external UID."""
        try:
            uid = int(source_key)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"无效的 Pixiv 作者 UID: {source_key!r}") from exc
        if uid <= 0:
            raise ValidationError(f"无效的 Pixiv 作者 UID: {source_key!r}")
        client = self.require_client()
        detail = await client.user_detail(uid)
        user = safe_get(detail, "user") if detail else None
        raw_name = safe_get(user, "name") if user else None
        return raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

    async def lookup_series(self, source_key: str) -> tuple[str, str | None, str | None] | None:
        """Fetch ``(title, author_source_key, author_name)`` from Pixiv by series ID."""
        try:
            sid = int(source_key)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"无效的 Pixiv 系列 ID: {source_key!r}") from exc
        if sid <= 0:
            raise ValidationError(f"无效的 Pixiv 系列 ID: {source_key!r}")
        client = self.require_client()
        resp = await client.novel_series(sid, fetch_all=False)
        detail = safe_get(resp, "novel_series_detail") if resp else None
        raw_title = safe_get(detail, "title") if detail else None
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
        if not title:
            return None
        user = safe_get(detail, "user") if detail else None
        raw_uid = safe_get(user, "id") if user else None
        raw_uname = safe_get(user, "name") if user else None
        author_key = str(raw_uid) if raw_uid is not None else None
        author_name = raw_uname.strip() if isinstance(raw_uname, str) and raw_uname.strip() else None
        return title, author_key, author_name

    def default_config(self) -> dict[str, Any]:
        return PixivConfig(
            min_interval=self._default_min_interval,
            cooling_duration=self._default_cooling_duration,
            max_concurrency=self._default_max_concurrency,
            task_timeout_sec=self._default_task_timeout,
        ).model_dump()

    def parse_ref(self, raw: str, *, allow_bare_id: bool = False) -> ParsedSourceRef | None:
        """Parse a Pixiv novel/series URL, ``pixiv:<id>`` / ``pixiv:series:<id>`` ref, or bare ID."""
        if not raw:
            return None
        cleaned = raw.strip()
        if not cleaned:
            return None

        series_prefix_match = _PIXIV_SERIES_PREFIX_RE.match(cleaned)
        if series_prefix_match:
            series_id = int(series_prefix_match.group(1))
            return _pixiv_series_ref(series_id) if series_id > 0 else None

        prefix_match = _PIXIV_PREFIX_RE.match(cleaned)
        if prefix_match:
            novel_id = int(prefix_match.group(1))
            return _pixiv_novel_ref(novel_id) if novel_id > 0 else None

        if allow_bare_id and _DIGITS_RE.match(cleaned):
            novel_id = int(cleaned)
            return _pixiv_novel_ref(novel_id) if novel_id > 0 else None

        parsed = urlparse(cleaned)
        if parsed.scheme in ("http", "https") and parsed.netloc.lower() in _PIXIV_HOSTS:
            if parsed.path.rstrip("/") == "/novel/show.php":
                for candidate in parse_qs(parsed.query).get("id", ()):
                    if _DIGITS_RE.match(candidate):
                        novel_id = int(candidate)
                        if novel_id > 0:
                            return _pixiv_novel_ref(novel_id)
            series_match = _PIXIV_SERIES_PATH_RE.match(parsed.path)
            if series_match:
                series_id = int(series_match.group(1))
                return _pixiv_series_ref(series_id) if series_id > 0 else None

        return None

    def build_external_url(
        self,
        kind: Literal["novel", "series", "author"],
        source_key: str,
        config: SourceRuntimeConfig,
    ) -> str | None:
        """Return the canonical Pixiv web URL for a novel, series, or user."""
        del config
        if not source_key:
            return None
        if kind == "novel":
            return f"https://www.pixiv.net/novel/show.php?id={source_key}"
        if kind == "series":
            return f"https://www.pixiv.net/novel/series/{source_key}"
        if kind == "author":
            return f"https://www.pixiv.net/users/{source_key}"
        return None

    def on_reload(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None:
        """Hot-reconfigure Pixiv HTTP client, pacing, concurrency, and account tokens."""
        min_interval = float(runtime.values.get("min_interval", self._default_min_interval))
        cooling_duration = float(runtime.values.get("cooling_duration", self._default_cooling_duration))
        max_concurrency = max(1, int(runtime.values.get("max_concurrency", self._default_max_concurrency)))

        http_client: httpx.AsyncClient | None = None
        if self._http_manager is not None:
            http_client = self._http_manager.configure_source(
                SOURCE_PIXIV,
                proxy_mode=runtime.proxy_mode,
                proxy_url=runtime.proxy_url,
                strip_cookies=True,
                image_headers=PIXIV_IMAGE_HEADERS,
            )

        if self._account_pool is not None:
            self._account_pool.reconfigure(
                http_client=http_client,
                min_interval=min_interval,
                cooling_duration=cooling_duration,
            )
            ordered = sorted(credentials, key=lambda c: (c.sort_index, c.id))
            token_rows: list[dict[str, Any]] = []
            for cred in ordered:
                token_val = cred.secret.get("refresh_token")
                if not isinstance(token_val, str) or not token_val.strip():
                    continue
                token_rows.append(
                    {
                        "name": cred.name,
                        "token": token_val,
                        "premium": bool(cred.meta.get("premium", False)),
                        "valid": cred.valid,
                        "is_follow": bool(cred.meta.get("is_follow", False)),
                    }
                )
            self._account_pool.reload_from_tokens(token_rows)

        if self._client is not None:
            self._client.reconfigure(max_concurrency=max_concurrency)

    async def on_author_deleted(
        self,
        author_source_key: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None:
        """Unfollow the Pixiv author using the designated follow account."""
        del runtime, credentials
        if self._client is None:
            return
        try:
            uid = int(author_source_key)
        except ValueError:
            return
        if uid <= 0:
            return
        async with self._client.account_rule(force_follow=True):
            await self._client.user_follow_delete(uid)

    async def fetch_author_feed(
        self,
        author_source_keys: Sequence[str],
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> list[Any]:
        """Fetch recent works for followed Pixiv authors and filter to Chinese works."""
        del runtime, credentials
        if not author_source_keys:
            return []
        if self._client is None:
            raise RuntimeError("PixivClient is not configured")

        valid_pairs: list[tuple[str, int]] = []
        for key in author_source_keys:
            try:
                uid = int(key)
            except ValueError:
                logger.error(f"Invalid Pixiv author source_key: {key!r}")
                continue
            if uid > 0:
                valid_pairs.append((key, uid))

        if not valid_pairs:
            return []

        responses = await asyncio.gather(
            *[self._client.user_novels(uid) for _, uid in valid_pairs],
            return_exceptions=True,
        )

        all_novels: list[Any] = []
        for (key, _), resp in zip(valid_pairs, responses, strict=True):
            if isinstance(resp, BaseException):
                if not isinstance(resp, Exception):
                    raise resp
                logger.error(f"Failed to fetch novels for author {key}: {resp}")
                continue
            novels = safe_get(resp, "novels", [])
            if novels:
                all_novels.extend(novels)

        return filter_chinese(all_novels)

    async def test_connection(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> SourceTestResult:
        """Test Pixiv OAuth connectivity using the first valid credential."""
        valid_creds = sorted(
            (
                c
                for c in credentials
                if c.valid
                and isinstance(c.secret.get("refresh_token"), str)
                and bool(c.secret["refresh_token"].strip())
            ),
            key=lambda c: (c.sort_index, c.id),
        )
        if not valid_creds:
            return SourceTestResult(ok=False, message="未配置有效的 Pixiv 凭据")

        first = valid_creds[0]
        owned_client: httpx.AsyncClient | None = None
        if self._http_manager is not None:
            http_client = self._http_manager.get_client(SOURCE_PIXIV)
        elif self._account_pool is not None and self._account_pool._http_client is not None:
            http_client = self._account_pool._http_client
        else:
            proxy = normalize_proxy_url(runtime.proxy_url) if runtime.proxy_mode == "custom" else None
            owned_client = httpx.AsyncClient(proxy=proxy, timeout=15.0)
            http_client = owned_client

        account = PixivAccount(
            token_info=TokenInfo(
                token=str(first.secret["refresh_token"]),
                username=first.name,
                premium=bool(first.meta.get("premium", False)),
                valid=True,
                follow=bool(first.meta.get("is_follow", False)),
            ),
            http_client=http_client,
            min_interval=0.0,
            cooling_duration=0.0,
        )

        started = time.monotonic()
        try:
            await account.authenticate()
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return SourceTestResult(
                ok=True,
                latency_ms=latency_ms,
                message="Pixiv 连接测试成功",
                account_summary=f"{first.name}（共 {len(valid_creds)} 个有效凭据）",
            )
        except AccountInvalidError:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return SourceTestResult(
                ok=False,
                latency_ms=latency_ms,
                message=f"账号 {first.name} 认证失败（Refresh Token 无效或已过期）",
                account_summary=first.name,
            )
        except RateLimitError:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            return SourceTestResult(
                ok=False,
                latency_ms=latency_ms,
                message=f"账号 {first.name} 触发 Pixiv 限流",
                account_summary=first.name,
            )
        except (PixivApiError, httpx.HTTPError) as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            detail = str(exc) or type(exc).__name__
            return SourceTestResult(
                ok=False,
                latency_ms=latency_ms,
                message=f"Pixiv 连接失败：{detail}",
                account_summary=first.name,
            )
        finally:
            if owned_client is not None:
                await owned_client.aclose()


def resolve_pixiv_client(
    source_registry: Any | None,
    source_service: Any | None = None,
) -> PixivClient | None:
    """Extract the live :class:`PixivClient` owned by the registered Pixiv plugin."""
    registry = (
        source_service.registry
        if source_service is not None and getattr(source_service, "registry", None) is not None
        else source_registry
    )
    if registry is None:
        return None
    plugin = registry.get(SOURCE_PIXIV)
    if isinstance(plugin, PixivSourcePlugin):
        return plugin.client
    return None


__all__ = ["PixivSourcePlugin", "resolve_pixiv_client"]
