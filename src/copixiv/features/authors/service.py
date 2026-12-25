"""Author application services: name resolution and author deletion.

Resolves Pixiv author names by ``source_key`` in two phases:
``collect_pixiv_author_names`` (lock-free DB + API lookup) and
``writeback_pixiv_author_names`` (DB write inside caller's write tx).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from copixiv.core.draft import safe_get
from copixiv.core.exceptions import NotFoundError
from copixiv.core.models import SOURCE_PIXIV, TaskResult
from copixiv.core.sources import SourceCredentialRecord, SourceRuntimeConfig
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.log import logger
from copixiv.pixiv.client import PixivClient
from copixiv.storage.file_storage import FileStorage


async def collect_pixiv_author_names(
    author_source_keys: set[str],
    *,
    uow: SqlUnitOfWork,
    client: PixivClient,
) -> dict[str, str]:
    """Collect Pixiv author names keyed by ``source_key`` without holding the write lock."""
    keys = {str(k) for k in author_source_keys if k}
    if not keys:
        return {}

    raw_resolved = await read_transaction(
        uow,
        lambda read_uow: SQLAlchemyAuthorRepository(read_uow.session).get_names_by_source_keys(
            SOURCE_PIXIV, keys
        ),
    )
    resolved = {k: name for k, name in raw_resolved.items() if name}

    missing = sorted(k for k in keys - set(resolved) if k.isdigit() and int(k) > 0)
    api_names: dict[str, str] = {}
    if missing:
        results = await asyncio.gather(
            *[fetch_author_name(client, int(k)) for k in missing],
        )
        for key, name in zip(missing, results, strict=True):
            if name:
                api_names[key] = name

    return {**resolved, **api_names}


async def fetch_author_name(
    client: PixivClient | None,
    author_id: int,
) -> str | None:
    """Ask Pixiv for one author's display name.

    ``None`` on every failure path — no client, non-positive id, API error,
    empty name.  The caller decides whether that is fatal; none of today's
    callers treat it as such (the name is a cache, the ``author_id`` is the
    identity).
    """
    if client is None or author_id <= 0:
        return None
    try:
        result = await client.user_detail(author_id)
    except Exception as exc:  # noqa: BLE001 — any transport/auth error degrades
        logger.warning(f"Failed to fetch name for author #{author_id}: {exc}")
        return None
    name = safe_get(result, "user.name", "")
    return name or None


def writeback_pixiv_author_names(
    mapping: dict[str, str],
    uow: SqlUnitOfWork,
) -> None:
    """Persist resolved Pixiv author names keyed by ``source_key``."""
    author_repo = SQLAlchemyAuthorRepository(uow.session)
    for key, name in mapping.items():
        if key and name:
            author_repo.update_author_name_by_source_key(SOURCE_PIXIV, key, name)


async def delete_author(
    author_id: int,
    *,
    uow: SqlUnitOfWork,
    file_storage: FileStorage,
    source_registry: Any | None = None,
    source_service: Any | None = None,
) -> TaskResult:
    """Delete an author and all their stored data from PG, disk, and remote follow list."""

    def _delete_in_tx(
        uw: SqlUnitOfWork,
    ) -> tuple[
        dict[str, Any] | None,
        list[str],
        bool,
        SourceRuntimeConfig | None,
        Sequence[SourceCredentialRecord],
    ]:
        repo = SQLAlchemyAuthorRepository(uw.session)
        author_info = repo.get_by_id(author_id)
        if author_info is None:
            raise NotFoundError(f"Author {author_id} not found")
        paths = repo.delete_author_and_data(author_id)

        src = str(author_info.get("source") or "").strip()
        if not src:
            return author_info, paths, False, None, ()
        if source_service is not None:
            enabled = bool(source_service.is_enabled(src))
            if not enabled:
                return author_info, paths, False, None, ()
            runtime = source_service.get_runtime_config(src, session=uw.session)
            creds = source_service.get_credentials(src, session=uw.session)
            return author_info, paths, True, runtime, creds
        return author_info, paths, True, SourceRuntimeConfig(source=src, enabled=True), ()

    author_info, paths, enabled, runtime, creds = await run_write_transaction(uow, _delete_in_tx)

    for path in paths:
        await asyncio.to_thread(file_storage.delete_novel_files, path)

    if author_info is not None and enabled:
        src = str(author_info.get("source") or "").strip()
        src_key = str(author_info.get("source_key") or "")
        registry = (
            source_service.registry
            if source_service is not None and getattr(source_service, "registry", None) is not None
            else source_registry
        )
        plugin = registry.get(src) if (registry is not None and src) else None
        if plugin is not None and src_key:
            effective_runtime = (
                runtime if runtime is not None else SourceRuntimeConfig(source=src, enabled=True)
            )
            await plugin.on_author_deleted(src_key, effective_runtime, creds)

    return TaskResult(summary=f"已删除作者 #{author_id} 及其全部小说")
