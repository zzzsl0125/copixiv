"""File storage — manages novel text and EPUB files on disk."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from copixiv.core import naming as formats
from copixiv.core.models import SOURCE_LOCAL
from copixiv.log import logger
from copixiv.storage.atomic import resolve_within_root, write_text_atomic

_SHARD_DIR_RE = re.compile(r"^\d{4,}$")


class FileStorage:
    """Manages novel text and EPUB files on the local filesystem."""

    def __init__(self, download_dir: str = "./runtime/download"):
        self.download_dir = download_dir
        self._root = Path(download_dir).resolve()

    def novel_text_path(
        self,
        novel_id: int,
        title: str,
        source: str | None = None,
        *,
        series_id: int | None = None,
        series_name: str | None = None,
        series_index: int | None = None,
        series_dir: str | Path | None = None,
    ) -> Path:
        return Path(
            formats.build_path(
                novel_id,
                title,
                self.download_dir,
                source=source,
                series_id=series_id,
                series_name=series_name,
                series_index=series_index,
                series_dir=series_dir,
            )
        )

    def find_existing_series_dir(
        self,
        sibling_paths: Iterable[str | None],
        source: str,
    ) -> Path | None:
        """Return an existing series directory under ``{root}/{source}/`` among sibling paths."""
        source_dir_name = formats.source_subdir(source)
        source_root = (self._root / source_dir_name).resolve()
        fallback: Path | None = None
        for raw_path in sibling_paths:
            if not raw_path:
                continue
            resolved = resolve_within_root(Path(raw_path), self._root)
            if resolved is None:
                continue
            parent = resolved.parent
            if parent.parent != source_root:
                continue
            if _SHARD_DIR_RE.fullmatch(parent.name):
                continue
            candidate = Path(self.download_dir) / parent.relative_to(self._root)
            if parent.is_dir():
                return candidate
            if fallback is None:
                fallback = candidate
        return fallback

    def adopt_anchor(self, anchor: str | None) -> str | None:
        """Return *anchor* when it is a usable write target, else ``None``."""
        if not anchor:
            return None
        resolved = resolve_within_root(Path(anchor), self._root)
        if resolved is None:
            logger.warning(
                "忽略 download 根之外的 path，按标题重新计算：{}",
                anchor,
            )
            return None
        if not self._fits_name_max(resolved.name):
            logger.warning(
                "stored path 超过 NAME_MAX，按标题重新计算：{}",
                anchor,
            )
            return None
        return anchor

    @staticmethod
    def _fits_name_max(basename: str, limit: int = 255) -> bool:
        """Whether ``basename`` and its sibling ``.epub`` fit *limit* bytes."""
        epub_name = Path(basename).with_suffix(formats.suffix_for(formats.EPUB)).name
        worst = max(len(basename.encode("utf-8")), len(epub_name.encode("utf-8")))
        return worst <= limit

    def local_novel_path(
        self,
        novel_id: int,
        title: str,
        kind: str = formats.TEXT,
    ) -> Path:
        """``{download_dir}/local/{shard}/{safe_title}_{id}{suffix}``."""
        return Path(formats.build_path(novel_id, title, self.download_dir, kind=kind, source=SOURCE_LOCAL))

    def save_novel_text(
        self,
        novel_id: int,
        title: str,
        content: str,
        anchor: str | Path | None = None,
        source: str | None = None,
        *,
        series_id: int | None = None,
        series_name: str | None = None,
        series_index: int | None = None,
        series_dir: str | Path | None = None,
    ) -> Path:
        """Write novel text to disk. Returns the file path."""
        path = (
            Path(anchor)
            if anchor
            else self.novel_text_path(
                novel_id,
                title,
                source=source,
                series_id=series_id,
                series_name=series_name,
                series_index=series_index,
                series_dir=series_dir,
            )
        )
        write_text_atomic(path, content, root=self._root)
        logger.info(
            f'下载: #{novel_id} "{title}" → {path} ({len(content)} 字符)',
        )
        return path

    def read_novel_text(
        self,
        novel_id: int,
        title: str,
        anchor: str | Path | None = None,
        source: str | None = None,
        *,
        series_id: int | None = None,
        series_name: str | None = None,
        series_index: int | None = None,
        series_dir: str | Path | None = None,
    ) -> str | None:
        """Read the stored text — ``None`` when there is no usable local copy."""
        path = (
            Path(anchor)
            if anchor
            else self.novel_text_path(
                novel_id,
                title,
                source=source,
                series_id=series_id,
                series_name=series_name,
                series_index=series_index,
                series_dir=series_dir,
            )
        )
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return None
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            logger.warning(f"读取本地正文失败，按无本地副本处理: {path}")
            return None
        return content or None

    def delete_novel_files(self, novel_path: str, *, novel_id: int | None = None) -> None:
        """Delete a novel's ``.txt`` and ``.epub`` files and prune empty parent dirs."""
        del novel_id
        resolved = resolve_within_root(Path(novel_path), self._root)
        if resolved is None:
            logger.warning(
                "Refusing to delete files outside download dir: {}",
                novel_path,
            )
            return

        for suffix in formats.ALL_SUFFIXES:
            _unlink(resolved.with_suffix(suffix))
        self._rmdir_if_empty(resolved.parent)

    def delete_novels_files(self, novel_paths: Iterable[str | None]) -> None:
        """Batch-delete novel ``.txt`` and ``.epub`` files and prune empty parent dirs."""
        parents: set[Path] = set()
        for novel_path in novel_paths:
            if not novel_path:
                continue
            resolved = resolve_within_root(Path(novel_path), self._root)
            if resolved is None:
                logger.warning(
                    "Refusing to delete files outside download dir: {}",
                    novel_path,
                )
                continue
            for suffix in formats.ALL_SUFFIXES:
                _unlink(resolved.with_suffix(suffix))
            parents.add(resolved.parent)

        for parent in parents:
            self._rmdir_if_empty(parent)

    def _rmdir_if_empty(self, parent: Path) -> None:
        current = parent.resolve()
        while current != self._root and resolve_within_root(current, self._root) is not None:
            try:
                if any(current.iterdir()):
                    break
                current.rmdir()
            except OSError:
                break
            current = current.parent


def _unlink(path: Path) -> None:
    """Best-effort delete: a cleanup failure must not abort the others."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning(f"删除文件失败（继续清理其余文件）: {path}")
