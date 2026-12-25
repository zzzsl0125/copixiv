"""Timestamp normalization, epoch-microsecond conversion, and calendar windows."""

from __future__ import annotations

import calendar
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_JST = ZoneInfo("Asia/Tokyo")
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def resolve_local_timezone() -> tzinfo:
    """Resolve an IANA ``ZoneInfo`` timezone when available, else local tzinfo."""
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        try:
            return ZoneInfo(tz_env)
        except (ZoneInfoNotFoundError, ValueError):
            pass

    localtime = Path("/etc/localtime")
    try:
        if localtime.is_symlink():
            target = str(localtime.resolve())
            if "/zoneinfo/" in target:
                zone_name = target.split("/zoneinfo/", 1)[1]
                return ZoneInfo(zone_name)
    except (OSError, ZoneInfoNotFoundError, ValueError):
        pass

    return datetime.now().astimezone().tzinfo or ZoneInfo("UTC")


def timezone_display_name(tz: tzinfo) -> str:
    """Return a human-readable timezone name such as ``Asia/Shanghai``."""
    if isinstance(tz, ZoneInfo):
        return tz.key
    return datetime.now(tz).tzname() or str(tz)


def parse_pixiv_time(value: str | datetime | None) -> datetime | None:
    """Normalise a Pixiv source timestamp to an aware UTC ``datetime``.

    Date-only ``YYYY-MM-DD`` strings are interpreted as UTC midnight so
    ISO date-prefix round-trips do not shift back a day. Naive ``datetime``
    values or naive date-time strings are interpreted in ``Asia/Tokyo`` before
    converting to UTC. Returns ``None`` for empty or unparseable input.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None and _DATE_ONLY_RE.match(s):
            return dt.replace(tzinfo=UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_JST)
    return dt.astimezone(UTC)


def datetime_to_us(dt: datetime | None) -> int | None:
    """Convert a Python ``datetime`` to exact integer UTC microseconds.

    Naive ``datetime`` values are treated as UTC so conversion never depends on
    the host OS timezone.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt_utc = dt.astimezone(UTC)
    delta = dt_utc - _UTC_EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def us_to_datetime(us: int | None) -> datetime | None:
    """Convert integer UTC microseconds back to a UTC ``datetime``."""
    if us is None:
        return None
    return _UTC_EPOCH + timedelta(microseconds=us)


def month_ranges(end_date: datetime, months: int) -> Iterator[tuple[datetime, datetime]]:
    """Yield ``(start, end)`` for the last *months* calendar windows.

    Uses O(1) ``divmod`` month arithmetic and preserves ``end_date.tzinfo`` on
    every boundary.
    """
    tz = end_date.tzinfo
    base_total = end_date.year * 12 + (end_date.month - 1)
    for offset in range(months):
        if offset == 0:
            yield datetime(end_date.year, end_date.month, 1, tzinfo=tz), end_date
            continue
        year, zero_month = divmod(base_total - offset, 12)
        month = zero_month + 1
        last_day = calendar.monthrange(year, month)[1]
        yield (
            datetime(year, month, 1, tzinfo=tz),
            datetime(year, month, last_day, 23, 59, 59, tzinfo=tz),
        )


def parse_retry_after(
    header_value: str | None,
    *,
    default: float,
    max_wait: float = 600.0,
) -> float:
    """Parse an HTTP ``Retry-After`` header (integer seconds or HTTP-date)."""
    if not header_value:
        return default
    raw = header_value.strip()
    if not raw:
        return default
    try:
        seconds = float(raw)
        return min(max(seconds, 0.0), max_wait)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return min(max(delta, 0.0), max_wait)
    except (TypeError, ValueError):
        return default


__all__ = [
    "datetime_to_us",
    "month_ranges",
    "parse_pixiv_time",
    "parse_retry_after",
    "resolve_local_timezone",
    "timezone_display_name",
    "us_to_datetime",
]
