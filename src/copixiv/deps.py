"""FastAPI dependencies — session factory, unit of work, and typed access to
application services stored on ``app.state``.

``app.state`` is populated by the container's lifespan; it is read ONLY here,
so endpoints depend on typed ``Annotated`` aliases instead of string-keyed
state lookups.
"""

from __future__ import annotations

from typing import Annotated, Any, Protocol

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from copixiv.config import AppConfig
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.sources.service import SourceService
from copixiv.notify.telegram import RuntimeTelegramNotifier
from copixiv.pixiv.accounts import AccountPool
from copixiv.pixiv.client import PixivClient
from copixiv.sources.http import SourceHttpManager
from copixiv.sources.registry import SourceRegistry
from copixiv.storage.file_storage import FileStorage


class ExportTaskInfoProtocol(Protocol):
    """Structural interface for export task metadata returned by ``TaskManagerProtocol``."""

    @property
    def zip_name(self) -> str | None: ...


class TaskManagerProtocol(Protocol):
    """Structural interface for the task manager stored on ``app.state``."""

    def reload_cron_jobs(self) -> None: ...
    def run_task(self, name: str, params: dict[str, Any] | None = None) -> int: ...
    def run_task_now(self, task_id: int) -> None: ...
    def cancel_task(self, task_id: int) -> str: ...
    def get_export_info(self, task_id: int) -> ExportTaskInfoProtocol | None: ...


def get_session_factory(request: Request) -> sessionmaker[Session]:
    """The process-wide SQLAlchemy session factory (app.state)."""
    return request.app.state.session_factory


def get_app_config(request: Request) -> AppConfig:
    """The application config object (app.state)."""
    return request.app.state.config


def get_account_pool(request: Request) -> AccountPool:
    """The process-wide Pixiv account pool (app.state)."""
    return request.app.state.account_pool


def get_file_storage(request: Request) -> FileStorage:
    """The file-storage service (app.state)."""
    return request.app.state.file_storage


def get_pixiv_client(request: Request) -> PixivClient:
    """The shared Pixiv client (app.state)."""
    return request.app.state.client


def get_task_manager(request: Request) -> TaskManagerProtocol:
    """The task-manager facade (app.state)."""
    return request.app.state.task_manager


def get_source_registry(request: Request) -> SourceRegistry:
    """The process-wide source plugin registry (app.state)."""
    return request.app.state.source_registry


def get_source_service(request: Request) -> SourceService:
    """The multi-source config/credential application service (app.state)."""
    return request.app.state.source_service


def get_source_http_manager(request: Request) -> SourceHttpManager:
    """The per-source HTTP client manager (app.state)."""
    return request.app.state.http_manager


def get_image_downloader(request: Request) -> Any:
    """The shared novel asset pipeline (app.state)."""
    return request.app.state.image_downloader


def get_notifier(request: Request) -> RuntimeTelegramNotifier:
    """The runtime hot-reconfigurable Telegram notifier (app.state)."""
    return request.app.state.notifier


SessionFactoryDep = Annotated[sessionmaker[Session], Depends(get_session_factory)]
AppConfigDep = Annotated[AppConfig, Depends(get_app_config)]
AccountPoolDep = Annotated[AccountPool, Depends(get_account_pool)]
FileStorageDep = Annotated[FileStorage, Depends(get_file_storage)]
PixivClientDep = Annotated[PixivClient, Depends(get_pixiv_client)]
TaskManagerDep = Annotated[TaskManagerProtocol, Depends(get_task_manager)]
SourceRegistryDep = Annotated[SourceRegistry, Depends(get_source_registry)]
SourceServiceDep = Annotated[SourceService, Depends(get_source_service)]
SourceHttpManagerDep = Annotated[SourceHttpManager, Depends(get_source_http_manager)]
ImageDownloaderDep = Annotated[Any, Depends(get_image_downloader)]
NotifierDep = Annotated[RuntimeTelegramNotifier, Depends(get_notifier)]


def get_uow(session_factory: SessionFactoryDep) -> SqlUnitOfWork:
    """Return an unopened request-scoped unit of work."""
    return SqlUnitOfWork(session_factory)


UowDep = Annotated[SqlUnitOfWork, Depends(get_uow)]
