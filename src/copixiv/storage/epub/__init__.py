"""Unified streaming EPUB3 and merged TXT builders."""

from copixiv.storage.epub.builder import (
    CSS_STYLE,
    EpubBuilder,
    EpubBuildResult,
    SeriesBookSpec,
    SeriesChapterSource,
    format_chapter_heading,
    write_series_epub,
    write_series_txt,
)

__all__ = [
    "CSS_STYLE",
    "EpubBuildResult",
    "EpubBuilder",
    "SeriesBookSpec",
    "SeriesChapterSource",
    "format_chapter_heading",
    "write_series_epub",
    "write_series_txt",
]
