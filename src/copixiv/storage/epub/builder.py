"""Unified streaming EPUB3 and merged TXT builder — standard-library ``zipfile`` packaging."""

from __future__ import annotations

import html
import io
import re
import threading
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from copixiv.core import naming as formats
from copixiv.core.draft import NovelDraft
from copixiv.core.models import UNKNOWN_AUTHOR
from copixiv.core.text import IMAGE_PLACEHOLDER_PATTERN
from copixiv.log import logger
from copixiv.storage.atomic import atomic_write, resolve_within_root, write_text_atomic

CSS_STYLE = """
body { font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; margin: 5%; text-align: justify; }
h1 { text-align: center; }
.author { text-align: center; font-style: italic; margin-bottom: 2em; }
.illust-container { text-align: center; margin: 1em 0; }
.illust { max-width: 100%; height: auto; }
.illust-missing { border: 1px dashed #999; color: #777; padding: 1.5em; font-size: 0.9em; }
.cover-container { text-align: center; height: 100%; display: flex; justify-content: center; align-items: center; }
.cover-image { max-width: 100%; max-height: 100%; object-fit: contain; }
"""

# Control chars disallowed in XML 1.0 (everything below 0x20 except \t \n \r).
_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")

_CONTAINER_XML = (
    b'<?xml version="1.0" encoding="utf-8"?>\n'
    b'<container version="1.0" '
    b'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
    b"  <rootfiles>\n"
    b'    <rootfile full-path="EPUB/content.opf" '
    b'media-type="application/oebps-package+xml"/>\n'
    b"  </rootfiles>\n"
    b"</container>\n"
)

_CHAPTER_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"第\s*[零一二三四五六七八九十百千万兩两\d]+\s*[章话話回卷节節部幕]"
    r"|序章|序言|序(?:\s|$|[：:·、])|楔子|引子|终章|終章|尾声|尾聲|番外|后记|後記"
    r"|(?:chapter|ch\.?|episode|ep\.?)\s*\d+\b"
    r"|(?:prologue|epilogue)\b"
    r")",
    re.IGNORECASE,
)

_MAX_IMAGE_MEMBER_BYTES = 16 * 1024 * 1024
_IMAGE_MEMBER_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


@dataclass(frozen=True)
class EpubBuildResult:
    """Structured outcome from :meth:`EpubBuilder.create_epub`."""

    ok: bool
    written: bool = False
    output_path: Path | None = None
    embedded_images: int = 0
    missing_images: int = 0
    has_raw_markers: bool = False
    has_cover: bool = False

    @property
    def is_complete(self) -> bool:
        """True when a built EPUB embedded ≥1 illustration and left no raw markers."""
        return self.ok and self.written and self.embedded_images > 0 and not self.has_raw_markers

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True, slots=True)
class SeriesChapterSource:
    """Single chapter file reference used during on-demand series synthesis."""

    novel_id: int
    title: str
    series_index: int | None
    text_path: Path
    epub_path: Path | None = None
    has_epub: bool = False


@dataclass(frozen=True, slots=True)
class SeriesBookSpec:
    """Series metadata and ordered chapters for on-demand TXT / EPUB3 merging."""

    series_id: int
    title: str
    author_name: str | None
    source: str
    chapters: Sequence[SeriesChapterSource]


def _xml_text(text: str) -> str:
    """Strip invalid XML 1.0 control characters and escape XML entities."""
    return html.escape(_INVALID_XML_CHARS_RE.sub("", text), quote=True)


def _compress_image_bytes(raw_bytes: bytes, quality: int = 75) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(raw_bytes)) as opened:
        img: Image.Image = opened
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()


def _compress_image_file(image_path: Path, quality: int = 75) -> tuple[bytes, str, str]:
    from PIL import Image

    with Image.open(image_path) as opened:
        img: Image.Image = opened
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")

        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=quality, optimize=True)
        return buffer.getvalue(), "image/jpeg", ".jpg"


def _build_cover_xhtml() -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh" lang="zh">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        "  <title>封面</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style/nav.css" />\n'
        "</head>\n"
        "<body>\n"
        '  <div class="cover-container">\n'
        '    <img src="cover.jpg" alt="Cover" class="cover-image" />\n'
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    ).encode()


def _build_chapter_xhtml(heading: str, processed_body: str, *, author_name: str | None = None) -> bytes:
    html_body = processed_body.replace("\n", "<br />")
    author_line = f'  <p class="author">Author: {_xml_text(author_name)}</p>\n' if author_name else ""
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh" lang="zh">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        f"  <title>{_xml_text(heading)}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style/nav.css" />\n'
        "</head>\n"
        "<body>\n"
        f"  <h1>{_xml_text(heading)}</h1>\n"
        f"{author_line}"
        "  <hr />\n"
        f"  <div>{html_body}</div>\n"
        "</body>\n"
        "</html>\n"
    )
    return xhtml.encode("utf-8")


def _missing_image_note(img_id: str) -> str:
    """Visible placeholder for an image that could not be embedded."""
    return (
        '<div class="illust-container">'
        f'<div class="illust-missing">（图片缺失 {_xml_text(img_id)}）</div>'
        "</div>"
    )


class _Epub3StreamWriter:
    """Streams EPUB3 chapters and images directly to a ZIP archive with OCF headers."""

    def __init__(self, tmp_path: Path, *, identifier: str, title: str, author_name: str) -> None:
        self._tmp_path = tmp_path
        self._identifier = identifier
        self._title = title
        self._author_name = author_name
        self._zf: zipfile.ZipFile | None = None
        self._has_cover = False
        self._chapters: list[tuple[str, str, str]] = []  # (item_id, href, toc_label)
        self._image_ids: list[str] = []

    def __enter__(self) -> Self:
        self._zf = zipfile.ZipFile(self._tmp_path, "w")
        # OCF spec requires ``mimetype`` as the first, uncompressed entry.
        self._zf.writestr(
            zipfile.ZipInfo("mimetype"),
            b"application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        self._zf.writestr("META-INF/container.xml", _CONTAINER_XML, compress_type=zipfile.ZIP_DEFLATED)
        self._zf.writestr(
            "EPUB/style/nav.css",
            CSS_STYLE.encode("utf-8"),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        zf = self._zf
        self._zf = None
        if zf is None:
            return
        try:
            if exc_type is None:
                zf.writestr("EPUB/content.opf", self._build_opf(), compress_type=zipfile.ZIP_DEFLATED)
                zf.writestr("EPUB/nav.xhtml", self._build_nav(), compress_type=zipfile.ZIP_DEFLATED)
                zf.writestr("EPUB/toc.ncx", self._build_ncx(), compress_type=zipfile.ZIP_DEFLATED)
        finally:
            zf.close()

    def write_cover(self, cover_bytes: bytes) -> None:
        assert self._zf is not None
        if self._has_cover:
            return
        self._zf.writestr("EPUB/cover.jpg", cover_bytes, compress_type=zipfile.ZIP_STORED)
        self._zf.writestr("EPUB/cover_page.xhtml", _build_cover_xhtml(), compress_type=zipfile.ZIP_DEFLATED)
        self._has_cover = True

    def write_image(self, image_id: str, image_bytes: bytes) -> None:
        assert self._zf is not None
        self._zf.writestr(
            f"EPUB/images/{image_id}.jpg",
            image_bytes,
            compress_type=zipfile.ZIP_STORED,
        )
        self._image_ids.append(image_id)

    def write_chapter(self, item_id: str, href: str, toc_label: str, xhtml_bytes: bytes) -> None:
        assert self._zf is not None
        self._zf.writestr(f"EPUB/{href}", xhtml_bytes, compress_type=zipfile.ZIP_DEFLATED)
        self._chapters.append((item_id, href, toc_label))

    def _build_opf(self) -> bytes:
        modified = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest_items = [
            '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml" />',
            '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav" />',
            '    <item id="style_nav" href="style/nav.css" media-type="text/css" />',
        ]
        spine_items: list[str] = []
        cover_meta = ""
        if self._has_cover:
            cover_meta = '    <meta name="cover" content="cover-img" />\n'
            manifest_items.append(
                '    <item id="cover-img" href="cover.jpg" '
                'media-type="image/jpeg" properties="cover-image" />'
            )
            manifest_items.append(
                '    <item id="cover-page" href="cover_page.xhtml" '
                'media-type="application/xhtml+xml" properties="cover" />'
            )
            spine_items.append('    <itemref idref="cover-page" />')

        for item_id, href, _label in self._chapters:
            manifest_items.append(
                f'    <item id="{item_id}" href="{href}" media-type="application/xhtml+xml" />'
            )
            spine_items.append(f'    <itemref idref="{item_id}" />')

        for idx, img_id in enumerate(self._image_ids):
            safe_id = _XML_ID_SAFE_RE.sub("_", img_id)
            manifest_items.append(
                f'    <item id="img_{idx}_{safe_id}" href="images/{_xml_text(img_id)}.jpg" '
                'media-type="image/jpeg" />'
            )

        opf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'unique-identifier="bookid" version="3.0">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'    <dc:identifier id="bookid">{_xml_text(self._identifier)}</dc:identifier>\n'
            f"    <dc:title>{_xml_text(self._title)}</dc:title>\n"
            f"    <dc:creator>{_xml_text(self._author_name)}</dc:creator>\n"
            "    <dc:language>zh</dc:language>\n"
            f'    <meta property="dcterms:modified">{modified}</meta>\n'
            f"{cover_meta}"
            "  </metadata>\n"
            "  <manifest>\n"
            f"{chr(10).join(manifest_items)}\n"
            "  </manifest>\n"
            '  <spine toc="ncx">\n'
            f"{chr(10).join(spine_items)}\n"
            "  </spine>\n"
            "</package>\n"
        )
        return opf.encode("utf-8")

    def _build_nav(self) -> bytes:
        entries: list[str] = []
        if self._has_cover:
            entries.append('      <li><a href="cover_page.xhtml">封面</a></li>')
        for _item_id, href, label in self._chapters:
            entries.append(f'      <li><a href="{href}">{_xml_text(label)}</a></li>')
        nav = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<!DOCTYPE html>\n"
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh" lang="zh">\n'
            "<head>\n"
            '  <meta charset="utf-8" />\n'
            f"  <title>{_xml_text(self._title)}</title>\n"
            '  <link rel="stylesheet" type="text/css" href="style/nav.css" />\n'
            "</head>\n"
            "<body>\n"
            '  <nav epub:type="toc" id="toc">\n'
            "    <h1>目录</h1>\n"
            "    <ol>\n"
            f"{chr(10).join(entries)}\n"
            "    </ol>\n"
            "  </nav>\n"
            "</body>\n"
            "</html>\n"
        )
        return nav.encode("utf-8")

    def _build_ncx(self) -> bytes:
        nav_points: list[str] = []
        order = 1
        if self._has_cover:
            nav_points.append(
                f'    <navPoint id="navPoint-{order}" playOrder="{order}">\n'
                "      <navLabel><text>封面</text></navLabel>\n"
                '      <content src="cover_page.xhtml" />\n'
                "    </navPoint>"
            )
            order += 1
        for _item_id, href, label in self._chapters:
            nav_points.append(
                f'    <navPoint id="navPoint-{order}" playOrder="{order}">\n'
                f"      <navLabel><text>{_xml_text(label)}</text></navLabel>\n"
                f'      <content src="{href}" />\n'
                "    </navPoint>"
            )
            order += 1
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            "  <head>\n"
            f'    <meta name="dtb:uid" content="{_xml_text(self._identifier)}" />\n'
            '    <meta name="dtb:depth" content="1" />\n'
            '    <meta name="dtb:totalPageCount" content="0" />\n'
            '    <meta name="dtb:maxPageNumber" content="0" />\n'
            "  </head>\n"
            f"  <docTitle><text>{_xml_text(self._title)}</text></docTitle>\n"
            "  <navMap>\n"
            f"{chr(10).join(nav_points)}\n"
            "  </navMap>\n"
            "</ncx>\n"
        )
        return ncx.encode("utf-8")


class EpubBuilder:
    """Creates single-novel EPUB3 files from novel text and explicit image paths."""

    def create_epub(
        self,
        novel: NovelDraft,
        compress_quality: int = 75,
        needs_epub: bool | None = None,
        cover_path: Path | None = None,
        image_map: Mapping[str, Path] | None = None,
        allow_missing_images: bool = False,
    ) -> EpubBuildResult:
        """Build an EPUB3 archive from *novel* using explicit *cover_path* and *image_map*."""
        if needs_epub is False:
            return EpubBuildResult(ok=True, written=False)

        path_str = novel.path
        if not path_str:
            logger.error("No path provided in novel for EPUB creation")
            return EpubBuildResult(ok=False)

        novel_path = Path(path_str)
        if not novel_path.exists():
            logger.error(f"Source text file not found: {novel_path}")
            return EpubBuildResult(ok=False)

        title = novel.title or "Untitled"
        author_name = novel.author_name or str(novel.author_id or "Unknown Author")
        novel_id = str(novel.id if novel.id is not None else (novel.source_key or "0"))
        parent_dir = novel_path.parent

        try:
            content = novel_path.read_text(encoding="utf-8")
        except Exception:
            logger.exception(f"Failed to read novel text: {novel_path}")
            return EpubBuildResult(ok=False)

        if not content.strip():
            logger.warning(f"Empty content for {novel_path}, skipping EPUB.")
            return EpubBuildResult(ok=False)

        cover_bytes = self._prepare_cover(cover_path, compress_quality)
        resolved_map = image_map or {}
        processed_content, embedded_images, missing_images = self._replace_image_placeholders(
            content, resolved_map, compress_quality
        )

        output_path = formats.sibling_path(novel_path, formats.EPUB)
        expects_images = missing_images > 0 or bool(novel.images or novel.illusts)
        if not allow_missing_images and not embedded_images and expects_images:
            logger.warning(
                f"EPUB 未嵌入任何图片（缺失 {missing_images} 张），跳过写入以防覆盖已有文件: {output_path.name}"
            )
            return EpubBuildResult(
                ok=False,
                written=False,
                output_path=output_path,
                embedded_images=0,
                missing_images=missing_images,
                has_cover=cover_bytes is not None,
            )

        has_cover = cover_bytes is not None
        content_bytes = _build_chapter_xhtml(title, processed_content, author_name=author_name)

        try:
            with (
                atomic_write(output_path, root=parent_dir) as tmp_path,
                _Epub3StreamWriter(
                    tmp_path,
                    identifier=f"copixiv-{novel_id}",
                    title=title,
                    author_name=author_name,
                ) as writer,
            ):
                if cover_bytes is not None:
                    writer.write_cover(cover_bytes)
                for img_id, img_bytes in embedded_images.items():
                    writer.write_image(img_id, img_bytes)
                writer.write_chapter("content", "content.xhtml", "正文", content_bytes)
            logger.info(f"Made Epub: ({novel_id}){novel.title}")
            return EpubBuildResult(
                ok=True,
                written=True,
                output_path=output_path,
                embedded_images=len(embedded_images),
                missing_images=missing_images,
                has_raw_markers=False,
                has_cover=has_cover,
            )
        except Exception:
            logger.exception(f"Failed to write EPUB: {output_path}")
            return EpubBuildResult(ok=False)

    @staticmethod
    def _compress_image(image_path: Path, quality: int = 75) -> tuple[bytes, str, str]:
        return _compress_image_file(image_path, quality)

    @staticmethod
    def _prepare_cover(cover_path: Path | None, quality: int = 75) -> bytes | None:
        if not cover_path or not cover_path.exists():
            return None
        try:
            data, _media_type, _ext = _compress_image_file(cover_path, quality)
            return data
        except Exception:
            logger.exception(f"Failed to set cover: {cover_path}")
            return None

    @staticmethod
    def _replace_image_placeholders(
        content: str,
        image_map: Mapping[str, Path],
        quality: int = 75,
    ) -> tuple[str, dict[str, bytes], int]:
        """Replace ``[uploadedimage:id]`` / ``[pixivimage:id]`` markers with XHTML."""
        embedded: dict[str, bytes] = {}
        missing_count = 0
        escaped_content = _xml_text(content)

        def _replace(match: re.Match[str]) -> str:
            nonlocal missing_count
            img_id = match.group(2)
            if img_id in embedded:
                return (
                    '<div class="illust-container">'
                    f'<img src="images/{img_id}.jpg" alt="Image {img_id}"'
                    ' class="illust" />'
                    "</div>"
                )
            if (img_path := image_map.get(img_id)) and img_path.exists():
                try:
                    data, _media, _ext = _compress_image_file(img_path, quality)
                    embedded[img_id] = data
                    return (
                        '<div class="illust-container">'
                        f'<img src="images/{img_id}.jpg" alt="Image {img_id}"'
                        ' class="illust" />'
                        "</div>"
                    )
                except Exception:
                    logger.exception(f"Failed to process image {img_path.name}")
            missing_count += 1
            logger.warning(f"EPUB 图片缺失: [{match.group(1)}:{img_id}] 未下载成功 → 渲染为缺图占位框")
            return _missing_image_note(img_id)

        replaced = IMAGE_PLACEHOLDER_PATTERN.sub(_replace, escaped_content)
        return replaced, embedded, missing_count


def format_chapter_heading(title: str, series_index: int | None, position: int) -> str:
    """Format a chapter heading without double-prefixing existing chapter markers."""
    cleaned = (
        title or ""
    ).strip() or f"第{series_index if series_index and series_index > 0 else position}章"
    if _CHAPTER_HEADING_RE.match(cleaned):
        return cleaned
    chapter_num = series_index if series_index is not None and series_index > 0 else position
    return f"第{chapter_num}章 {cleaned}"


def _resolve_chapter_text_path(path: Path, download_root: Path | None) -> Path | None:
    if download_root is not None:
        resolved = resolve_within_root(path, download_root)
        if resolved is None:
            return None
        path = resolved
    return path if path.is_file() else None


def write_series_txt(
    spec: SeriesBookSpec,
    output_path: Path,
    *,
    download_root: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> int:
    """Synthesize a merged UTF-8 ``.txt`` file for all available chapters in *spec*."""
    resolved_root = download_root.resolve() if download_root is not None else None
    sections: list[str] = []
    included = 0

    for chapter in spec.chapters:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Series TXT build cancelled")
        txt_file = _resolve_chapter_text_path(chapter.text_path, resolved_root)
        if txt_file is None:
            logger.warning("合并 TXT 跳过缺失章节: series={} novel={}", spec.series_id, chapter.novel_id)
            continue
        try:
            body = txt_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            logger.warning("合并 TXT 读取章节失败: series={} path={}", spec.series_id, txt_file)
            continue
        if not body.strip():
            continue

        included += 1
        heading = format_chapter_heading(chapter.title, chapter.series_index, included)
        sections.append(f"{heading}\n\n{body.strip()}")

    if included == 0:
        raise FileNotFoundError(f"系列 {spec.series_id} 没有可用的本地正文文件")

    author_label = (spec.author_name or "").strip() or UNKNOWN_AUTHOR
    header = f"{spec.title or f'系列 #{spec.series_id}'}\n作者：{author_label}\n========\n\n"
    merged_text = header + "\n\n\n".join(sections) + "\n"
    write_text_atomic(output_path, merged_text, root=output_path.parent)
    return included


def _extract_epub_assets(
    epub_path: Path | None,
    *,
    want_cover: bool,
    quality: int,
) -> tuple[bytes | None, dict[str, bytes]]:
    """Extract embedded cover and body images from a chapter EPUB archive."""
    if epub_path is None or not epub_path.is_file():
        return None, {}

    cover_bytes: bytes | None = None
    images_by_id: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size <= 0 or info.file_size > _MAX_IMAGE_MEMBER_BYTES:
                    continue
                normalized = info.filename.replace("\\", "/")
                lower = normalized.lower()
                ext = Path(lower).suffix
                if ext not in _IMAGE_MEMBER_EXTS:
                    continue

                stem = Path(normalized).stem
                if want_cover and cover_bytes is None and stem.lower() == "cover":
                    raw = zf.read(info.filename)
                    cover_bytes = raw if ext in (".jpg", ".jpeg") else _compress_image_bytes(raw, quality)
                    continue

                if "/images/" in f"/{lower}":
                    raw = zf.read(info.filename)
                    images_by_id.setdefault(
                        stem,
                        raw if ext in (".jpg", ".jpeg") else _compress_image_bytes(raw, quality),
                    )
    except Exception:
        logger.debug("读取单章 EPUB 内嵌图片失败: {}", epub_path)
    return cover_bytes, images_by_id


def _render_series_chapter_content(
    content: str,
    *,
    chapter_pos: int,
    epub_images: Mapping[str, bytes],
) -> tuple[str, dict[str, bytes]]:
    """Replace chapter image placeholders with series-namespaced ``EPUB/images/...`` tags."""
    embedded: dict[str, bytes] = {}
    escaped = _xml_text(content)

    def _replace(match: re.Match[str]) -> str:
        img_id = match.group(2)
        safe_id = _XML_ID_SAFE_RE.sub("_", img_id)
        key = f"c{chapter_pos:04d}_{safe_id}"
        href = f"images/{key}.jpg"

        if key in embedded:
            return (
                '<div class="illust-container">'
                f'<img src="{href}" alt="Image {_xml_text(img_id)}" class="illust" />'
                "</div>"
            )

        if img_id in epub_images:
            embedded[key] = epub_images[img_id]
            return (
                '<div class="illust-container">'
                f'<img src="{href}" alt="Image {_xml_text(img_id)}" class="illust" />'
                "</div>"
            )

        return _missing_image_note(img_id)

    return IMAGE_PLACEHOLDER_PATTERN.sub(_replace, escaped), embedded


def write_series_epub(
    spec: SeriesBookSpec,
    output_path: Path,
    *,
    download_root: Path | None = None,
    compress_quality: int = 75,
    cancel_event: threading.Event | None = None,
) -> int:
    """Stream a multi-chapter EPUB3 archive for *spec* directly to *output_path*."""
    resolved_root = download_root.resolve() if download_root is not None else None
    book_title = (spec.title or "").strip() or f"系列 #{spec.series_id}"
    author_name = (spec.author_name or "").strip() or UNKNOWN_AUTHOR
    has_cover = False
    ch_num = 0

    with (
        atomic_write(output_path, root=output_path.parent) as tmp_path,
        _Epub3StreamWriter(
            tmp_path,
            identifier=f"copixiv-series-{spec.series_id}",
            title=book_title,
            author_name=author_name,
        ) as writer,
    ):
        for chapter in spec.chapters:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Series EPUB build cancelled")
            txt_file = _resolve_chapter_text_path(chapter.text_path, resolved_root)
            if txt_file is None:
                logger.warning("合并 EPUB 跳过缺失章节: series={} novel={}", spec.series_id, chapter.novel_id)
                continue
            try:
                body = txt_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                logger.warning("合并 EPUB 读取章节失败: series={} path={}", spec.series_id, txt_file)
                continue
            if not body.strip():
                continue

            sibling_epub = chapter.epub_path
            if sibling_epub is None:
                candidate_epub = formats.sibling_path(txt_file, formats.EPUB)
                if candidate_epub.is_file():
                    sibling_epub = candidate_epub
            elif resolved_root is not None:
                sibling_epub = resolve_within_root(sibling_epub, resolved_root)

            ch_cover, epub_imgs = _extract_epub_assets(
                sibling_epub,
                want_cover=(not has_cover),
                quality=compress_quality,
            )
            if not has_cover and ch_cover is not None:
                writer.write_cover(ch_cover)
                has_cover = True

            ch_num += 1
            processed_body, chapter_imgs = _render_series_chapter_content(
                body,
                chapter_pos=ch_num,
                epub_images=epub_imgs,
            )
            for img_key, img_bytes in chapter_imgs.items():
                writer.write_image(img_key, img_bytes)

            heading = format_chapter_heading(chapter.title, chapter.series_index, ch_num)
            item_id = f"ch_{ch_num:04d}"
            href = f"{item_id}.xhtml"
            writer.write_chapter(item_id, href, heading, _build_chapter_xhtml(heading, processed_body))

        if ch_num == 0:
            raise FileNotFoundError(f"系列 {spec.series_id} 没有可用的本地正文文件")

    return ch_num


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
