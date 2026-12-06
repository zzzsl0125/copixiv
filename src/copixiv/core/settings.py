"""Pure system-settings constants, defaults, masking, and validation helpers."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlparse

from copixiv.core.exceptions import ValidationError
from copixiv.core.naming import NovelNamingTemplate
from copixiv.core.sources import normalize_proxy_url

GLOBAL_PROXY_SETTING_KEY = "global_proxy_url"
BATCH_DOWNLOAD_NAMING_SETTING_KEY = "batch_download_naming"
BATCH_DOWNLOAD_FORMAT_SETTING_KEY = "batch_download_format"
EXPORT_RETENTION_HOURS_SETTING_KEY = "export_retention_hours"
TELEGRAM_ENABLED_SETTING_KEY = "telegram_enabled"
TELEGRAM_TOKEN_SETTING_KEY = "telegram_bot_token"
TELEGRAM_CHAT_ID_SETTING_KEY = "telegram_chat_id"
DEFAULT_MIN_LIKE_SETTING_KEY = "browse_default_min_like"
DEFAULT_MIN_TEXT_SETTING_KEY = "browse_default_min_text"
DEFAULT_ORDER_BY_SETTING_KEY = "browse_default_order_by"
DEFAULT_PAGE_SIZE_SETTING_KEY = "browse_default_page_size"
LIKE_FILTER_TIERS_SETTING_KEY = "browse_like_filter_tiers"
TEXT_FILTER_TIERS_SETTING_KEY = "browse_text_filter_tiers"
SEARCH_HISTORY_LIMIT_SETTING_KEY = "search_history_limit"
FAILED_MAX_RETRIES_SETTING_KEY = "failed_max_retries"
AUTHOR_COOLDOWN_HOURS_SETTING_KEY = "author_update_cooldown_hours"
DEFAULT_TASK_TIMEOUT_SETTING_KEY = "default_task_timeout_sec"
EPUB_STALE_DAYS_SETTING_KEY = "epub_stale_days"

DEFAULT_BROWSE_MIN_LIKE = 500
DEFAULT_BROWSE_MIN_TEXT = 3000
DEFAULT_BROWSE_ORDER_BY: Literal["random", "like", "id"] = "random"
DEFAULT_BROWSE_PAGE_SIZE = 30
DEFAULT_EXPORT_FORMAT: Literal["txt", "prefer_epub"] = "txt"
DEFAULT_EXPORT_RETENTION_HOURS = 24
DEFAULT_SEARCH_HISTORY_LIMIT = 50
DEFAULT_FAILED_MAX_RETRIES = 3
DEFAULT_AUTHOR_COOLDOWN_HOURS = 23
DEFAULT_TASK_TIMEOUT_SEC = 1800
DEFAULT_EPUB_STALE_DAYS = 7

BROWSE_MIN_LIKE_MAX = 1_000_000
BROWSE_MIN_TEXT_MAX = 10_000_000
FILTER_TIERS_MIN_COUNT = 1
FILTER_TIERS_MAX_COUNT = 4
BROWSE_PAGE_SIZE_MIN = 10
BROWSE_PAGE_SIZE_MAX = 100
EXPORT_RETENTION_HOURS_MIN = 1
EXPORT_RETENTION_HOURS_MAX = 168
SEARCH_HISTORY_LIMIT_MIN = 10
SEARCH_HISTORY_LIMIT_MAX = 200
FAILED_MAX_RETRIES_MIN = 1
FAILED_MAX_RETRIES_MAX = 20
AUTHOR_COOLDOWN_HOURS_MIN = 0
AUTHOR_COOLDOWN_HOURS_MAX = 168
DEFAULT_TASK_TIMEOUT_MIN = 0
DEFAULT_TASK_TIMEOUT_MAX = 86_400
EPUB_STALE_DAYS_MIN = 1
EPUB_STALE_DAYS_MAX = 90
ALLOWED_BROWSE_ORDER_BY: frozenset[str] = frozenset({"random", "like", "id"})
ALLOWED_EXPORT_FORMATS: frozenset[str] = frozenset({"txt", "prefer_epub"})


@dataclass(frozen=True)
class LikeFilterTier:
    """One like-count filter & card-highlight tier."""

    value: int
    color: str


DEFAULT_LIKE_FILTER_TIERS: tuple[LikeFilterTier, ...] = (
    LikeFilterTier(value=500, color="#bbf7d0"),
    LikeFilterTier(value=2500, color="#fef08a"),
    LikeFilterTier(value=5000, color="#fecaca"),
)
DEFAULT_TEXT_FILTER_TIERS: tuple[int, ...] = (3000, 10000, 30000)

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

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


@dataclass(frozen=True)
class IntSettingSpec:
    """Declarative specification for one bounded integer system setting."""

    key: str
    field: str
    default: int
    min_value: int
    max_value: int
    label: str


INT_SETTING_SPECS: tuple[IntSettingSpec, ...] = (
    IntSettingSpec(
        key=DEFAULT_MIN_LIKE_SETTING_KEY,
        field="default_min_like",
        default=DEFAULT_BROWSE_MIN_LIKE,
        min_value=0,
        max_value=BROWSE_MIN_LIKE_MAX,
        label="默认最低点赞数",
    ),
    IntSettingSpec(
        key=DEFAULT_MIN_TEXT_SETTING_KEY,
        field="default_min_text",
        default=DEFAULT_BROWSE_MIN_TEXT,
        min_value=0,
        max_value=BROWSE_MIN_TEXT_MAX,
        label="默认最低字数",
    ),
    IntSettingSpec(
        key=DEFAULT_PAGE_SIZE_SETTING_KEY,
        field="default_page_size",
        default=DEFAULT_BROWSE_PAGE_SIZE,
        min_value=BROWSE_PAGE_SIZE_MIN,
        max_value=BROWSE_PAGE_SIZE_MAX,
        label="每页加载数量",
    ),
    IntSettingSpec(
        key=EXPORT_RETENTION_HOURS_SETTING_KEY,
        field="export_retention_hours",
        default=DEFAULT_EXPORT_RETENTION_HOURS,
        min_value=EXPORT_RETENTION_HOURS_MIN,
        max_value=EXPORT_RETENTION_HOURS_MAX,
        label="导出文件保留时长（小时）",
    ),
    IntSettingSpec(
        key=SEARCH_HISTORY_LIMIT_SETTING_KEY,
        field="search_history_limit",
        default=DEFAULT_SEARCH_HISTORY_LIMIT,
        min_value=SEARCH_HISTORY_LIMIT_MIN,
        max_value=SEARCH_HISTORY_LIMIT_MAX,
        label="搜索历史保留条数",
    ),
    IntSettingSpec(
        key=FAILED_MAX_RETRIES_SETTING_KEY,
        field="failed_max_retries",
        default=DEFAULT_FAILED_MAX_RETRIES,
        min_value=FAILED_MAX_RETRIES_MIN,
        max_value=FAILED_MAX_RETRIES_MAX,
        label="下载失败自动跳过阈值",
    ),
    IntSettingSpec(
        key=AUTHOR_COOLDOWN_HOURS_SETTING_KEY,
        field="author_update_cooldown_hours",
        default=DEFAULT_AUTHOR_COOLDOWN_HOURS,
        min_value=AUTHOR_COOLDOWN_HOURS_MIN,
        max_value=AUTHOR_COOLDOWN_HOURS_MAX,
        label="作者抓取冷却时长（小时）",
    ),
    IntSettingSpec(
        key=DEFAULT_TASK_TIMEOUT_SETTING_KEY,
        field="default_task_timeout_sec",
        default=DEFAULT_TASK_TIMEOUT_SEC,
        min_value=DEFAULT_TASK_TIMEOUT_MIN,
        max_value=DEFAULT_TASK_TIMEOUT_MAX,
        label="通用任务默认超时（秒）",
    ),
    IntSettingSpec(
        key=EPUB_STALE_DAYS_SETTING_KEY,
        field="epub_stale_days",
        default=DEFAULT_EPUB_STALE_DAYS,
        min_value=EPUB_STALE_DAYS_MIN,
        max_value=EPUB_STALE_DAYS_MAX,
        label="EPUB 无图判定宽限（天）",
    ),
)

INT_SETTING_SPECS_BY_FIELD: dict[str, IntSettingSpec] = {spec.field: spec for spec in INT_SETTING_SPECS}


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


def validate_int_setting(field: str, value: int) -> int:
    """Validate an integer system setting value against its declared :data:`INT_SETTING_SPECS`."""
    spec = INT_SETTING_SPECS_BY_FIELD[field]
    return _validate_int_range(
        value,
        label=spec.label,
        min_value=spec.min_value,
        max_value=spec.max_value,
    )


def validate_browse_min_like(value: int) -> int:
    """Validate default minimum like filter for discovery browsing."""
    return validate_int_setting("default_min_like", value)


def validate_browse_min_text(value: int) -> int:
    """Validate default minimum text length filter for discovery browsing."""
    return validate_int_setting("default_min_text", value)


def validate_browse_order_by(value: str) -> Literal["random", "like", "id"]:
    """Validate default ordering axis for discovery browsing."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if cleaned not in ALLOWED_BROWSE_ORDER_BY:
        raise ValidationError("默认排序方式仅支持 random / like / id")
    return cast(Literal["random", "like", "id"], cleaned)


def validate_browse_page_size(value: int) -> int:
    """Validate default page size for novel listing pagination."""
    return validate_int_setting("default_page_size", value)


def validate_export_format(value: str) -> Literal["txt", "prefer_epub"]:
    """Validate default batch-export file format mode."""
    cleaned = value.strip() if isinstance(value, str) else ""
    if cleaned not in ALLOWED_EXPORT_FORMATS:
        raise ValidationError("默认导出格式仅支持 txt / prefer_epub")
    return cast(Literal["txt", "prefer_epub"], cleaned)


def validate_export_retention_hours(value: int) -> int:
    """Validate batch export ZIP retention duration in hours."""
    return validate_int_setting("export_retention_hours", value)


def validate_search_history_limit(value: int) -> int:
    """Validate max retained search-history entries."""
    return validate_int_setting("search_history_limit", value)


def validate_failed_max_retries(value: int) -> int:
    """Validate auto-skip failure count threshold."""
    return validate_int_setting("failed_max_retries", value)


def validate_author_cooldown_hours(value: int) -> int:
    """Validate author crawl cooldown duration in hours (0 disables cooldown)."""
    return validate_int_setting("author_update_cooldown_hours", value)


def validate_default_task_timeout_sec(value: int) -> int:
    """Validate default background task timeout in seconds (0 means unlimited)."""
    return validate_int_setting("default_task_timeout_sec", value)


def validate_epub_stale_days(value: int) -> int:
    """Validate stale age in days before ``check_epub`` marks missing-image novels as ``NO_IMAGES``."""
    return validate_int_setting("epub_stale_days", value)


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


def normalize_hex_color(raw: str) -> str:
    """Normalize a ``#RGB`` or ``#RRGGBB`` color string into lowercase ``#rrggbb``."""
    if not isinstance(raw, str):
        raise ValidationError("颜色格式无效，请使用十六进制颜色码（如 #bbf7d0）")
    cleaned = raw.strip()
    if not _HEX_COLOR_RE.fullmatch(cleaned):
        raise ValidationError(f"颜色格式无效：{cleaned or '(空)'}，请使用 #RGB 或 #RRGGBB")
    if len(cleaned) == 4:
        return f"#{cleaned[1] * 2}{cleaned[2] * 2}{cleaned[3] * 2}".lower()
    return cleaned.lower()


def validate_like_filter_tiers(
    raw_tiers: Sequence[LikeFilterTier | Mapping[str, Any]],
) -> tuple[LikeFilterTier, ...]:
    """Validate 1..4 like-count tiers, normalize hex colors, and sort ascending."""
    if not isinstance(raw_tiers, Sequence) or isinstance(raw_tiers, (str, bytes)):
        raise ValidationError("点赞档位必须是列表")
    if not (FILTER_TIERS_MIN_COUNT <= len(raw_tiers) <= FILTER_TIERS_MAX_COUNT):
        raise ValidationError(f"点赞档位数量必须在 {FILTER_TIERS_MIN_COUNT} ~ {FILTER_TIERS_MAX_COUNT} 之间")
    normalized: list[LikeFilterTier] = []
    seen_values: set[int] = set()
    for item in raw_tiers:
        if isinstance(item, LikeFilterTier):
            raw_val: Any = item.value
            raw_color: Any = item.color
        elif isinstance(item, Mapping):
            if "value" not in item or "color" not in item:
                raise ValidationError("点赞档位缺少 value 或 color 字段")
            raw_val = item["value"]
            raw_color = item["color"]
        else:
            raise ValidationError("点赞档位项格式无效")

        val = _validate_int_range(
            raw_val,
            label="点赞档位阈值",
            min_value=1,
            max_value=BROWSE_MIN_LIKE_MAX,
        )
        if val in seen_values:
            raise ValidationError(f"点赞档位阈值不能重复：{val}")
        seen_values.add(val)
        color = normalize_hex_color(raw_color)
        normalized.append(LikeFilterTier(value=val, color=color))

    return tuple(sorted(normalized, key=lambda t: t.value))


def validate_text_filter_tiers(raw_tiers: Sequence[int]) -> tuple[int, ...]:
    """Validate 1..4 word-count tiers and sort ascending."""
    if not isinstance(raw_tiers, Sequence) or isinstance(raw_tiers, (str, bytes)):
        raise ValidationError("字数档位必须是列表")
    if not (FILTER_TIERS_MIN_COUNT <= len(raw_tiers) <= FILTER_TIERS_MAX_COUNT):
        raise ValidationError(f"字数档位数量必须在 {FILTER_TIERS_MIN_COUNT} ~ {FILTER_TIERS_MAX_COUNT} 之间")
    normalized: list[int] = []
    seen_values: set[int] = set()
    for raw_val in raw_tiers:
        val = _validate_int_range(
            raw_val,
            label="字数档位阈值",
            min_value=1,
            max_value=BROWSE_MIN_TEXT_MAX,
        )
        if val in seen_values:
            raise ValidationError(f"字数档位阈值不能重复：{val}")
        seen_values.add(val)
        normalized.append(val)

    return tuple(sorted(normalized))


def serialize_like_filter_tiers_setting(tiers: Sequence[LikeFilterTier]) -> str:
    """Serialize validated like-count tiers as compact JSON."""
    return json.dumps(
        [{"value": int(t.value), "color": t.color} for t in tiers],
        ensure_ascii=False,
    )


def parse_like_filter_tiers_setting(raw: str | None) -> tuple[LikeFilterTier, ...]:
    """Parse stored JSON like-count tiers, falling back to :data:`DEFAULT_LIKE_FILTER_TIERS`."""
    if not raw or not raw.strip():
        return DEFAULT_LIKE_FILTER_TIERS
    try:
        loaded = json.loads(raw)
    except ValueError:
        return DEFAULT_LIKE_FILTER_TIERS
    if not isinstance(loaded, list):
        return DEFAULT_LIKE_FILTER_TIERS
    try:
        return validate_like_filter_tiers(loaded)
    except (ValidationError, TypeError, ValueError, KeyError):
        return DEFAULT_LIKE_FILTER_TIERS


def serialize_text_filter_tiers_setting(tiers: Sequence[int]) -> str:
    """Serialize validated word-count tiers as compact JSON."""
    return json.dumps([int(v) for v in tiers])


def parse_text_filter_tiers_setting(raw: str | None) -> tuple[int, ...]:
    """Parse stored JSON word-count tiers, falling back to :data:`DEFAULT_TEXT_FILTER_TIERS`."""
    if not raw or not raw.strip():
        return DEFAULT_TEXT_FILTER_TIERS
    try:
        loaded = json.loads(raw)
    except ValueError:
        return DEFAULT_TEXT_FILTER_TIERS
    if not isinstance(loaded, list):
        return DEFAULT_TEXT_FILTER_TIERS
    try:
        return validate_text_filter_tiers(loaded)
    except (ValidationError, TypeError, ValueError):
        return DEFAULT_TEXT_FILTER_TIERS


__all__ = [
    "ALLOWED_BROWSE_ORDER_BY",
    "ALLOWED_EXPORT_FORMATS",
    "AUTHOR_COOLDOWN_HOURS_MAX",
    "AUTHOR_COOLDOWN_HOURS_MIN",
    "AUTHOR_COOLDOWN_HOURS_SETTING_KEY",
    "BATCH_DOWNLOAD_FORMAT_SETTING_KEY",
    "BATCH_DOWNLOAD_NAMING_SETTING_KEY",
    "BROWSE_MIN_LIKE_MAX",
    "BROWSE_MIN_TEXT_MAX",
    "BROWSE_PAGE_SIZE_MAX",
    "BROWSE_PAGE_SIZE_MIN",
    "DEFAULT_AUTHOR_COOLDOWN_HOURS",
    "DEFAULT_BROWSE_MIN_LIKE",
    "DEFAULT_BROWSE_MIN_TEXT",
    "DEFAULT_BROWSE_ORDER_BY",
    "DEFAULT_BROWSE_PAGE_SIZE",
    "DEFAULT_EPUB_STALE_DAYS",
    "DEFAULT_EXPORT_FORMAT",
    "DEFAULT_EXPORT_RETENTION_HOURS",
    "DEFAULT_FAILED_MAX_RETRIES",
    "DEFAULT_LIKE_FILTER_TIERS",
    "DEFAULT_MIN_LIKE_SETTING_KEY",
    "DEFAULT_MIN_TEXT_SETTING_KEY",
    "DEFAULT_ORDER_BY_SETTING_KEY",
    "DEFAULT_PAGE_SIZE_SETTING_KEY",
    "DEFAULT_SEARCH_HISTORY_LIMIT",
    "DEFAULT_TASK_TIMEOUT_MAX",
    "DEFAULT_TASK_TIMEOUT_MIN",
    "DEFAULT_TASK_TIMEOUT_SEC",
    "DEFAULT_TASK_TIMEOUT_SETTING_KEY",
    "DEFAULT_TEXT_FILTER_TIERS",
    "EPUB_STALE_DAYS_MAX",
    "EPUB_STALE_DAYS_MIN",
    "EPUB_STALE_DAYS_SETTING_KEY",
    "EXPORT_RETENTION_HOURS_MAX",
    "EXPORT_RETENTION_HOURS_MIN",
    "EXPORT_RETENTION_HOURS_SETTING_KEY",
    "FAILED_MAX_RETRIES_MAX",
    "FAILED_MAX_RETRIES_MIN",
    "FAILED_MAX_RETRIES_SETTING_KEY",
    "FILTER_TIERS_MAX_COUNT",
    "FILTER_TIERS_MIN_COUNT",
    "GLOBAL_PROXY_SETTING_KEY",
    "INT_SETTING_SPECS",
    "INT_SETTING_SPECS_BY_FIELD",
    "IntSettingSpec",
    "LIKE_FILTER_TIERS_SETTING_KEY",
    "LikeFilterTier",
    "SEARCH_HISTORY_LIMIT_MAX",
    "SEARCH_HISTORY_LIMIT_MIN",
    "SEARCH_HISTORY_LIMIT_SETTING_KEY",
    "TELEGRAM_CHAT_ID_SETTING_KEY",
    "TELEGRAM_ENABLED_SETTING_KEY",
    "TELEGRAM_TOKEN_SETTING_KEY",
    "TEXT_FILTER_TIERS_SETTING_KEY",
    "is_masked_secret",
    "mask_secret_value",
    "normalize_hex_color",
    "parse_bounded_int_setting",
    "parse_like_filter_tiers_setting",
    "parse_text_filter_tiers_setting",
    "serialize_like_filter_tiers_setting",
    "serialize_text_filter_tiers_setting",
    "validate_author_cooldown_hours",
    "validate_batch_naming_template",
    "validate_browse_min_like",
    "validate_browse_min_text",
    "validate_browse_order_by",
    "validate_browse_page_size",
    "validate_default_task_timeout_sec",
    "validate_epub_stale_days",
    "validate_export_format",
    "validate_export_retention_hours",
    "validate_failed_max_retries",
    "validate_global_proxy_url",
    "validate_int_setting",
    "validate_like_filter_tiers",
    "validate_search_history_limit",
    "validate_text_filter_tiers",
]
