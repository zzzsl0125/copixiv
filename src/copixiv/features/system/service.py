"""System configuration resolution, updates, hot reload, and notification testing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy.orm import Session

from copixiv.core.exceptions import ValidationError
from copixiv.core.search import EXCLUDE_BLOCKED_SETTING_KEY, parse_bool_setting
from copixiv.core.settings import (
    ALLOWED_BROWSE_ORDER_BY,
    ALLOWED_EXPORT_FORMATS,
    BATCH_DOWNLOAD_FORMAT_SETTING_KEY,
    BATCH_DOWNLOAD_NAMING_SETTING_KEY,
    DEFAULT_BROWSE_ORDER_BY,
    DEFAULT_EXPORT_FORMAT,
    DEFAULT_MIN_LIKE_SETTING_KEY,
    DEFAULT_MIN_TEXT_SETTING_KEY,
    DEFAULT_ORDER_BY_SETTING_KEY,
    GLOBAL_PROXY_SETTING_KEY,
    INT_SETTING_SPECS,
    INT_SETTING_SPECS_BY_FIELD,
    LIKE_FILTER_TIERS_SETTING_KEY,
    TELEGRAM_CHAT_ID_SETTING_KEY,
    TELEGRAM_ENABLED_SETTING_KEY,
    TELEGRAM_TOKEN_SETTING_KEY,
    TEXT_FILTER_TIERS_SETTING_KEY,
    IntSettingSpec,
    LikeFilterTier,
    is_masked_secret,
    mask_secret_value,
    parse_bounded_int_setting,
    parse_like_filter_tiers_setting,
    parse_text_filter_tiers_setting,
    serialize_like_filter_tiers_setting,
    serialize_text_filter_tiers_setting,
    validate_batch_naming_template,
    validate_browse_order_by,
    validate_export_format,
    validate_global_proxy_url,
    validate_int_setting,
    validate_like_filter_tiers,
    validate_text_filter_tiers,
)
from copixiv.core.sources import normalize_proxy_url
from copixiv.core.time import resolve_local_timezone, timezone_display_name
from copixiv.db.tx import read_transaction, run_write_transaction_sync
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.system.repo import SQLAlchemySettingRepository

if TYPE_CHECKING:
    from copixiv.config import AppConfig
    from copixiv.features.sources.service import SourceService
    from copixiv.notify.telegram import RuntimeTelegramNotifier
    from copixiv.sources.http import SourceHttpManager

_SYSTEM_SETTING_KEYS: tuple[str, ...] = (
    EXCLUDE_BLOCKED_SETTING_KEY,
    GLOBAL_PROXY_SETTING_KEY,
    BATCH_DOWNLOAD_NAMING_SETTING_KEY,
    BATCH_DOWNLOAD_FORMAT_SETTING_KEY,
    TELEGRAM_ENABLED_SETTING_KEY,
    TELEGRAM_TOKEN_SETTING_KEY,
    TELEGRAM_CHAT_ID_SETTING_KEY,
    DEFAULT_ORDER_BY_SETTING_KEY,
    LIKE_FILTER_TIERS_SETTING_KEY,
    TEXT_FILTER_TIERS_SETTING_KEY,
    *(spec.key for spec in INT_SETTING_SPECS),
)


def _resolve_spec_from_map(values: Mapping[str, str], spec: IntSettingSpec) -> int:
    return parse_bounded_int_setting(
        values.get(spec.key),
        default=spec.default,
        min_value=spec.min_value,
        max_value=spec.max_value,
    )


def _resolve_int_setting(session: Session, field: str) -> int:
    spec = INT_SETTING_SPECS_BY_FIELD[field]
    values = SQLAlchemySettingRepository(session).get_values((spec.key,))
    return _resolve_spec_from_map(values, spec)


def _resolve_export_format_from_map(values: Mapping[str, str]) -> Literal["txt", "prefer_epub"]:
    raw = (values.get(BATCH_DOWNLOAD_FORMAT_SETTING_KEY) or "").strip()
    if raw in ALLOWED_EXPORT_FORMATS:
        return cast(Literal["txt", "prefer_epub"], raw)
    return DEFAULT_EXPORT_FORMAT


def _seed_telegram_from_config(app_config: AppConfig) -> tuple[bool, str, str]:
    entries = getattr(app_config, "notifications", None) or []
    if not entries:
        return False, "", ""
    entry = entries[0]
    token = str(getattr(entry, "token", "") or "").strip()
    raw_chat = getattr(entry, "chat_id", "")
    chat_id = str(raw_chat).strip() if raw_chat not in (None, "") else ""
    return bool(token and chat_id), token, chat_id


def _resolve_global_proxy_from_map(values: Mapping[str, str], app_config: AppConfig) -> str:
    if GLOBAL_PROXY_SETTING_KEY in values:
        # Empty string in DB means explicitly cleared by the user; do not fall back to config.yaml.
        return normalize_proxy_url(values[GLOBAL_PROXY_SETTING_KEY]) or ""
    return app_config.proxy.normalized_url() or ""


def _resolve_batch_naming_from_map(values: Mapping[str, str], app_config: AppConfig) -> str:
    if BATCH_DOWNLOAD_NAMING_SETTING_KEY in values:
        raw = values[BATCH_DOWNLOAD_NAMING_SETTING_KEY]
        try:
            return validate_batch_naming_template(raw)
        except ValidationError:
            pass
    return app_config.batch_download.naming


def _resolve_telegram_from_map(values: Mapping[str, str], app_config: AppConfig) -> tuple[bool, str, str]:
    cfg_enabled, cfg_token, cfg_chat_id = _seed_telegram_from_config(app_config)
    token = values[TELEGRAM_TOKEN_SETTING_KEY].strip() if TELEGRAM_TOKEN_SETTING_KEY in values else cfg_token
    chat_id = (
        values[TELEGRAM_CHAT_ID_SETTING_KEY].strip()
        if TELEGRAM_CHAT_ID_SETTING_KEY in values
        else cfg_chat_id
    )
    if TELEGRAM_ENABLED_SETTING_KEY in values:
        enabled = parse_bool_setting(values[TELEGRAM_ENABLED_SETTING_KEY], default=False)
    else:
        enabled = cfg_enabled
    return enabled, token, chat_id


def resolve_browse_defaults(values: Mapping[str, str]) -> dict[str, Any]:
    """Parse discovery browse default settings with safe fallback to built-in constants."""
    raw_order = (values.get(DEFAULT_ORDER_BY_SETTING_KEY) or "").strip()
    default_order_by = raw_order if raw_order in ALLOWED_BROWSE_ORDER_BY else DEFAULT_BROWSE_ORDER_BY
    return {
        "default_min_like": _resolve_spec_from_map(values, INT_SETTING_SPECS_BY_FIELD["default_min_like"]),
        "default_min_text": _resolve_spec_from_map(values, INT_SETTING_SPECS_BY_FIELD["default_min_text"]),
        "default_order_by": default_order_by,
        "default_page_size": _resolve_spec_from_map(values, INT_SETTING_SPECS_BY_FIELD["default_page_size"]),
    }


def resolve_effective_batch_naming(session: Session, app_config: AppConfig) -> str:
    """Return effective default batch-download naming template (DB override > config.yaml)."""
    values = SQLAlchemySettingRepository(session).get_values((BATCH_DOWNLOAD_NAMING_SETTING_KEY,))
    return _resolve_batch_naming_from_map(values, app_config)


def resolve_effective_export_format(session: Session) -> Literal["txt", "prefer_epub"]:
    """Return effective default batch-export file format mode."""
    values = SQLAlchemySettingRepository(session).get_values((BATCH_DOWNLOAD_FORMAT_SETTING_KEY,))
    return _resolve_export_format_from_map(values)


def resolve_export_retention_hours(session: Session) -> int:
    """Return effective batch-export ZIP retention duration in hours."""
    return _resolve_int_setting(session, "export_retention_hours")


def resolve_search_history_limit(session: Session) -> int:
    """Return max retained search-history entries."""
    return _resolve_int_setting(session, "search_history_limit")


def resolve_failed_max_retries(session: Session) -> int:
    """Return auto-skip failure count threshold."""
    return _resolve_int_setting(session, "failed_max_retries")


def resolve_author_cooldown_hours(session: Session) -> int:
    """Return author crawl cooldown duration in hours (0 disables cooldown)."""
    return _resolve_int_setting(session, "author_update_cooldown_hours")


def resolve_default_task_timeout_sec(session: Session) -> int:
    """Return default background task timeout in seconds (0 means unlimited)."""
    return _resolve_int_setting(session, "default_task_timeout_sec")


def resolve_epub_stale_days(session: Session) -> int:
    """Return stale grace days before ``check_epub`` marks missing-image novels as ``NO_IMAGES``."""
    return _resolve_int_setting(session, "epub_stale_days")


def resolve_effective_global_proxy(session: Session, app_config: AppConfig) -> str:
    """Return effective global proxy URL (DB override > config.yaml)."""
    values = SQLAlchemySettingRepository(session).get_values((GLOBAL_PROXY_SETTING_KEY,))
    return _resolve_global_proxy_from_map(values, app_config)


def resolve_effective_telegram(session: Session, app_config: AppConfig) -> tuple[bool, str, str]:
    """Return effective Telegram notification tuple ``(enabled, token, chat_id)``."""
    values = SQLAlchemySettingRepository(session).get_values(
        (
            TELEGRAM_ENABLED_SETTING_KEY,
            TELEGRAM_TOKEN_SETTING_KEY,
            TELEGRAM_CHAT_ID_SETTING_KEY,
        )
    )
    return _resolve_telegram_from_map(values, app_config)


def build_system_config_response(
    session: Session,
    app_config: AppConfig,
    source_service: SourceService | None = None,
) -> dict[str, Any]:
    """Assemble the complete merged system config + read-only runtime metadata."""
    values = SQLAlchemySettingRepository(session).get_values(_SYSTEM_SETTING_KEYS)
    tg_enabled, tg_token, tg_chat_id = _resolve_telegram_from_map(values, app_config)
    browse = resolve_browse_defaults(values)
    inheriting = source_service.list_inheriting_proxy_sources() if source_service is not None else []
    enabled_sources = (
        [
            plugin.manifest.display_name
            for plugin in source_service.registry.all_plugins()
            if source_service.is_enabled(plugin.manifest.source)
        ]
        if source_service is not None
        else []
    )
    like_tiers = parse_like_filter_tiers_setting(values.get(LIKE_FILTER_TIERS_SETTING_KEY))
    text_tiers = parse_text_filter_tiers_setting(values.get(TEXT_FILTER_TIERS_SETTING_KEY))
    return {
        "global_proxy_url": _resolve_global_proxy_from_map(values, app_config),
        "batch_download_naming": _resolve_batch_naming_from_map(values, app_config),
        "default_export_format": _resolve_export_format_from_map(values),
        "exclude_blocked_tag_novels": parse_bool_setting(
            values.get(EXCLUDE_BLOCKED_SETTING_KEY),
            default=True,
        ),
        "telegram_enabled": tg_enabled,
        "telegram_bot_token": mask_secret_value(tg_token),
        "telegram_bot_token_configured": bool(tg_token),
        "telegram_chat_id": tg_chat_id,
        **{spec.field: _resolve_spec_from_map(values, spec) for spec in INT_SETTING_SPECS},
        "default_order_by": browse["default_order_by"],
        "like_filter_tiers": [{"value": t.value, "color": t.color} for t in like_tiers],
        "text_filter_tiers": list(text_tiers),
        "runtime_info": {
            "download_dir": app_config.path.download or "download",
            "backup_dir": app_config.backup.dir or "backups",
            "cron_timezone": timezone_display_name(resolve_local_timezone()),
            "api_key_enabled": bool(app_config.security.api_key),
            "inheriting_proxy_sources": inheriting,
            "allowed_hosts": list(app_config.security.allowed_hosts),
            "enabled_sources": enabled_sources,
        },
    }


def _cascade_reset_default_if_missing(
    repo: SQLAlchemySettingRepository,
    *,
    setting_key: str,
    field: str,
    valid_values: set[int],
) -> None:
    """Reset a tier-backed default filter to 0 if its current value is no longer in *valid_values*."""
    stored = repo.get_values((setting_key,))
    current = _resolve_spec_from_map(stored, INT_SETTING_SPECS_BY_FIELD[field])
    if current != 0 and current not in valid_values:
        repo.set_int(setting_key, 0)


def update_system_config(
    uow: SqlUnitOfWork,
    app_config: AppConfig,
    *,
    http_manager: SourceHttpManager,
    source_service: SourceService,
    notifier: RuntimeTelegramNotifier,
    exclude_blocked_tag_novels: bool | None = None,
    global_proxy_url: str | None = None,
    batch_download_naming: str | None = None,
    default_export_format: str | None = None,
    export_retention_hours: int | None = None,
    telegram_enabled: bool | None = None,
    telegram_bot_token: str | None = None,
    clear_telegram_bot_token: bool | None = None,
    telegram_chat_id: str | None = None,
    default_min_like: int | None = None,
    default_min_text: int | None = None,
    like_filter_tiers: Sequence[Mapping[str, Any] | LikeFilterTier] | None = None,
    text_filter_tiers: Sequence[int] | None = None,
    default_order_by: str | None = None,
    default_page_size: int | None = None,
    search_history_limit: int | None = None,
    failed_max_retries: int | None = None,
    author_update_cooldown_hours: int | None = None,
    default_task_timeout_sec: int | None = None,
    epub_stale_days: int | None = None,
) -> dict[str, Any]:
    """Validate, persist, hot-reload runtime subsystems, and return updated system config."""
    validated_proxy = validate_global_proxy_url(global_proxy_url) if global_proxy_url is not None else None
    validated_naming = (
        validate_batch_naming_template(batch_download_naming) if batch_download_naming is not None else None
    )
    validated_export_format = (
        validate_export_format(default_export_format) if default_export_format is not None else None
    )
    validated_order_by = validate_browse_order_by(default_order_by) if default_order_by is not None else None
    validated_like_tiers = (
        validate_like_filter_tiers(like_filter_tiers) if like_filter_tiers is not None else None
    )
    validated_text_tiers = (
        validate_text_filter_tiers(text_filter_tiers) if text_filter_tiers is not None else None
    )

    raw_int_updates: dict[str, int | None] = {
        "default_min_like": default_min_like,
        "default_min_text": default_min_text,
        "default_page_size": default_page_size,
        "export_retention_hours": export_retention_hours,
        "search_history_limit": search_history_limit,
        "failed_max_retries": failed_max_retries,
        "author_update_cooldown_hours": author_update_cooldown_hours,
        "default_task_timeout_sec": default_task_timeout_sec,
        "epub_stale_days": epub_stale_days,
    }
    validated_int_pairs: list[tuple[str, int]] = [
        (INT_SETTING_SPECS_BY_FIELD[field].key, validate_int_setting(field, val))
        for field, val in raw_int_updates.items()
        if val is not None
    ]

    next_token_to_write: str | None = None
    if telegram_bot_token is not None:
        if telegram_bot_token != "" and not telegram_bot_token.strip():
            raise ValidationError("Telegram Bot Token 不能为空白")
        cleaned_token = telegram_bot_token.strip()
        if cleaned_token and not is_masked_secret(cleaned_token):
            next_token_to_write = cleaned_token
    if next_token_to_write is None and clear_telegram_bot_token is True:
        next_token_to_write = ""

    next_chat_id = telegram_chat_id.strip() if telegram_chat_id is not None else None
    telegram_touched = (
        telegram_enabled is not None or next_token_to_write is not None or next_chat_id is not None
    )

    def _write(tx: SqlUnitOfWork) -> tuple[bool, str, str]:
        repo = SQLAlchemySettingRepository(tx.session)
        if exclude_blocked_tag_novels is not None:
            repo.set_value(
                EXCLUDE_BLOCKED_SETTING_KEY,
                "true" if exclude_blocked_tag_novels else "false",
            )
        if validated_proxy is not None:
            repo.set_value(GLOBAL_PROXY_SETTING_KEY, validated_proxy)
        if validated_naming is not None:
            repo.set_value(BATCH_DOWNLOAD_NAMING_SETTING_KEY, validated_naming)
        if validated_export_format is not None:
            repo.set_value(BATCH_DOWNLOAD_FORMAT_SETTING_KEY, validated_export_format)
        if validated_order_by is not None:
            repo.set_value(DEFAULT_ORDER_BY_SETTING_KEY, validated_order_by)
        if telegram_enabled is not None:
            repo.set_value(TELEGRAM_ENABLED_SETTING_KEY, "true" if telegram_enabled else "false")
        if next_token_to_write is not None:
            repo.set_value(TELEGRAM_TOKEN_SETTING_KEY, next_token_to_write)
        if next_chat_id is not None:
            repo.set_value(TELEGRAM_CHAT_ID_SETTING_KEY, next_chat_id)
        for key, int_val in validated_int_pairs:
            repo.set_int(key, int_val)
        if validated_like_tiers is not None:
            repo.set_value(
                LIKE_FILTER_TIERS_SETTING_KEY,
                serialize_like_filter_tiers_setting(validated_like_tiers),
            )
            if default_min_like is None:
                _cascade_reset_default_if_missing(
                    repo,
                    setting_key=DEFAULT_MIN_LIKE_SETTING_KEY,
                    field="default_min_like",
                    valid_values={t.value for t in validated_like_tiers},
                )
        if validated_text_tiers is not None:
            repo.set_value(
                TEXT_FILTER_TIERS_SETTING_KEY,
                serialize_text_filter_tiers_setting(validated_text_tiers),
            )
            if default_min_text is None:
                _cascade_reset_default_if_missing(
                    repo,
                    setting_key=DEFAULT_MIN_TEXT_SETTING_KEY,
                    field="default_min_text",
                    valid_values=set(validated_text_tiers),
                )
        return resolve_effective_telegram(tx.session, app_config)

    eff_tg_enabled, eff_tg_token, eff_tg_chat_id = run_write_transaction_sync(uow, _write)

    if validated_proxy is not None and http_manager.set_global_proxy(validated_proxy or None):
        source_service.reload_inheriting_sources(uow)

    if telegram_touched:
        notifier.reconfigure(
            enabled=eff_tg_enabled,
            token=eff_tg_token,
            chat_id=eff_tg_chat_id,
        )

    with uow.begin(read_only=True):
        return build_system_config_response(uow.session, app_config, source_service)


async def send_telegram_test_notification(
    uow: SqlUnitOfWork,
    app_config: AppConfig,
    notifier: RuntimeTelegramNotifier,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
) -> dict[str, Any]:
    """Send a one-shot test notification via Telegram and return diagnostic result."""
    if bot_token is not None and bot_token != "" and not bot_token.strip():
        raise ValidationError("Telegram Bot Token 不能为空白")

    _, stored_token, stored_chat_id = await read_transaction(
        uow,
        lambda tx: resolve_effective_telegram(tx.session, app_config),
    )

    cleaned_token = bot_token.strip() if isinstance(bot_token, str) else ""
    eff_token = cleaned_token if cleaned_token and not is_masked_secret(cleaned_token) else stored_token

    cleaned_chat_id = chat_id.strip() if isinstance(chat_id, str) else ""
    eff_chat_id = cleaned_chat_id if cleaned_chat_id else stored_chat_id

    ok, message, latency_ms = await notifier.send_test_message(
        token=eff_token,
        chat_id=eff_chat_id,
    )
    return {"ok": ok, "message": message, "latency_ms": latency_ms}


__all__ = [
    "build_system_config_response",
    "resolve_author_cooldown_hours",
    "resolve_browse_defaults",
    "resolve_default_task_timeout_sec",
    "resolve_effective_batch_naming",
    "resolve_effective_export_format",
    "resolve_effective_global_proxy",
    "resolve_effective_telegram",
    "resolve_epub_stale_days",
    "resolve_export_retention_hours",
    "resolve_failed_max_retries",
    "resolve_search_history_limit",
    "send_telegram_test_notification",
    "update_system_config",
]
