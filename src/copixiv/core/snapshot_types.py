"""Typed dataclass records shared between PostgreSQL snapshots and the Rust engine."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class SlimNovelRecord:
    """Named-field slim projection record consumed directly by ``copixiv_rs``."""

    id: int
    title: str
    author_id: int | None = None
    author_name: str | None = None
    series_id: int | None = None
    series_name: str | None = None
    series_index: int | None = None
    text: int = 0
    like: int = 0
    view: int = 0
    has_epub: bool = False
    file_missing: bool = False
    body_locked: bool = False
    create_time_us: int = 0
    source: str = ""
    source_key: str = ""
    is_favourite: bool = False
    is_special_follow: bool = False
    tags: list[str] = field(default_factory=list)
    chapter_count: int = 1
    is_series: bool = False


__all__ = [
    "SlimNovelRecord",
]
