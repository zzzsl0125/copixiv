"""System configuration resolution, updates, hot reload, and notification testing."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from copixiv.core.exceptions import ValidationError
from copixiv.core.search import EXCLUDE_BLOCKED_SETTING_KEY, parse_bool_setting
from copixiv.core.settings import (
    ALLOWED_BROWSE_ORDER_BY,
    BATCH_DOWNLOAD_NAMING_SETTING_KEY,
    BROWSE_MIN_LIKE_MAX,
    BROWSE_MIN_TEXT_MAX,
    BROWSE_PAGE_SIZE_MAX,
    BROWSE_PAGE_SIZE_MIN,
    DEFAULT_BROWSE_MIN_LIKE,
    DEFAULT_BROWSE_MIN_TEXT,
    DEFAULT_BROWSE_ORDER_BY,
    DEFAULT_BROWSE_PAGE_SIZE,
    DEFAULT_MIN_LIKE_SETTING_KEY,
    DEFAULT_MIN_TEXT_SETTING_KEY,
    DEFAULT_ORDER_BY_SETTING_KEY,
    DEFAULT_PAGE_SIZE_SETTING_KEY,
    GLOBAL_PROXY_SETTING_KEY,
    TELEGRAM_CHAT_ID_SETTING_KEY,
    TELEGRAM_ENABLED_SETTING_KEY,
    TELEGRAM_TOKEN_SETTING_KEY,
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
    TELEGRAM_ENABLED_SETTING_KEY,
    TELEGRAM_TOKEN_SETTING_KEY,
    TELEGRAM_CHAT_ID_SETTING_KEY,
    DEFAULT_MIN_LIKE_SETTING_KEY,
    DEFAULT_MIN_TEXT_SETTING_KEY,
    DEFAULT_ORDER_BY_SETTING_KEY,
    DEFAULT_PAGE_SIZE_SETTING_KEY,
)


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
        "default_min_like": parse_bounded_int_setting(
            values.get(DEFAULT_MIN_LIKE_SETTING_KEY),
            default=DEFAULT_BROWSE_MIN_LIKE,
            min_value=0,
            max_value=BROWSE_MIN_LIKE_MAX,
        ),
        "default_min_text": parse_bounded_int_setting(
            values.get(DEFAULT_MIN_TEXT_SETTING_KEY),
            default=DEFAULT_BROWSE_MIN_TEXT,
            min_value=0,
            max_value=BROWSE_MIN_TEXT_MAX,
        ),
        "default_order_by": default_order_by,
        "default_page_size": parse_bounded_int_setting(
            values.get(DEFAULT_PAGE_SIZE_SETTING_KEY),
            default=DEFAULT_BROWSE_PAGE_SIZE,
            min_value=BROWSE_PAGE_SIZE_MIN,
            max_value=BROWSE_PAGE_SIZE_MAX,
        ),
    }


def resolve_effective_batch_naming(session: Session, app_config: AppConfig) -> str:
    """Return effective default batch-download naming template (DB override > config.yaml)."""
    values = SQLAlchemySettingRepository(session).get_values((BATCH_DOWNLOAD_NAMING_SETTING_KEY,))
    return _resolve_batch_naming_from_map(values, app_config)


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
    return {
        "global_proxy_url": _resolve_global_proxy_from_map(values, app_config),
        "batch_download_naming": _resolve_batch_naming_from_map(values, app_config),
        "exclude_blocked_tag_novels": parse_bool_setting(
            values.get(EXCLUDE_BLOCKED_SETTING_KEY),
            default=True,
        ),
        "telegram_enabled": tg_enabled,
        "telegram_bot_token": mask_secret_value(tg_token),
        "telegram_bot_token_configured": bool(tg_token),
        "telegram_chat_id": tg_chat_id,
        **browse,
        "runtime_info": {
            "download_dir": app_config.path.download or "download",
            "backup_dir": app_config.backup.dir or "backups",
            "cron_timezone": timezone_display_name(resolve_local_timezone()),
            "api_key_enabled": bool(app_config.security.api_key),
            "inheriting_proxy_sources": inheriting,
        },
    }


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
    telegram_enabled: bool | None = None,
    telegram_bot_token: str | None = None,
    clear_telegram_bot_token: bool | None = None,
    telegram_chat_id: str | None = None,
    default_min_like: int | None = None,
    default_min_text: int | None = None,
    default_order_by: str | None = None,
    default_page_size: int | None = None,
) -> dict[str, Any]:
    """Validate, persist, hot-reload runtime subsystems, and return updated system config."""
    validated_proxy = validate_global_proxy_url(global_proxy_url) if global_proxy_url is not None else None
    validated_naming = (
        validate_batch_naming_template(batch_download_naming) if batch_download_naming is not None else None
    )
    validated_min_like = validate_browse_min_like(default_min_like) if default_min_like is not None else None
    validated_min_text = validate_browse_min_text(default_min_text) if default_min_text is not None else None
    validated_order_by = validate_browse_order_by(default_order_by) if default_order_by is not None else None
    validated_page_size = validate_browse_page_size(default_page_size) if default_page_size is not None else None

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
        if telegram_enabled is not None:
            repo.set_value(TELEGRAM_ENABLED_SETTING_KEY, "true" if telegram_enabled else "false")
        if next_token_to_write is not None:
            repo.set_value(TELEGRAM_TOKEN_SETTING_KEY, next_token_to_write)
        if next_chat_id is not None:
            repo.set_value(TELEGRAM_CHAT_ID_SETTING_KEY, next_chat_id)
        if validated_min_like is not None:
            repo.set_int(DEFAULT_MIN_LIKE_SETTING_KEY, validated_min_like)
        if validated_min_text is not None:
            repo.set_int(DEFAULT_MIN_TEXT_SETTING_KEY, validated_min_text)
        if validated_order_by is not None:
            repo.set_value(DEFAULT_ORDER_BY_SETTING_KEY, validated_order_by)
        if validated_page_size is not None:
            repo.set_int(DEFAULT_PAGE_SIZE_SETTING_KEY, validated_page_size)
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
    "resolve_browse_defaults",
    "resolve_effective_batch_naming",
    "resolve_effective_global_proxy",
    "resolve_effective_telegram",
    "send_telegram_test_notification",
    "update_system_config",
]
