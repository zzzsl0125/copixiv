"""Per-source HTTP client and ImageDownloader lifecycle management."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from copixiv.core.sources import ProxyMode, normalize_proxy_url
from copixiv.storage.image_downloader import ImageDownloader

_DEFAULT_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16)
_IMAGE_LIMITS = httpx.Limits(max_connections=16, max_keepalive_connections=8)


def _make_cookie_stripping_hooks(client_ref: list[httpx.AsyncClient]) -> dict[str, list[Any]]:
    async def _strip_request_cookies(request: httpx.Request) -> None:
        request.headers.pop("cookie", None)
        if client_ref:
            client_ref[0].cookies.clear()

    async def _strip_response_cookies(response: httpx.Response) -> None:
        response.cookies.clear()
        if client_ref:
            client_ref[0].cookies.clear()

    return {
        "request": [_strip_request_cookies],
        "response": [_strip_response_cookies],
    }


def _build_async_client(
    *,
    proxy: str | None,
    timeout: float,
    limits: httpx.Limits,
    strip_cookies: bool = False,
) -> httpx.AsyncClient:
    client_ref: list[httpx.AsyncClient] = []
    event_hooks = _make_cookie_stripping_hooks(client_ref) if strip_cookies else None
    client = httpx.AsyncClient(
        proxy=proxy,
        timeout=timeout,
        limits=limits,
        event_hooks=event_hooks,
        trust_env=False,
    )
    client_ref.append(client)
    return client


@dataclass(frozen=True)
class _SourceHttpSpec:
    proxy: str | None
    strip_cookies: bool
    image_headers: tuple[tuple[str, str], ...]
    timeout: float


@dataclass
class _SourceHttpEntry:
    spec: _SourceHttpSpec
    client: httpx.AsyncClient
    image_client: httpx.AsyncClient
    image_downloader: ImageDownloader


class SourceHttpManager:
    """Manages isolated ``httpx.AsyncClient`` and ``ImageDownloader`` instances per source.

    Uses in-flight reference counting via :meth:`borrow` / :meth:`borrow_image_downloader`
    so proxy hot-reloads gracefully retire old clients once active requests finish.
    """

    def __init__(self, global_proxy_url: str | None = None, *, timeout: float = 30.0) -> None:
        self._global_proxy_url = normalize_proxy_url(global_proxy_url)
        self._timeout = timeout
        self._lock = threading.Lock()
        self._global_client: httpx.AsyncClient | None = None
        self._entries: dict[str, _SourceHttpEntry] = {}
        self._retired: list[httpx.AsyncClient] = []
        self._in_flight: dict[int, int] = {}
        self._pending_close: dict[int, httpx.AsyncClient] = {}

    @property
    def global_proxy_url(self) -> str | None:
        """Return the current effective global proxy URL, or ``None`` for direct."""
        with self._lock:
            return self._global_proxy_url

    def _new_global_client_locked(self) -> httpx.AsyncClient:
        return _build_async_client(
            proxy=self._global_proxy_url,
            timeout=self._timeout,
            limits=_DEFAULT_LIMITS,
        )

    def _acquire_ref_locked(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        self._in_flight[cid] = self._in_flight.get(cid, 0) + 1

    def _release_ref_locked(self, client: httpx.AsyncClient) -> httpx.AsyncClient | None:
        cid = id(client)
        remaining = self._in_flight.get(cid, 0) - 1
        if remaining > 0:
            self._in_flight[cid] = remaining
            return None
        self._in_flight.pop(cid, None)
        return self._pending_close.pop(cid, None)

    def _retire_locked(self, *clients: httpx.AsyncClient) -> None:
        for client in clients:
            self._retired.append(client)

    def _ensure_entry_locked(self, source: str) -> _SourceHttpEntry:
        entry = self._entries.get(source)
        if entry is None:
            entry = self._build_entry_locked(
                source,
                proxy_mode="inherit",
                proxy_url=None,
                strip_cookies=False,
                image_headers=None,
                timeout=None,
            )
            self._entries[source] = entry
        return entry

    def _resolve_proxy_locked(self, proxy_mode: ProxyMode, proxy_url: str | None) -> str | None:
        if proxy_mode == "direct":
            return None
        if proxy_mode == "custom":
            return normalize_proxy_url(proxy_url)
        return self._global_proxy_url

    def _build_entry_locked(
        self,
        source: str,
        *,
        proxy_mode: ProxyMode,
        proxy_url: str | None,
        strip_cookies: bool,
        image_headers: Mapping[str, str] | None,
        timeout: float | None,
    ) -> _SourceHttpEntry:
        del source
        effective_proxy = self._resolve_proxy_locked(proxy_mode, proxy_url)
        effective_timeout = self._timeout if timeout is None else timeout
        normalized_headers = tuple(sorted((str(k), str(v)) for k, v in (image_headers or {}).items()))
        spec = _SourceHttpSpec(
            proxy=effective_proxy,
            strip_cookies=strip_cookies,
            image_headers=normalized_headers,
            timeout=effective_timeout,
        )
        client = _build_async_client(
            proxy=effective_proxy,
            timeout=effective_timeout,
            limits=_DEFAULT_LIMITS,
            strip_cookies=strip_cookies,
        )
        image_client = _build_async_client(
            proxy=effective_proxy,
            timeout=effective_timeout,
            limits=_IMAGE_LIMITS,
            strip_cookies=True,
        )
        downloader = ImageDownloader(
            http_client=image_client,
            max_concurrency=4,
            default_headers=dict(normalized_headers) if normalized_headers else None,
        )
        return _SourceHttpEntry(
            spec=spec,
            client=client,
            image_client=image_client,
            image_downloader=downloader,
        )

    def get_global_client(self) -> httpx.AsyncClient:
        """Return the shared global ``httpx.AsyncClient``, initializing lazily if needed."""
        with self._lock:
            if self._global_client is None or self._global_client.is_closed:
                self._global_client = self._new_global_client_locked()
            return self._global_client

    @asynccontextmanager
    async def borrow_global(self) -> AsyncIterator[httpx.AsyncClient]:
        """Borrow the shared global client while preventing premature close during reload."""
        with self._lock:
            if self._global_client is None or self._global_client.is_closed:
                self._global_client = self._new_global_client_locked()
            client = self._global_client
            self._acquire_ref_locked(client)
        try:
            yield client
        finally:
            with self._lock:
                to_close = self._release_ref_locked(client)
            if to_close is not None:
                with contextlib.suppress(Exception):
                    await to_close.aclose()

    def set_global_proxy(self, proxy_url: str | None) -> bool:
        """Hot-update the global proxy URL, rotating the shared client if initialized.

        Returns ``True`` when the effective global proxy URL changed.
        """
        normalized = normalize_proxy_url(proxy_url)
        with self._lock:
            if normalized == self._global_proxy_url:
                return False
            self._global_proxy_url = normalized
            if self._global_client is not None:
                self._retire_locked(self._global_client)
                self._global_client = self._new_global_client_locked()
            return True

    def resolve_proxy(self, proxy_mode: ProxyMode, proxy_url: str | None) -> str | None:
        """Resolve effective proxy URL for a source's proxy mode."""
        with self._lock:
            return self._resolve_proxy_locked(proxy_mode, proxy_url)

    def configure_source(
        self,
        source: str,
        *,
        proxy_mode: ProxyMode = "inherit",
        proxy_url: str | None = None,
        strip_cookies: bool = False,
        image_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.AsyncClient:
        """Create or hot-swap the HTTP client and image downloader for *source*."""
        with self._lock:
            effective_proxy = self._resolve_proxy_locked(proxy_mode, proxy_url)
            effective_timeout = self._timeout if timeout is None else timeout
            normalized_headers = tuple(sorted((str(k), str(v)) for k, v in (image_headers or {}).items()))
            spec = _SourceHttpSpec(
                proxy=effective_proxy,
                strip_cookies=strip_cookies,
                image_headers=normalized_headers,
                timeout=effective_timeout,
            )

            existing = self._entries.get(source)
            if existing is not None and existing.spec == spec and not existing.client.is_closed:
                return existing.client

            entry = self._build_entry_locked(
                source,
                proxy_mode=proxy_mode,
                proxy_url=proxy_url,
                strip_cookies=strip_cookies,
                image_headers=image_headers,
                timeout=timeout,
            )
            self._entries[source] = entry
            if existing is not None:
                self._retire_locked(existing.client, existing.image_client)
            return entry.client

    def get_client(self, source: str) -> httpx.AsyncClient:
        """Return the active ``httpx.AsyncClient`` for *source*, initializing lazily if needed."""
        with self._lock:
            return self._ensure_entry_locked(source).client

    def get_image_downloader(self, source: str) -> ImageDownloader:
        """Return the active ``ImageDownloader`` for *source*, initializing lazily if needed."""
        with self._lock:
            return self._ensure_entry_locked(source).image_downloader

    @asynccontextmanager
    async def borrow(self, source: str) -> AsyncIterator[httpx.AsyncClient]:
        """Borrow the active client for *source*, keeping it alive across proxy hot-reloads."""
        with self._lock:
            client = self._ensure_entry_locked(source).client
            self._acquire_ref_locked(client)
        try:
            yield client
        finally:
            with self._lock:
                to_close = self._release_ref_locked(client)
            if to_close is not None:
                with contextlib.suppress(Exception):
                    await to_close.aclose()

    @asynccontextmanager
    async def borrow_image_downloader(self, source: str) -> AsyncIterator[ImageDownloader]:
        """Borrow the active ``ImageDownloader`` for *source*, pinning its ``image_client``."""
        with self._lock:
            entry = self._ensure_entry_locked(source)
            downloader = entry.image_downloader
            img_client = entry.image_client
            self._acquire_ref_locked(img_client)
        try:
            yield downloader
        finally:
            with self._lock:
                to_close = self._release_ref_locked(img_client)
            if to_close is not None:
                with contextlib.suppress(Exception):
                    await to_close.aclose()

    def clear_cookies(self, source: str) -> None:
        """Clear stored cookies on the active client for *source*, if initialized."""
        with self._lock:
            entry = self._entries.get(source)
            client = entry.client if entry is not None else None
        if client is not None:
            client.cookies.clear()

    async def aclose_retired(self) -> None:
        """Close retired clients with zero in-flight borrows; defer still-borrowed ones."""
        ready_to_close: list[httpx.AsyncClient] = []
        with self._lock:
            retired = self._retired
            self._retired = []
            for client in retired:
                cid = id(client)
                if self._in_flight.get(cid, 0) > 0:
                    self._pending_close[cid] = client
                else:
                    self._pending_close.pop(cid, None)
                    ready_to_close.append(client)
        for client in ready_to_close:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def aclose(self) -> None:
        """Close all active and retired HTTP clients."""
        with self._lock:
            clients: list[httpx.AsyncClient] = list(self._retired)
            self._retired.clear()
            clients.extend(self._pending_close.values())
            self._pending_close.clear()
            self._in_flight.clear()
            if self._global_client is not None:
                clients.append(self._global_client)
                self._global_client = None
            for entry in self._entries.values():
                clients.append(entry.client)
                clients.append(entry.image_client)
            self._entries.clear()

        seen: set[int] = set()
        for client in clients:
            cid = id(client)
            if cid in seen:
                continue
            seen.add(cid)
            with contextlib.suppress(Exception):
                await client.aclose()


__all__ = ["SourceHttpManager"]
