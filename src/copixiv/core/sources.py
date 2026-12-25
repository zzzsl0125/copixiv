"""Pure multi-source contracts, typed per-source runtime configs, manifest schemas, and plugin protocol."""

from __future__ import annotations

import ipaddress
import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import SOURCE_ESJ, UNKNOWN_AUTHOR

FOLD_SERIES_SETTING_KEY = "fold_series"
DEFAULT_FOLD_SERIES_SOURCES: frozenset[str] = frozenset({SOURCE_ESJ})
DEFAULT_ESJ_BASE_URL = "https://www.esjzone.cc"

_FORBIDDEN_ESJ_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_VALID_PROXY_MODES: frozenset[str] = frozenset({"inherit", "direct", "custom"})


def default_fold_series_for(source: str) -> bool:
    """Return whether *source* folds series by default."""
    return source in DEFAULT_FOLD_SERIES_SOURCES


def resolve_fold_series(
    source: str,
    config: Mapping[str, Any] | None,
    *,
    default: bool | None = None,
) -> bool:
    """Resolve whether *source* folds series under *config*, falling back to its default."""
    if isinstance(config, Mapping) and FOLD_SERIES_SETTING_KEY in config:
        val = config[FOLD_SERIES_SETTING_KEY]
        if isinstance(val, bool):
            return val
    return default if default is not None else default_fold_series_for(source)


def normalize_proxy_url(proxy_url: str | None) -> str | None:
    """Normalise a proxy string (``127.0.0.1:20172`` → ``http://127.0.0.1:20172``)."""
    if not proxy_url:
        return None
    cleaned = proxy_url.strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        return f"http://{cleaned}"
    return cleaned


def validate_esj_base_url(raw: str | None) -> str:
    """Validate and normalize an ESJZone base URL with SSRF guardrails.

    Rejects non-HTTP(S) schemes, loopback/private/link-local/reserved IP literals,
    and local hostnames (``localhost``, ``*.localhost``, ``*.local``, ``*.internal``).
    """
    if raw is None:
        return DEFAULT_ESJ_BASE_URL
    cleaned = raw.strip()
    if not cleaned:
        return DEFAULT_ESJ_BASE_URL
    if any(ch.isspace() for ch in cleaned):
        raise ValidationError("ESJ 站点地址不能包含空白字符")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise ValidationError("ESJ 站点地址必须是有效的 http/https URL") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValidationError("ESJ 站点地址必须是有效的 http/https URL")

    hostname = parsed.hostname.strip().lower().rstrip(".")
    if (
        not hostname
        or hostname == "localhost"
        or any(hostname.endswith(suffix) for suffix in _FORBIDDEN_ESJ_HOST_SUFFIXES)
    ):
        raise ValidationError("ESJ 站点地址禁止指向本机或内网域名（SSRF 防护）")

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValidationError("ESJ 站点地址禁止指向回环、私网或链路本地 IP（SSRF 防护）")

    path = parsed.path.rstrip("/")
    return f"{scheme}://{parsed.netloc}{path}"


class SourceCapability(StrEnum):
    """Capabilities declared by a source plugin manifest."""

    FETCH_BY_REF = "fetch_by_ref"
    FILE_UPLOAD = "file_upload"
    SYNC_NOVEL = "sync_novel"
    RETRY_FAILURE = "retry_failure"
    AUTH_POOL = "auth_pool"
    AUTHOR_FEED = "author_feed"
    LOOKUP_ENTITY = "lookup_entity"
    TEST_CONNECTION = "test_connection"


ProxyMode = Literal["inherit", "direct", "custom"]
CredentialFieldType = Literal["string", "secret", "boolean"]
IntakeAction = Literal["none", "file_upload", "ref_fetch"]


# ---------------------------------------------------------------------------
# Typed per-source runtime configuration models (DB-persisted -> OpenAPI)
# ---------------------------------------------------------------------------


def _reject_bool_number(value: Any, label: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是数字")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数字")
    return value


class _ProxyAwareSourceConfig(BaseModel):
    """Shared proxy validation for network-backed source configs."""

    model_config = ConfigDict(extra="ignore")

    proxy_mode: ProxyMode = "inherit"
    proxy_url: str = ""

    @field_validator("proxy_url", mode="before")
    @classmethod
    def _coerce_proxy_url(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("代理地址必须是字符串")
        return normalize_proxy_url(value) or ""

    @model_validator(mode="after")
    def _check_custom_proxy(self) -> _ProxyAwareSourceConfig:
        if self.proxy_mode not in _VALID_PROXY_MODES:
            raise ValueError("代理模式无效，仅支持 inherit / direct / custom")
        if self.proxy_mode == "custom" and not self.proxy_url:
            raise ValueError("自定义代理模式下必须填写代理地址")
        return self


class PixivConfig(_ProxyAwareSourceConfig):
    """Typed runtime configuration for the Pixiv source."""

    proxy_mode: ProxyMode = "inherit"
    proxy_url: str = ""
    min_interval: float = Field(default=2.0, ge=0.5, le=60.0)
    cooling_duration: float = Field(default=120.0, ge=10.0, le=3600.0)
    max_concurrency: int = Field(default=5, ge=1, le=20)
    task_timeout_sec: float = Field(default=1800, ge=0, le=86400)
    fold_series: bool = False

    @field_validator("min_interval", "cooling_duration", "max_concurrency", "task_timeout_sec", mode="before")
    @classmethod
    def _no_bool_numbers(cls, value: Any) -> Any:
        return _reject_bool_number(value, "数值配置")


class EsjConfig(_ProxyAwareSourceConfig):
    """Typed runtime configuration for the ESJZone source."""

    base_url: str = DEFAULT_ESJ_BASE_URL
    proxy_mode: ProxyMode = "direct"
    proxy_url: str = ""
    request_interval_sec: float = Field(default=1.0, ge=0.0, le=60.0)
    chapter_passwords: dict[str, str] = Field(default_factory=dict)
    download_images: bool = True
    task_timeout_sec: float = Field(default=7200, ge=0, le=86400)
    fold_series: bool = True

    @field_validator("request_interval_sec", "task_timeout_sec", mode="before")
    @classmethod
    def _no_bool_numbers(cls, value: Any) -> Any:
        return _reject_bool_number(value, "数值配置")

    @field_validator("base_url", mode="before")
    @classmethod
    def _validate_base_url(cls, value: Any) -> str:
        if value is not None and not isinstance(value, str):
            raise ValueError("站点域名地址必须是字符串")
        try:
            return validate_esj_base_url(value)
        except ValidationError as exc:
            raise ValueError(exc.detail) from exc

    @field_validator("chapter_passwords", mode="before")
    @classmethod
    def _validate_chapter_passwords(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("章节密码表必须是键值映射")
        cleaned: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            if not isinstance(raw_key, str) or not isinstance(raw_val, str):
                raise ValueError("章节密码表的键和值必须均为字符串")
            key = raw_key.strip()
            if not key:
                raise ValueError("章节密码表中存在空键名")
            cleaned[key] = raw_val
        return cleaned


class LocalConfig(BaseModel):
    """Typed runtime configuration for the Local upload source."""

    model_config = ConfigDict(extra="ignore")

    parse_filename_metadata: bool = True
    default_unknown_author: str = UNKNOWN_AUTHOR
    fold_series: bool = False

    @field_validator("default_unknown_author", mode="before")
    @classmethod
    def _validate_unknown_author(cls, value: Any) -> str:
        if value is None:
            return UNKNOWN_AUTHOR
        if not isinstance(value, str):
            raise ValueError("默认未知作者名必须是字符串")
        cleaned = value.strip()
        return cleaned or UNKNOWN_AUTHOR


class CredentialFieldSpec(BaseModel):
    """Declarative specification for one credential secret or metadata field."""

    model_config = ConfigDict(frozen=True)

    key: str
    label: str
    field_type: CredentialFieldType
    required: bool = False
    default: Any = None
    placeholder: str = ""
    description: str = ""


class CredentialKindSpec(BaseModel):
    """Declarative schema for a credential type accepted by a source."""

    model_config = ConfigDict(frozen=True)

    kind: str
    label: str
    secret_fields: tuple[CredentialFieldSpec, ...] = ()
    meta_fields: tuple[CredentialFieldSpec, ...] = ()
    supports_reorder: bool = False
    unique_meta_flags: tuple[str, ...] = ()


class SourceShelfDef(BaseModel):
    """Sidebar shelf and top-bar intake definition exposed by a source."""

    model_config = ConfigDict(frozen=True)

    label: str
    source: str
    icon: str = "book"
    intake_action: IntakeAction = "none"
    intake_placeholder: str = ""
    intake_button_text: str = ""


class SourceManifest(BaseModel):
    """Static capability, credential schema, and policy manifest of a source plugin."""

    model_config = ConfigDict(frozen=True)

    source: str
    display_name: str
    badge_label: str = ""
    badge_class: str = ""
    capabilities: frozenset[SourceCapability] = frozenset()
    editable_fields: tuple[str, ...] = ()
    credential_kinds: tuple[CredentialKindSpec, ...] = ()
    shelf: SourceShelfDef | None = None
    allow_proxy_config: bool = True
    strict_image_epub: bool = False
    enabled_by_default: bool = True

    def has_capability(self, cap: SourceCapability) -> bool:
        """Return whether *cap* is supported by this source."""
        return cap in self.capabilities


class SourceRuntimeConfig(BaseModel):
    """Resolved runtime configuration passed to a source plugin."""

    model_config = ConfigDict(frozen=True)

    source: str
    enabled: bool = True
    proxy_mode: ProxyMode = "inherit"
    proxy_url: str | None = None
    values: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_values(
        cls,
        source: str,
        enabled: bool,
        values: dict[str, Any],
    ) -> SourceRuntimeConfig:
        """Build a :class:`SourceRuntimeConfig` extracting proxy settings from *values*."""
        copied = dict(values)
        raw_mode = copied.get("proxy_mode")
        proxy_mode: ProxyMode = raw_mode if raw_mode in ("inherit", "direct", "custom") else "inherit"
        raw_url = copied.get("proxy_url")
        proxy_url = normalize_proxy_url(raw_url if isinstance(raw_url, str) else None)
        return cls(
            source=source,
            enabled=enabled,
            proxy_mode=proxy_mode,
            proxy_url=proxy_url,
            values=copied,
        )


class SourceCredentialRecord(BaseModel):
    """In-memory representation of a persisted source credential row."""

    model_config = ConfigDict(frozen=True)

    id: int
    source: str
    name: str
    kind: str
    secret: dict[str, Any]
    valid: bool = True
    sort_index: int = 0
    meta: dict[str, Any] = Field(default_factory=dict)


class SourceTestResult(BaseModel):
    """Result returned by ``SourcePlugin.test_connection``."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    latency_ms: int | None = None
    message: str = ""
    account_summary: str | None = None


def local_name_key(name: str) -> str:
    """Canonical case-insensitive ``source_key`` for local authors and series."""
    return f"name:{name.strip().lower()}"


class ParsedSourceRef(BaseModel):
    """Normalized book/chapter reference extracted by ``SourcePlugin.parse_ref``."""

    model_config = ConfigDict(frozen=True)

    source: str
    kind: Literal["book", "chapter"]
    series_key: str
    chapter_key: str | None = None
    normalized_ref: str = ""

    @property
    def source_key(self) -> str:
        """Canonical DB/index ``source_key`` matching ingested novels and series."""
        if self.kind == "chapter" and self.chapter_key:
            return f"{self.series_key}/{self.chapter_key}" if self.series_key else self.chapter_key
        return self.series_key


class ExternalAuthor(BaseModel):
    """Author metadata returned by an external source plugin."""

    model_config = ConfigDict(frozen=True)

    source_key: str
    name: str | None = None


class ExternalSeries(BaseModel):
    """Series/book metadata returned by an external source plugin."""

    model_config = ConfigDict(frozen=True)

    source_key: str
    title: str | None = None
    cover_url: str | None = None
    author: ExternalAuthor | None = None


class ExternalChapterEntry(BaseModel):
    """Table-of-contents chapter entry within an :class:`ExternalBookOutline`."""

    model_config = ConfigDict(frozen=True)

    source_key: str
    title: str
    series_index: int
    is_external_link: bool = False
    external_url: str | None = None


class ExternalChapter(BaseModel):
    """Full fetched chapter/novel payload returned by a source plugin."""

    model_config = ConfigDict(frozen=True)

    source_key: str
    title: str
    series_index: int | None = None
    author: ExternalAuthor | None = None
    create_time: datetime | None = None
    like: int = 0
    view: int = 0
    tags: tuple[str, ...] = ()
    content: str = ""
    images: dict[str, str] = Field(default_factory=dict)
    cover_url: str | None = None
    is_external_link: bool = False


class ExternalBookOutline(BaseModel):
    """Book-level metadata and chapter index returned by ``fetch_book_outline``."""

    model_config = ConfigDict(frozen=True)

    series: ExternalSeries
    chapter_entries: tuple[ExternalChapterEntry, ...] = ()
    author: ExternalAuthor | None = None
    tags: tuple[str, ...] = ()
    like: int = 0
    view: int = 0
    extra: dict[str, Any] = Field(default_factory=dict)


FALLBACK_EDITABLE_FIELDS: tuple[str, ...] = ("series_index", "tags", "create_time")


def make_fallback_manifest(source: str) -> SourceManifest:
    """Create a read-only fallback manifest for an unknown or removed source."""
    return SourceManifest(
        source=source,
        display_name=source,
        badge_label=source.upper(),
        badge_class="bg-gray-100 text-gray-700",
        capabilities=frozenset(),
        editable_fields=FALLBACK_EDITABLE_FIELDS,
        shelf=None,
        allow_proxy_config=False,
    )


class FallbackSourcePolicy:
    """Policy helper applied when a novel's ``source`` is not registered."""

    editable_fields: tuple[str, ...] = FALLBACK_EDITABLE_FIELDS
    can_sync: bool = False

    @staticmethod
    def manifest_for(source: str) -> SourceManifest:
        """Return a fallback :class:`SourceManifest` for *source*."""
        return make_fallback_manifest(source)

    @staticmethod
    def external_url(*_args: Any, **_kwargs: Any) -> None:
        """Unknown sources have no external URL."""
        return None


@runtime_checkable
class SourcePlugin(Protocol):
    """In-process plugin contract implemented by every novel source."""

    @property
    def manifest(self) -> SourceManifest: ...

    def default_config(self) -> dict[str, Any]: ...

    def validate_config(self, raw: dict[str, Any]) -> dict[str, Any]: ...

    def parse_ref(
        self,
        raw: str,
        *,
        allow_bare_id: bool = False,
        config: SourceRuntimeConfig | None = None,
    ) -> ParsedSourceRef | None: ...

    def build_external_url(
        self,
        kind: Literal["novel", "series", "author"],
        source_key: str,
        config: SourceRuntimeConfig,
    ) -> str | None: ...

    async def on_author_deleted(
        self,
        author_source_key: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None: ...

    async def test_connection(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> SourceTestResult: ...

    def on_reload(
        self,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> None: ...


@runtime_checkable
class BookChapterSource(Protocol):
    """Capability protocol for multi-chapter book/chapter web sources."""

    async def fetch_book_outline(
        self,
        series_key: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> ExternalBookOutline: ...

    async def fetch_chapter(
        self,
        book_key: str,
        chapter_key: str,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
        *,
        password: str | None = None,
    ) -> ExternalChapter: ...

    async def fetch_novel_for_sync(
        self,
        source_key: str,
        stored_path: str | None,
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> ExternalChapter | None: ...

    def resolve_author_attribution(
        self,
        outline: ExternalBookOutline,
        chapter: ExternalChapter | None = None,
    ) -> tuple[str, str]: ...

    def resolve_book_author(
        self,
        outline: ExternalBookOutline,
        chapters: Sequence[ExternalChapter],
    ) -> tuple[str, str]: ...

    def merge_sticky_book_author(
        self,
        current: tuple[str, str] | None,
        outline: ExternalBookOutline,
        chapters: Sequence[ExternalChapter],
    ) -> tuple[str, str]: ...


@runtime_checkable
class EntityLookupSource(Protocol):
    """Capability protocol for sources supporting remote author/series lookup."""

    async def lookup_author(self, source_key: str) -> str | None: ...

    async def lookup_series(self, source_key: str) -> tuple[str, str | None, str | None] | None: ...


@runtime_checkable
class AuthorFeedSource(Protocol):
    """Capability protocol for sources providing followed-author update feeds."""

    async def fetch_author_feed(
        self,
        author_source_keys: Sequence[str],
        runtime: SourceRuntimeConfig,
        credentials: Sequence[SourceCredentialRecord],
    ) -> Sequence[Any]: ...


__all__ = [
    "AuthorFeedSource",
    "BookChapterSource",
    "CredentialFieldSpec",
    "CredentialFieldType",
    "CredentialKindSpec",
    "DEFAULT_ESJ_BASE_URL",
    "DEFAULT_FOLD_SERIES_SOURCES",
    "EntityLookupSource",
    "EsjConfig",
    "ExternalAuthor",
    "ExternalBookOutline",
    "ExternalChapter",
    "ExternalChapterEntry",
    "ExternalSeries",
    "FALLBACK_EDITABLE_FIELDS",
    "FOLD_SERIES_SETTING_KEY",
    "FallbackSourcePolicy",
    "IntakeAction",
    "LocalConfig",
    "ParsedSourceRef",
    "PixivConfig",
    "ProxyMode",
    "SourceCapability",
    "SourceCredentialRecord",
    "SourceManifest",
    "SourcePlugin",
    "SourceRuntimeConfig",
    "SourceShelfDef",
    "SourceTestResult",
    "default_fold_series_for",
    "local_name_key",
    "make_fallback_manifest",
    "normalize_proxy_url",
    "resolve_fold_series",
    "validate_esj_base_url",
]
