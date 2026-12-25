"""Shared Pixiv HTTP constants and Retry-After parsing."""

from __future__ import annotations

from typing import Any

from copixiv.core.time import parse_retry_after

# Mobile iOS headers expected by Pixiv App API and image CDN.
PIXIV_IOS_USER_AGENT = "PixivIOSApp/7.13.3 (iOS 14.6; iPhone13,2)"
PIXIV_REFERER = "https://www.pixiv.net/"

PIXIV_API_HEADERS: dict[str, str] = {
    "app-os": "ios",
    "app-os-version": "14.6",
    "user-agent": PIXIV_IOS_USER_AGENT,
}

PIXIV_IMAGE_HEADERS: dict[str, str] = {
    "Referer": PIXIV_REFERER,
    "User-Agent": PIXIV_IOS_USER_AGENT,
}


def pick_image_url(
    urls: Any,
    order: tuple[str, ...] = ("original", "large", "medium", "small"),
) -> str | None:
    """Pick the best available image URL by preference order.

    Tolerates ``None`` and dicts missing some sizes (the webview API
    omits sizes it does not carry).
    """
    if not isinstance(urls, dict):
        return None
    for key in order:
        url = urls.get(key)
        if url:
            return url
    return None


__all__ = [
    "PIXIV_API_HEADERS",
    "PIXIV_IMAGE_HEADERS",
    "PIXIV_IOS_USER_AGENT",
    "PIXIV_REFERER",
    "parse_retry_after",
    "pick_image_url",
]
