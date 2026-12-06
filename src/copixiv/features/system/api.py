"""System API endpoints."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from copixiv.core.settings import (
    DEFAULT_AUTHOR_COOLDOWN_HOURS,
    DEFAULT_BROWSE_MIN_LIKE,
    DEFAULT_BROWSE_MIN_TEXT,
    DEFAULT_BROWSE_ORDER_BY,
    DEFAULT_BROWSE_PAGE_SIZE,
    DEFAULT_EPUB_STALE_DAYS,
    DEFAULT_EXPORT_FORMAT,
    DEFAULT_EXPORT_RETENTION_HOURS,
    DEFAULT_FAILED_MAX_RETRIES,
    DEFAULT_LIKE_FILTER_TIERS,
    DEFAULT_SEARCH_HISTORY_LIMIT,
    DEFAULT_TASK_TIMEOUT_SEC,
    DEFAULT_TEXT_FILTER_TIERS,
)
from copixiv.deps import (
    AppConfigDep,
    NotifierDep,
    SourceHttpManagerDep,
    SourceServiceDep,
    UowDep,
)
from copixiv.features.system.service import (
    build_system_config_response,
    send_telegram_test_notification,
    update_system_config,
)

# ---------------------------------------------------------------------------
# System config schemas — carried with the feature (S1).
# ---------------------------------------------------------------------------


class SystemRuntimeInfo(BaseModel):
    """Read-only process and deployment environment facts shown in UI."""

    download_dir: str
    backup_dir: str
    cron_timezone: str
    api_key_enabled: bool
    inheriting_proxy_sources: list[str] = Field(default_factory=list)
    allowed_hosts: list[str] = Field(default_factory=list)
    enabled_sources: list[str] = Field(default_factory=list)


class LikeFilterTierSchema(BaseModel):
    """One like-count filter & card-highlight tier."""

    value: int
    color: str


def _default_like_filter_tiers() -> list[LikeFilterTierSchema]:
    return [LikeFilterTierSchema(value=t.value, color=t.color) for t in DEFAULT_LIKE_FILTER_TIERS]


def _default_text_filter_tiers() -> list[int]:
    return list(DEFAULT_TEXT_FILTER_TIERS)


class SystemConfigResponse(BaseModel):
    """Merged runtime configuration returned by ``GET/PUT /api/system/config``."""

    global_proxy_url: str = ""
    batch_download_naming: str
    default_export_format: Literal["txt", "prefer_epub"] = DEFAULT_EXPORT_FORMAT
    export_retention_hours: int = DEFAULT_EXPORT_RETENTION_HOURS
    exclude_blocked_tag_novels: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_bot_token_configured: bool = False
    telegram_chat_id: str = ""
    default_min_like: int = DEFAULT_BROWSE_MIN_LIKE
    default_min_text: int = DEFAULT_BROWSE_MIN_TEXT
    like_filter_tiers: list[LikeFilterTierSchema] = Field(default_factory=_default_like_filter_tiers)
    text_filter_tiers: list[int] = Field(default_factory=_default_text_filter_tiers)
    default_order_by: Literal["random", "like", "id"] = DEFAULT_BROWSE_ORDER_BY
    default_page_size: int = DEFAULT_BROWSE_PAGE_SIZE
    search_history_limit: int = DEFAULT_SEARCH_HISTORY_LIMIT
    failed_max_retries: int = DEFAULT_FAILED_MAX_RETRIES
    author_update_cooldown_hours: int = DEFAULT_AUTHOR_COOLDOWN_HOURS
    default_task_timeout_sec: int = DEFAULT_TASK_TIMEOUT_SEC
    epub_stale_days: int = DEFAULT_EPUB_STALE_DAYS
    runtime_info: SystemRuntimeInfo


class SystemConfigUpdate(BaseModel):
    """Partial update payload for ``PUT /api/system/config``."""

    exclude_blocked_tag_novels: bool | None = None
    global_proxy_url: str | None = None
    batch_download_naming: str | None = None
    default_export_format: Literal["txt", "prefer_epub"] | None = None
    export_retention_hours: int | None = None
    telegram_enabled: bool | None = None
    telegram_bot_token: str | None = None
    clear_telegram_bot_token: bool | None = None
    telegram_chat_id: str | None = None
    default_min_like: int | None = None
    default_min_text: int | None = None
    like_filter_tiers: list[LikeFilterTierSchema] | None = None
    text_filter_tiers: list[int] | None = None
    default_order_by: Literal["random", "like", "id"] | None = None
    default_page_size: int | None = None
    search_history_limit: int | None = None
    failed_max_retries: int | None = None
    author_update_cooldown_hours: int | None = None
    default_task_timeout_sec: int | None = None
    epub_stale_days: int | None = None


class TelegramTestRequest(BaseModel):
    """Optional override inputs for ``POST /api/system/notifications/telegram/test``."""

    bot_token: str | None = None
    chat_id: str | None = None


class TelegramTestResponse(BaseModel):
    """Diagnostic result from sending a one-shot Telegram test notification."""

    ok: bool
    message: str
    latency_ms: int | None = None


router = APIRouter()


@router.get("/config", response_model=SystemConfigResponse)
def get_system_config(
    app_config: AppConfigDep,
    uow: UowDep,
    source_service: SourceServiceDep,
):
    """Return merged runtime settings (DB overrides > config.yaml > defaults)."""
    with uow.begin(read_only=True):
        return build_system_config_response(uow.session, app_config, source_service)


@router.put("/config", response_model=SystemConfigResponse)
async def update_system_config_endpoint(
    data: SystemConfigUpdate,
    app_config: AppConfigDep,
    uow: UowDep,
    http_manager: SourceHttpManagerDep,
    source_service: SourceServiceDep,
    notifier: NotifierDep,
):
    """Persist partial system setting updates and hot-reload affected runtimes."""
    try:
        return await asyncio.to_thread(
            update_system_config,
            uow,
            app_config,
            http_manager=http_manager,
            source_service=source_service,
            notifier=notifier,
            exclude_blocked_tag_novels=data.exclude_blocked_tag_novels,
            global_proxy_url=data.global_proxy_url,
            batch_download_naming=data.batch_download_naming,
            default_export_format=data.default_export_format,
            export_retention_hours=data.export_retention_hours,
            telegram_enabled=data.telegram_enabled,
            telegram_bot_token=data.telegram_bot_token,
            clear_telegram_bot_token=data.clear_telegram_bot_token,
            telegram_chat_id=data.telegram_chat_id,
            default_min_like=data.default_min_like,
            default_min_text=data.default_min_text,
            like_filter_tiers=(
                [t.model_dump() for t in data.like_filter_tiers]
                if data.like_filter_tiers is not None
                else None
            ),
            text_filter_tiers=data.text_filter_tiers,
            default_order_by=data.default_order_by,
            default_page_size=data.default_page_size,
            search_history_limit=data.search_history_limit,
            failed_max_retries=data.failed_max_retries,
            author_update_cooldown_hours=data.author_update_cooldown_hours,
            default_task_timeout_sec=data.default_task_timeout_sec,
            epub_stale_days=data.epub_stale_days,
        )
    finally:
        await http_manager.aclose_retired()


@router.post("/notifications/telegram/test", response_model=TelegramTestResponse)
async def send_telegram_test_endpoint(
    app_config: AppConfigDep,
    uow: UowDep,
    notifier: NotifierDep,
    data: TelegramTestRequest | None = None,
):
    """Send a one-shot test notification via Telegram using supplied or stored config."""
    payload = data or TelegramTestRequest()
    return await send_telegram_test_notification(
        uow,
        app_config,
        notifier,
        bot_token=payload.bot_token,
        chat_id=payload.chat_id,
    )
