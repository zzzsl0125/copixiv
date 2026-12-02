"""System API endpoints."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from copixiv.core.settings import (
    DEFAULT_BROWSE_MIN_LIKE,
    DEFAULT_BROWSE_MIN_TEXT,
    DEFAULT_BROWSE_ORDER_BY,
    DEFAULT_BROWSE_PAGE_SIZE,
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


class SystemConfigResponse(BaseModel):
    """Merged runtime configuration returned by ``GET/PUT /api/system/config``."""

    global_proxy_url: str = ""
    batch_download_naming: str
    exclude_blocked_tag_novels: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_bot_token_configured: bool = False
    telegram_chat_id: str = ""
    default_min_like: int = DEFAULT_BROWSE_MIN_LIKE
    default_min_text: int = DEFAULT_BROWSE_MIN_TEXT
    default_order_by: Literal["random", "like", "id"] = DEFAULT_BROWSE_ORDER_BY
    default_page_size: int = DEFAULT_BROWSE_PAGE_SIZE
    runtime_info: SystemRuntimeInfo


class SystemConfigUpdate(BaseModel):
    """Partial update payload for ``PUT /api/system/config``."""

    exclude_blocked_tag_novels: bool | None = None
    global_proxy_url: str | None = None
    batch_download_naming: str | None = None
    telegram_enabled: bool | None = None
    telegram_bot_token: str | None = None
    clear_telegram_bot_token: bool | None = None
    telegram_chat_id: str | None = None
    default_min_like: int | None = None
    default_min_text: int | None = None
    default_order_by: Literal["random", "like", "id"] | None = None
    default_page_size: int | None = None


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
            telegram_enabled=data.telegram_enabled,
            telegram_bot_token=data.telegram_bot_token,
            clear_telegram_bot_token=data.clear_telegram_bot_token,
            telegram_chat_id=data.telegram_chat_id,
            default_min_like=data.default_min_like,
            default_min_text=data.default_min_text,
            default_order_by=data.default_order_by,
            default_page_size=data.default_page_size,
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
