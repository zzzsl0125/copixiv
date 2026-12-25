"""Pure-ASGI HTTP middlewares: CIDR allow-list, Host validation, CSRF guard, and access log."""

from __future__ import annotations

import ipaddress
import json
import time
from collections.abc import Sequence
from urllib.parse import urlparse

from starlette.types import Receive, Scope, Send

from copixiv.log import logger

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "same-site", "none"})
_LOOPBACK_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)


def _parse_cidr_networks(
    cidrs: Sequence[str] | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    if not cidrs:
        return ()
    return tuple(ipaddress.ip_network(raw.strip(), strict=False) for raw in cidrs if raw and raw.strip())


def _unwrap_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _get_header_values(scope: Scope, target_name: bytes) -> list[str]:
    return [
        value.decode("latin-1") for name, value in scope.get("headers", []) if name.lower() == target_name
    ]


def _extract_single_host_header(scope: Scope) -> str | None:
    values = _get_header_values(scope, b"host")
    if len(values) != 1:
        return None
    raw = values[0].strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    return raw


def _parse_host_and_port(raw: str) -> tuple[str, int | None] | None:
    """Parse an HTTP Host header into ``(hostname, port)`` or ``None`` if malformed."""
    host = raw.strip()
    if not host or any(ch.isspace() for ch in host):
        return None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return None
        addr = host[1:end]
        rest = host[end + 1 :]
        if not rest:
            return addr, None
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (addr, port) if 1 <= port <= 65535 else None
    if ":" in host:
        if host.count(":") > 1:
            return None
        name, port_str = host.rsplit(":", 1)
        if not name or not port_str.isdigit():
            return None
        port = int(port_str)
        return (name, port) if 1 <= port <= 65535 else None
    return host, None


def _format_origin(scheme: str, host: str, port: int | None) -> str:
    """Format a normalized ``scheme://host[:non_default_port]`` origin string."""
    lowered = host.lower()
    if ":" in lowered and not lowered.startswith("["):
        lowered = f"[{lowered}]"
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{lowered}"
    return f"{scheme}://{lowered}:{port}"


def _normalize_origin(raw: str) -> str | None:
    """Normalize an ``Origin`` header to ``scheme://host[:non_default_port]``."""
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "null":
        return None
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    return _format_origin(scheme, parsed.hostname, port)


def _same_origin_from_scope(scope: Scope) -> str | None:
    raw_host = _extract_single_host_header(scope)
    if raw_host is None:
        return None
    parsed = _parse_host_and_port(raw_host)
    if parsed is None:
        return None
    host, port = parsed
    scheme = str(scope.get("scheme") or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    return _format_origin(scheme, host, port)


class AccessLogMiddleware:
    """Log every HTTP request to ``access.log`` via loguru."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.monotonic()
        status_code = 0

        async def _send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 0)
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        except Exception:
            if status_code == 0:
                status_code = 500
            raise
        finally:
            elapsed_ms = (time.monotonic() - start) * 1000
            with logger.contextualize(name="http_access"):
                logger.info(
                    f"{scope['method']} {scope['path']} → {status_code} {elapsed_ms:.1f}ms",
                )


class AllowedCidrMiddleware:
    """Restrict HTTP requests to client IPs inside configured ``allowed_cidrs``."""

    def __init__(self, app, allowed_cidrs: Sequence[str] | None = None):
        self.app = app
        self._networks = _parse_cidr_networks(allowed_cidrs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        peer_host = client[0] if client else None
        if peer_host in (None, ""):
            await _send_json_error(send, 403, "Client IP not allowed")
            return
        # Starlette TestClient supplies literal "testclient" as peer host.
        if peer_host == "testclient":
            peer_host = "127.0.0.1"

        ip = _unwrap_ip(str(peer_host))
        if ip is not None and any(ip in net for net in self._networks):
            await self.app(scope, receive, send)
            return

        await _send_json_error(send, 403, "Client IP not allowed")


class HostValidationMiddleware:
    """Reject requests whose ``Host`` header is missing, malformed, or not allow-listed."""

    def __init__(
        self,
        app,
        allowed_hosts: Sequence[str] | None = None,
        allowed_cidrs: Sequence[str] | None = None,
    ):
        self.app = app
        self.allowed_hosts = list(allowed_hosts or ())
        self._allowed_hosts_lower = frozenset(h.strip().lower() for h in self.allowed_hosts if h.strip())
        self._ip_networks = (*_LOOPBACK_NETWORKS, *_parse_cidr_networks(allowed_cidrs))

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/healthz" and str(scope.get("method", "")).upper() == "GET":
            await self.app(scope, receive, send)
            return

        raw_host = _extract_single_host_header(scope)
        if raw_host is not None:
            parsed = _parse_host_and_port(raw_host)
            if parsed is not None and self._is_allowed(parsed[0]):
                await self.app(scope, receive, send)
                return

        await _send_json_error(send, 400, "Invalid Host header")

    def _is_allowed(self, host: str) -> bool:
        lowered = host.lower()
        if lowered == "localhost" or lowered in self._allowed_hosts_lower:
            return True
        ip = _unwrap_ip(host)
        if ip is not None:
            return any(ip in net for net in self._ip_networks)
        return False


class CsrfProtectionMiddleware:
    """Guard mutating HTTP requests against cross-site browser CSRF via ``Origin`` / ``Sec-Fetch-Site``."""

    def __init__(self, app, allowed_origins: Sequence[str] | None = None):
        self.app = app
        self._allowed_origins = frozenset(
            norm for raw in (allowed_origins or ()) if (norm := _normalize_origin(raw)) is not None
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method not in _MUTATING_METHODS:
            await self.app(scope, receive, send)
            return

        origins = _get_header_values(scope, b"origin")
        fetch_sites = _get_header_values(scope, b"sec-fetch-site")

        if origins:
            if len(origins) != 1:
                await _send_json_error(send, 403, "Cross-origin mutating request blocked")
                return
            normalized_origin = _normalize_origin(origins[0])
            if normalized_origin is None:
                await _send_json_error(send, 403, "Cross-origin mutating request blocked")
                return
            same_origin = _same_origin_from_scope(scope)
            if normalized_origin != same_origin and normalized_origin not in self._allowed_origins:
                await _send_json_error(send, 403, "Cross-origin mutating request blocked")
                return
            await self.app(scope, receive, send)
            return

        if fetch_sites and any(v.strip().lower() not in _ALLOWED_FETCH_SITES for v in fetch_sites):
            await _send_json_error(send, 403, "Cross-site mutating request blocked")
            return

        await self.app(scope, receive, send)


async def _send_json_error(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
