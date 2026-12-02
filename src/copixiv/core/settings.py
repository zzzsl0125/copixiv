"""Pure system-settings constants, defaults, masking, and validation helpers."""

from __future__ import annotations

from typing import Literal, cast
from urllib.parse import urlparse

from copixiv.core.exceptions import ValidationError
from copixiv.core.naming import NovelNamingTemplate
from copixiv.core.sources import normalize_proxy_url

GLOBAL_PROXY_SETTING_KEY = "global_proxy_url"
BATCH_DOWNLOAD_NAMING_SETTING_KEY = "batch_download_naming"
TELEGRAM_ENABLED_SETTING_KEY = "telegram_enabled"
TELEGRAM_TOKEN_SETTING_KEY = "telegram_bot_token"
TELEGRAM_CHAT_ID_SETTING_KEY = "telegram_chat_id"
DEFAULT_MIN_LIKE_SETTING_KEY = "browse_default_min_like"
DEFAULT_MIN_TEXT_SETTING_KEY = "browse_default_min_text"
DEFAULT_ORDER_BY_SETTING_KEY = "browse_default_order_by"
DEFAULT_PAGE_SIZE_SETTING_KEY = "browse_default_page_size"

DEFAULT_BROWSE_MIN_LIKE = 500
DEFAULT_BROWSE_MIN_TEXT = 3000
DEFAULT_BROWSE_ORDER_BY: Literal["random", "like", "id"] = "random"
DEFAULT_BROWSE_PAGE_SIZE = 30

BROWSE_MIN_LIKE_MAX = 1_000_000
BROWSE_MIN_TEXT_MAX = 10_000_000
BROWSE_PAGE_SIZE_MIN = 10
BROWSE_PAGE_SIZE_MAX = 100
ALLOWED_BROWSE_ORDER_BY: frozenset[str] = frozenset({"random", "like", "id"})

_SUPPORTED_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_PROXY_ERROR_MSG = (
    "全局代理地址无效，仅支持 http:// 或 https://（如 http://127.0.0.1:7890 或 127.0.0.1:7890）"
)


def mask_secret_value(value: str | None) -> str:
    """Mask a secret string, preserving only up to its last 4 characters."""
    if not value:
        return ""
    if len(value) <= 4:
        return "****"
    return f"****{value[-4:]}"


def is_masked_secret(value: str | None) -> bool:
    """Return whether *value* uses the backend secret mask prefix (``****``)."""
    return isinstance(value, str) and value.startswith("****")


def validate_global_proxy_url(raw: str | None) -> str:
    """Validate and normalize *raw* as an HTTP/HTTPS proxy URL or empty string."""
    if raw is None:
        return ""
    normalized = normalize_proxy_url(raw)
    if not normalized:
        return ""
    if any(ch.isspace() for ch in normalized):
        raise ValidationError(_PROXY_ERROR_MSG)
    try:
        parsed = urlparse(normalized)
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(_PROXY_ERROR_MSG) from exc
    if parsed.scheme.lower() not in _SUPPORTED_PROXY_SCHEMES or not parsed.hostname:
        raise ValidationError(_PROXY_ERROR_MSG)
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError(_PROXY_ERROR_MSG)
    return normalized


def validate_batch_naming_template(raw: str) -> str:
    """Validate and strip a batch-download ZIP naming template."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError("批量导出默认命名规则不能为空")
    try:
        NovelNamingTemplate(cleaned)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return cleaned


def _validate_int_range(
    value: int,
    *,
    label: str,
    min_value: int,
    max_value: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{label}必须是整数")
    if value < min_value or value > max_value:
        raise ValidationError(f"{label}必须在 {min_value} ~ {max_value} 之间")
    return value


def validate_browse_min_like(value: int) -> int:
    """Validate default minimum like filter for discovery browsing."""
    return _validate_int_range(
        value,
        label="默认最低点赞数",
        min_value=0,
        max_value=BROWSE_MIN_LIKE_MAX,
    )


def validate_browse_min_text(value: int) -> int:
    """Validate default minimum text length filter for discovery browsing."""
    return _validate_int_range(
        value,
        label="默认最低字数",
        min_value=0,
        max_value=BROWSE_MIN_TEXT_MAX,
    )


def validate_browse_order_by(value: str) -> Literal["random", "like", "id"]:
    """Validate default ordering axis for discovery browsing."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if cleaned not in ALLOWED_BROWSE_ORDER_BY:
        raise ValidationError("默认排序方式仅支持 random / like / id")
    return cast(Literal["random", "like", "id"], cleaned)


def validate_browse_page_size(value: int) -> int:
    """Validate default page size for novel listing pagination."""
    return _validate_int_range(
        value,
        label="每页加载数量",
        min_value=BROWSE_PAGE_SIZE_MIN,
        max_value=BROWSE_PAGE_SIZE_MAX,
    )


def parse_bounded_int_setting(
    raw: str | None,
    *,
    default: int,
    min_value: int,
    max_value: int,
) -> int:
    """Parse an integer setting safely within bounds, falling back to *default*."""
    if raw is None:
        return default
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        parsed = int(cleaned)
    except ValueError:
        return default
    if min_value <= parsed <= max_value:
        return parsed
    return default


__all__ = [
    "ALLOWED_BROWSE_ORDER_BY",
    "BATCH_DOWNLOAD_NAMING_SETTING_KEY",
    "BROWSE_MIN_LIKE_MAX",
    "BROWSE_MIN_TEXT_MAX",
    "BROWSE_PAGE_SIZE_MAX",
    "BROWSE_PAGE_SIZE_MIN",
    "DEFAULT_BROWSE_MIN_LIKE",
    "DEFAULT_BROWSE_MIN_TEXT",
    "DEFAULT_BROWSE_ORDER_BY",
    "DEFAULT_BROWSE_PAGE_SIZE",
    "DEFAULT_MIN_LIKE_SETTING_KEY",
    "DEFAULT_MIN_TEXT_SETTING_KEY",
    "DEFAULT_ORDER_BY_SETTING_KEY",
    "DEFAULT_PAGE_SIZE_SETTING_KEY",
    "GLOBAL_PROXY_SETTING_KEY",
    "TELEGRAM_CHAT_ID_SETTING_KEY",
    "TELEGRAM_ENABLED_SETTING_KEY",
    "TELEGRAM_TOKEN_SETTING_KEY",
    "is_masked_secret",
    "mask_secret_value",
    "parse_bounded_int_setting",
    "validate_batch_naming_template",
    "validate_browse_min_like",
    "validate_browse_min_text",
    "validate_browse_order_by",
    "validate_browse_page_size",
    "validate_global_proxy_url",
]
