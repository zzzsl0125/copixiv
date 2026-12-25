"""Layer 2 DB tests: local library ingest (TXT/EPUB), SHA-256 dedup, negative axis monotonicity, and preset author."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.factories import make_simple_epub

from copixiv.core import naming as formats
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.library.ingest import (
    STATUS_CREATED,
    STATUS_DUPLICATE,
    STATUS_FAILED,
    ingest_uploads,
)
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.system.repo import SQLAlchemySettingRepository
from copixiv.storage.file_storage import FileStorage


def test_local_ingest_utf8_gb18030_epub_and_monotonic_positive_ids(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    storage = FileStorage(str(tmp_path))
    epub_bytes = make_simple_epub("EPUB标题", "EPUB作者", "第三本书的正文内容")

    with uow.begin():
        results = ingest_uploads(
            uow.session,
            storage,
            [
                ("《第一本书》作者：甲.txt", "第一本UTF8正文\r\n第二行".encode()),
                ("第二本书.txt", "这是GB18030编码的中文小说正文内容，足够长以通过检测。".encode("gb18030")),
                ("ignored_name.epub", epub_bytes),
                ("bad.epub", b"not-a-zip"),
            ],
        )

        assert [r.status for r in results] == [
            STATUS_CREATED,
            STATUS_CREATED,
            STATUS_CREATED,
            STATUS_FAILED,
        ]
        created_ids = [r.novel_id for r in results[:3]]
        assert all(nid is not None and nid > 0 for nid in created_ids)
        # Positive IDENTITY coordinates strictly increase
        assert created_ids[0] < created_ids[1] < created_ids[2]

        n_txt = uow.session.get(models.Novel, created_ids[0])
        n_epub = uow.session.get(models.Novel, created_ids[2])
        assert n_txt is not None
        assert n_txt.source == "local"
        assert n_txt.has_epub is False
        assert n_txt.file_missing is False
        assert Path(n_txt.path).is_file()

        assert n_epub is not None
        assert n_epub.title == "EPUB标题"
        epub_author = uow.session.get(models.Author, n_epub.author_id)
        assert epub_author is not None
        assert epub_author.author_name == "EPUB作者"
        assert n_epub.has_epub is True
        assert n_epub.file_missing is False
        assert formats.sibling_path(Path(n_epub.path), formats.EPUB).is_file()


def test_local_ingest_dedup_attaches_epub_and_updates_preset_author(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    storage = FileStorage(str(tmp_path))
    body = "完全相同的规范化正文内容"

    with uow.begin():
        r1 = ingest_uploads(
            uow.session,
            storage,
            [("orig.txt", body.encode("utf-8"))],
        )
        assert r1[0].status == STATUS_CREATED
        nid = r1[0].novel_id
        assert nid is not None

    # Re-upload identical body as EPUB + existing preset_author_id=900
    epub_same_body = make_simple_epub("Orig", "Auth", body)
    with uow.begin():
        uow.session.add(
            models.Author(author_id=900, source="esj", source_key="uid:900", author_name="预设作者")
        )
        uow.session.flush()
        r2 = ingest_uploads(
            uow.session,
            storage,
            [("dup.epub", epub_same_body)],
            preset_author_id=900,
            preset_author_name="预设作者",
        )
        assert r2[0].status == STATUS_DUPLICATE
        assert r2[0].novel_id == nid
        assert r2[0].epub_attached is True

        novel = uow.session.get(models.Novel, nid)
        assert novel is not None
        assert novel.author_id == 900
        assert novel.has_epub is True
        assert novel.file_missing is False
        assert formats.sibling_path(Path(novel.path), formats.EPUB).is_file()

        author = uow.session.get(models.Author, 900)
        assert author is not None
        assert author.author_name == "预设作者"
        assert author.source == "esj"
        assert (
            uow.session.execute(
                select(models.Author).where(
                    models.Author.source == "pixiv",
                    models.Author.source_key == "900",
                )
            ).scalar_one_or_none()
            is None
        )


def test_setting_get_bool_respects_default_and_concurrent_next_local_id(
    committed_session_factory,
):
    with committed_session_factory() as session:
        repo = SQLAlchemySettingRepository(session)
        repo.set_value("k_invalid", "maybe")
        repo.set_value("k_false", "false")
        repo.set_value("k_true", "ON")
        session.commit()

    with committed_session_factory() as session:
        repo = SQLAlchemySettingRepository(session)
        assert repo.get_bool("k_invalid", default=True) is True
        assert repo.get_bool("k_invalid", default=False) is False
        assert repo.get_bool("k_false", default=True) is False
        assert repo.get_bool("k_true", default=False) is True

    # Concurrent next_novel_id calls advancing the IDENTITY sequence must return strictly distinct positive IDs
    barrier = threading.Barrier(4)

    def _allocate() -> int:
        barrier.wait(timeout=5)
        with committed_session_factory() as session:
            nid = EntityResolver(session).next_novel_id()
            session.commit()
            return nid

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: _allocate(), range(4)))
    assert all(nid > 0 for nid in ids)
    assert len(set(ids)) == 4


@pytest.mark.asyncio
async def test_epub_reconcile_does_not_downgrade_local_epub(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    from copixiv.features.novels.use_cases.epub_reconcile import reconcile_epub_status

    storage = FileStorage(str(tmp_path))
    epub_bytes = make_simple_epub("本地EPUB", "本地作者", "正文内容无images目录")

    with uow.begin():
        results = ingest_uploads(uow.session, storage, [("local.epub", epub_bytes)])
        local_id = results[0].novel_id
        assert local_id is not None

    await reconcile_epub_status(uow)

    with uow.begin():
        novel = uow.session.get(models.Novel, local_id)
        assert novel is not None
        assert novel.has_epub is True
        assert novel.file_missing is False


def test_local_ingest_rollback_discards_created_files(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    storage = FileStorage(str(tmp_path))
    created_paths: list[Path] = []

    def _run_and_fail() -> None:
        with uow.begin():
            results = ingest_uploads(
                uow.session,
                storage,
                [("rollback_book.txt", "回滚测试正文内容".encode())],
            )
            assert results[0].status == STATUS_CREATED
            novel = uow.session.get(models.Novel, results[0].novel_id)
            assert novel is not None
            created_paths.append(Path(novel.path))
            assert created_paths[0].is_file()
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _run_and_fail()

    assert not created_paths[0].exists()


@pytest.mark.asyncio
async def test_batch_export_packages_local_and_pixiv_novels(
    committed_session_factory,
    tmp_path: Path,
):
    import zipfile
    from datetime import UTC, datetime

    from copixiv.features.novels.repo import SQLAlchemyNovelRepository
    from copixiv.tasks.batch import BatchExportArgs, batch_export
    from copixiv.tasks.executor import TaskContext

    storage = FileStorage(str(tmp_path / "download"))
    exports_dir = tmp_path / "exports"
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.Author(author_id=1, author_name="A", source="pixiv", source_key="1"))
        uow.session.flush()
        p1 = storage.save_novel_text(10_000_000, "PixivOld", "old body", source="pixiv")
        p2 = storage.save_novel_text(25_000_000, "PixivNew", "new body", source="pixiv")
        p3 = storage.save_novel_text(30_000_000, "LocalLatest", "local body", source="local")

        now = datetime.now(UTC)
        uow.session.add_all(
            [
                models.Novel(
                    id=10_000_000,
                    title="PixivOld",
                    author_id=1,
                    path=str(p1),
                    likes=0,
                    views=0,
                    char_count=8,
                    create_time=now,
                    has_epub=False,
                    file_missing=False,
                    tags=[],
                    is_favourite=False,
                    source="pixiv",
                    source_key="10000000",
                ),
                models.Novel(
                    id=25_000_000,
                    title="PixivNew",
                    author_id=1,
                    path=str(p2),
                    likes=0,
                    views=0,
                    char_count=8,
                    create_time=now,
                    has_epub=False,
                    file_missing=False,
                    tags=[],
                    is_favourite=False,
                    source="pixiv",
                    source_key="25000000",
                ),
                models.Novel(
                    id=30_000_000,
                    title="LocalLatest",
                    author_id=None,
                    path=str(p3),
                    likes=0,
                    views=0,
                    char_count=10,
                    create_time=now,
                    has_epub=False,
                    file_missing=False,
                    tags=[],
                    is_favourite=False,
                    source="local",
                    source_key="abs-sort-test",
                ),
            ]
        )
        task_row = models.TaskHistory(
            name="mixed_export",
            task_func="batch_export",
            status="running",
            start_time=now,
        )
        uow.session.add(task_row)
        uow.session.flush()
        task_id = task_row.id

    with uow.begin(read_only=True):
        latest = SQLAlchemyNovelRepository(uow.session).get_latest_novel_by_ids(
            [10_000_000, 25_000_000, 30_000_000]
        )
        assert latest is not None
        assert latest.id == 30_000_000

    ctx = TaskContext(
        uow=uow,
        session_factory=committed_session_factory,
        file_storage=storage,
        exports_dir=str(exports_dir),
        task_id=task_id,
    )
    res = await batch_export(
        BatchExportArgs(novel_ids=[10_000_000, 25_000_000, 30_000_000]),
        ctx,
    )
    assert "共 3 篇" in res.summary
    zip_path = exports_dir / f"batch_export_{task_id}.zip"
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        names = "\n".join(zf.namelist())
    assert "30000000" in names
    assert "25000000" in names
    assert "10000000" in names


def test_local_ingest_custom_unknown_author_and_unchanged_duplicate_author(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    storage = FileStorage(str(tmp_path))
    with uow.begin():
        results = ingest_uploads(
            uow.session,
            storage,
            [("无作者书.txt", "自定义未知作者测试正文内容".encode())],
            default_unknown_author="佚名",
        )
        assert results[0].status == STATUS_CREATED
        novel = uow.session.get(models.Novel, results[0].novel_id)
        assert novel is not None
        assert novel.author_id is None
        assert (
            uow.session.execute(
                select(models.Author).where(models.Author.author_name == "佚名")
            ).scalar_one_or_none()
            is None
        )

        # Duplicate with the same preset author does not falsely report author_name as written
        uow.session.add(models.Author(author_id=950, source="local", source_key="name:甲", author_name="甲"))
        uow.session.flush()
        r_first = ingest_uploads(
            uow.session,
            storage,
            [("dup_auth.txt", "自定义未知作者测试正文内容".encode())],
            preset_author_id=950,
        )
        assert r_first[0].status == STATUS_DUPLICATE
        assert r_first[0].author_name == "甲"

        r_second = ingest_uploads(
            uow.session,
            storage,
            [("dup_auth2.txt", "自定义未知作者测试正文内容".encode())],
            preset_author_id=950,
        )
        assert r_second[0].status == STATUS_DUPLICATE
        assert r_second[0].author_name is None


def test_local_ingest_merges_epub_subject_tags_and_preset_tags_with_aliases(
    uow: SqlUnitOfWork,
    tmp_path: Path,
):
    from tests.factories import make_minimal_epub

    from copixiv.features.tags.repo import SQLAlchemyTagRepository

    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>带标签的EPUB</dc:title>"
        "<dc:creator>EPUB作者</dc:creator>"
        "<dc:subject>epub_src</dc:subject>"
        "<dc:subject>Original Subject</dc:subject>"
        "<dc:subject>百合</dc:subject>"
        "</metadata>"
        '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="c1"/></spine>'
        "</package>"
    ).encode()
    epub_bytes = make_minimal_epub(
        opf_xml=opf,
        chapters={"OEBPS/ch1.xhtml": "<html><body><p>这是带主题标签的正文</p></body></html>".encode()},
    )
    storage = FileStorage(str(tmp_path))

    with uow.begin():
        tag_repo = SQLAlchemyTagRepository(uow.session)
        tag_repo.create_alias({"source": "epub_src", "target": "epub_dst"})
        tag_repo.create_alias({"source": "preset_src", "target": "preset_dst"})

        results = ingest_uploads(
            uow.session,
            storage,
            [("tagged.epub", epub_bytes)],
            tags=["sci-fi sf", "preset_src", "百合"],
        )
        assert results[0].status == STATUS_CREATED
        novel = uow.session.get(models.Novel, results[0].novel_id)
        assert novel is not None
        assert novel.tags == ["epub_dst", "original subject", "preset_dst", "sci-fi sf", "百合"]
