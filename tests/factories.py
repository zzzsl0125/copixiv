"""Shared test builders for EPUB archives, local novel rows, and test FastAPI apps."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def make_minimal_epub(
    *,
    container_xml: bytes | None = None,
    opf_xml: bytes | None = None,
    chapters: dict[str, bytes] | None = None,
    mimetype: bytes = b"application/epub+zip",
) -> bytes:
    """Build an in-memory EPUB ZIP archive with configurable manifest/chapters."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", mimetype)
        zf.writestr(
            "META-INF/container.xml",
            container_xml
            or (
                b'<?xml version="1.0"?>'
                b'<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                b"<rootfiles>"
                b'<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                b"</rootfiles>"
                b"</container>"
            ),
        )
        zf.writestr(
            "OEBPS/content.opf",
            opf_xml
            or (
                b'<?xml version="1.0" encoding="utf-8"?>'
                b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                b"<dc:title>Test Book</dc:title>"
                b"<dc:creator>Author X</dc:creator>"
                b"</metadata>"
                b"<manifest>"
                b'<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                b'<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
                b"</manifest>"
                b'<spine><itemref idref="c2"/><itemref idref="c1"/></spine>'
                b"</package>"
            ),
        )
        for name, content in (
            chapters
            or {
                "OEBPS/ch1.xhtml": b"<html><body><p>Second in spine</p></body></html>",
                "OEBPS/ch2.xhtml": b"<html><body><p>First in spine</p></body></html>",
            }
        ).items():
            zf.writestr(name, content)
    return buf.getvalue()


def make_simple_epub(title: str, creator: str, body_text: str) -> bytes:
    """Build a single-chapter EPUB archive for upload/ingest tests."""
    opf = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{title}</dc:title><dc:creator>{creator}</dc:creator>"
        f"</metadata><manifest>"
        f'<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        f'</manifest><spine><itemref idref="c1"/></spine></package>'
    ).encode()
    return make_minimal_epub(
        opf_xml=opf,
        chapters={"OEBPS/ch1.xhtml": f"<html><body><p>{body_text}</p></body></html>".encode()},
    )


def write_epub_zip(path: Path, *, xhtml_body: str, with_image: bool) -> None:
    """Write a minimal EPUB container to *path* (for EPUB state/maintenance tests)."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("EPUB/content.xhtml", xhtml_body.encode("utf-8"))
        if with_image:
            zf.writestr("EPUB/images/1.jpg", b"\xff\xd8\xff\xe0img")


def make_local_novel(
    novel_id: int = 1,
    *,
    title: str = "Local Book",
    author_id: int | None = 1,
    path: str | None = None,
    source_key: str | None = None,
    has_epub: bool = False,
    file_missing: bool = False,
    **kwargs,
):
    """Build a ``models.Novel`` ORM row representing a locally uploaded book."""
    from copixiv.db import models

    likes = kwargs.pop("likes", kwargs.pop("like", 0))
    views = kwargs.pop("views", kwargs.pop("view", 0))
    char_count = kwargs.pop("char_count", kwargs.pop("text", 100))
    create_time = kwargs.pop("create_time", datetime.now(UTC))
    kwargs.pop("author_name", None)
    kwargs.pop("series_name", None)
    kwargs.pop("caption", None)

    return models.Novel(
        id=novel_id,
        title=title,
        author_id=author_id,
        path=path or f"./runtime/download/local/{novel_id // 10_000:04d}/{title}_{novel_id}.txt",
        likes=likes,
        views=views,
        char_count=char_count,
        create_time=create_time,
        has_epub=bool(has_epub),
        file_missing=bool(file_missing),
        tags=kwargs.pop("tags", []),
        source="local",
        source_key=source_key or f"sha_local_{abs(novel_id)}",
        **kwargs,
    )


def make_test_app(
    session_factory,
    tmp_path: Path,
    *,
    allowed_cidrs: list[str] | None = None,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
):
    """Build an isolated FastAPI app with temp download/backup/exports/log directories."""
    from copixiv.app import create_app
    from copixiv.config import AppConfig, ServerConfig

    server_kwargs: dict[str, Any] = {
        "allowed_hosts": list(allowed_hosts) if allowed_hosts is not None else ["localhost"],
    }
    if allowed_cidrs is not None:
        server_kwargs["allowed_cidrs"] = list(allowed_cidrs)
    if allowed_origins is not None:
        server_kwargs["allowed_origins"] = list(allowed_origins)

    cfg = AppConfig(
        data_dir=str(tmp_path),
        server=ServerConfig(**server_kwargs),
    )
    return create_app(
        config=cfg,
        log_dir=str(tmp_path / "logs"),
        session_factory=session_factory,
        skip_init_db=True,
        mount_spa=False,
        run_background_tasks=False,
    )


def seed_novels(uow_or_session, drafts) -> int:
    """Test-only fixture helper: pre-create explicit author/series IDs then persist drafts."""
    from dataclasses import replace

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from copixiv.core.models import SOURCE_PIXIV
    from copixiv.db import models
    from copixiv.features.novels.repo import SQLAlchemyNovelRepository
    from copixiv.features.sources.entity_resolver import EntityResolver

    session = getattr(uow_or_session, "session", uow_or_session)
    resolver = EntityResolver(session)
    max_aid: int | None = None
    max_sid: int | None = None
    for d in drafts:
        src = str(d.source or SOURCE_PIXIV)
        if d.author_id is not None:
            aid = int(d.author_id)
            akey = str(d.author_source_key or aid)
            session.execute(
                pg_insert(models.Author)
                .values(author_id=aid, source=src, source_key=akey, author_name=d.author_name)
                .on_conflict_do_nothing()
            )
            max_aid = aid if max_aid is None else max(max_aid, aid)
        if d.series_id is not None:
            sid = int(d.series_id)
            skey = str(d.series_source_key or sid)
            session.execute(
                pg_insert(models.Series)
                .values(
                    series_id=sid,
                    source=src,
                    source_key=skey,
                    series_name=d.series_name,
                    author_id=d.author_id,
                )
                .on_conflict_do_nothing()
            )
            max_sid = sid if max_sid is None else max(max_sid, sid)
    if max_aid is not None:
        resolver.sync_sequence("author", "author_id", max_aid + 1)
    if max_sid is not None:
        resolver.sync_sequence("series", "series_id", max_sid + 1)
    session.flush()
    normalized = [
        replace(d, source_key=str(d.id)) if d.source_key is None and d.id is not None else d for d in drafts
    ]
    return SQLAlchemyNovelRepository(session).persist_downloaded_novels(normalized)


ESJ_LOCKED_HTML = (
    '<html><body><div class="forum-content">'
    '<p>內文目前施工中，請輸入密碼</p><button id="btn-send-pw">送出</button>'
    "</div></body></html>"
)


def make_image_bytes(fmt: str = "PNG", color: tuple[int, int, int] = (15, 120, 220)) -> bytes:
    """Return compact 8x8 RGB image bytes in the requested Pillow format."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format=fmt)
    return buf.getvalue()


def make_esj_outline_html(
    *,
    title: str,
    author_name: str,
    genre: str = "原創",
    cover_path: str = "",
    views: str = "12.5k",
    likes: str = "1,234",
    tag_widgets: tuple[tuple[str, ...], ...] = (),
    chapters: tuple[tuple[str, str, bool], ...] = (),
) -> str:
    """Render a compact ESJZone book detail HTML fixture."""
    tags = "".join(
        "<section class='widget widget-tags'>"
        + "".join(f'<a href="/tags/{i}/">{t}</a>' for i, t in enumerate(g, 1))
        + "</section>"
        for g in tag_widgets
    )
    links = "".join(
        f'<a href="{href}"{' target="_blank"' if ext else ""}><p>{label}</p></a>'
        for href, label, ext in chapters
    )
    cover = (
        f'<div class="product-gallery"><img src="data:image/gif;base64,R0lGOD" data-src="{cover_path}"></div>'
        if cover_path
        else ""
    )
    return (
        f"<html><body><div class='row'>{cover}<div class='book-detail'>"
        f"<h2>  {title}  </h2><ul class='list-unstyled'>"
        f"<li>類型：{genre}</li><li>作者: <a href='/tags/author/'>{author_name}</a></li></ul>"
        f"<div><span id='vtimes'>{views}</span><span id='favorite'>{likes}</span></div>"
        f"</div></div>{tags}<div id='chapterList'><details open><summary>第一卷</summary>"
        f"{links}</details></div></body></html>"
    )


def make_esj_chapter_html(
    *,
    title: str,
    paragraphs: tuple[str, ...] | list[str],
    image_srcs: tuple[str, ...] | list[str] = (),
    poster_uid: str = "77",
    poster_name: str = "原創作者甲",
    published_at: str = "2026-08-15 21:05:30",
) -> str:
    """Render a compact ESJZone forum chapter HTML fixture."""
    body = "".join(f"<p>{p}</p>" for p in paragraphs) + "".join(
        f'<p><img src="{src}" /></p>' for src in image_srcs
    )
    return (
        f"<html><head><title>{title} - ESJ Zone</title></head><body><h2>{title}</h2>"
        f'<div class="single-post-meta">'
        f'<div><a href="/my/profile?uid={poster_uid}">{poster_name}</a></div>'
        f"<div>發佈時間：{published_at}</div></div>"
        f'<div class="forum-content">{body}</div></body></html>'
    )


def make_pixiv_webview(
    novel_id: int, *, title: str, author_id: int = 90001, text: str = "Pixiv 抓取正文內容"
):
    """Build a minimal WebviewNovel-compatible stub for Pixiv ingest tests."""
    from types import SimpleNamespace

    return SimpleNamespace(
        id=novel_id,
        title=title,
        user_id=author_id,
        rating={"bookmark": 25, "view": 400},
        caption="Pixiv 简介",
        series_id=None,
        series_title=None,
        series_navigation=None,
        cdate="2026-08-01T12:00:00+09:00",
        tags=["中文", "奇幻"],
        text=text,
        images=[],
        illusts=[],
        cover_url=None,
    )
