"""Multi-source plugin package — registry, HTTP manager, and built-in sources."""

from __future__ import annotations

from copixiv.sources.base import BaseSourcePlugin
from copixiv.sources.http import SourceHttpManager
from copixiv.sources.local import LocalSourcePlugin
from copixiv.sources.pixiv import PixivSourcePlugin, resolve_pixiv_client
from copixiv.sources.registry import SourceRegistry


def build_default_source_registry(
    *,
    http_manager: SourceHttpManager | None = None,
    wire_pixiv_client: bool = False,
) -> SourceRegistry:
    """Build a :class:`SourceRegistry` pre-loaded with all built-in source plugins."""
    from copixiv.sources.esj import EsjSourcePlugin

    if wire_pixiv_client:
        if http_manager is None:
            raise ValueError("http_manager is required when wire_pixiv_client=True")
        pixiv_plugin = PixivSourcePlugin.create_default(http_manager=http_manager)
    else:
        pixiv_plugin = PixivSourcePlugin(http_manager=http_manager)

    return SourceRegistry(
        [
            pixiv_plugin,
            LocalSourcePlugin(),
            EsjSourcePlugin(http_manager=http_manager),
        ]
    )


__all__ = [
    "BaseSourcePlugin",
    "LocalSourcePlugin",
    "PixivSourcePlugin",
    "SourceHttpManager",
    "SourceRegistry",
    "build_default_source_registry",
    "resolve_pixiv_client",
]
