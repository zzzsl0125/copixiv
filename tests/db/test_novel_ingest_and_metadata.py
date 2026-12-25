"""DB tests: Pixiv novel ingest pipeline, metadata edit policy, PK isolation, and batch operations."""

from __future__ import annotations

import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from tests.factories import make_local_novel

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import MAX_RETRIES, FailedNovelRepository
from copixiv.features.novels.field_policy import editable_fields
from copixiv.features.novels.ingest import ingest
from copixiv.features.novels.repo import StoredNovel
from copixiv.features.novels.use_cases.batch_operations import batch_delete, batch_tag
from copixiv.features.novels.use_cases.delete_novel import delete_novel
from copixiv.features.novels.use_cases.sync_novel import sync_novel
from copixiv.features.novels.use_cases.update_metadata import update_novel_metadata
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.tags.repo import SQLAlchemyTagRepository
from copixiv.sources import PixivSourcePlugin, SourceRegistry
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext


def _wv(
    nid: int,
    title: str,
    author_id: int = 10,
    text: str = "这是中文正文内容",
    series_id=None,
    series_title=None,
    cdate="2026-01-02T03:04:05+09:00",
):
    return SimpleNamespace(
        id=nid,
        title=title,
        user_id=author_id,
        rating={"bookmark": 120, "view": 500},
        caption="中文简介",
        series_id=series_id,
        series_title=series_title,
        series_navigation=None,
        cdate=cdate,
        tags=["中文", "科幻"],
        text=text,
        images=[],
        illusts=[],
        cover_url=None,
    )


def _info(
    nid: int,
    title: str,
    author_id: int = 10,
    author_name: str = "Auth10",
    series=None,
    create_date="2026-01-02T03:04:05+09:00",
):
    return SimpleNamespace(
        id=nid,
        title=title,
        caption="中文简介",
        tags=[SimpleNamespace(name="中文"), SimpleNamespace(name="日常")],
        user=SimpleNamespace(id=author_id, name=author_name),
        series=series,
        total_bookmarks=200,
        total_view=1000,
        text_length=8,
        create_date=create_date,
    )


class _DummyBatch:
    def __init__(self, done: bool = False) -> None:
        self._done = done
        self.outcomes: dict[int, str] = {}

    async def await_all(self):
        return []

    def drain_outcomes(self):
        out, self.outcomes = self.outcomes, {}
        return out


class _DummyDownloader:
    def __init__(self, done: bool = False) -> None:
        self._done = done
        self.processed: list[int] = []

    def new_batch(self) -> _DummyBatch:
        return _DummyBatch(self._done)

    async def process_novel_assets(self, data, *, force: bool = False, batch=None) -> None:
        self.processed.append(data.id)
        if self._done and batch is not None:
            batch.outcomes[data.id] = "done"


@pytest.mark.asyncio
async def test_ingest_persists_updates_metadata_and_records_failures(
    committed_session_factory, fake_pixiv_client, tmp_path: Path
):
    storage, dlr = FileStorage(str(tmp_path)), _DummyDownloader()
    fake_pixiv_client.webview_responses.update({101: _wv(101, "Novel 101"), 102: None})
    fake_pixiv_client.user_detail_responses[10] = {"user": {"id": 10, "name": "AuthorTen"}}

    out = await ingest(
        source_keys=["101", "102"],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=dlr,
    )
    assert (out.new_count, out.new_titles, out.failed_ids) == (1, ["Novel 101"], [102])

    with committed_session_factory() as s:
        n101 = s.execute(
            select(models.Novel).where(models.Novel.source == "pixiv", models.Novel.source_key == "101")
        ).scalar_one()
        assert n101.id > 0
        assert dlr.processed == [n101.id]
        assert Path(n101.path).is_file()
        assert (
            s.execute(
                select(models.Author.author_name).where(
                    models.Author.source == "pixiv", models.Author.source_key == "10"
                )
            ).scalar_one()
            == "AuthorTen"
        )
        assert (
            s.execute(
                select(models.FailedNovel.source_key).where(models.FailedNovel.source == "pixiv")
            ).scalar_one()
            == "102"
        )
        n101_db_id = n101.id
        n101.has_epub = True
        s.commit()

    out2 = await ingest(
        [_info(101, "Novel 101 Updated")],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=dlr,
    )
    assert out2.new_count == 0
    with committed_session_factory() as s:
        row = s.get(models.Novel, n101_db_id)
        assert row is not None
        assert row.title == "Novel 101 Updated"
        assert row.has_epub is True


@pytest.mark.asyncio
async def test_update_novel_metadata_policy_and_unlink_semantics(
    committed_session_factory, fake_pixiv_client, tmp_path: Path
):
    assert "title" in editable_fields("local")
    assert "title" not in editable_fields("pixiv")
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.Author(author_id=77, author_name="LocalAuth", source="pixiv", source_key="77"))
        uow.session.add(
            models.Series(
                series_id=88, series_name="LocalSeries", author_id=77, source="pixiv", source_key="88"
            )
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=501,
                    title="PixivBook",
                    author_id=77,
                    path=str(tmp_path / "501.txt"),
                    source="pixiv",
                    source_key="501",
                    create_time=datetime.now(UTC),
                ),
                make_local_novel(502, title="LocalOrig", author_id=77, path=str(tmp_path / "502.txt")),
            ]
        )

    for nid, payload, msg in (
        (502, {}, "没有要更新的字段"),
        (501, {"series_index": 0}, "章节号必须是正整数"),
        (501, {"title": "CannotChange"}, "仅本地书可编辑"),
    ):
        with pytest.raises(ValidationError, match=msg):
            await update_novel_metadata(nid, payload, uow=uow)

    upd = await update_novel_metadata(
        502,
        {
            "title": "LocalRenamed",
            "author_id": 77,
            "series_id": 88,
            "series_index": 3,
            "tags": ["TagA", "TagB/TagC"],
            "create_time": "2026-10-19",
        },
        uow=uow,
    )
    assert isinstance(upd, StoredNovel)
    assert not hasattr(upd, "caption")
    assert (upd.title, upd.series_name, upd.series_index, set(upd.tags)) == (
        "LocalRenamed",
        "LocalSeries",
        3,
        {"taga", "tagb", "tagc"},
    )
    assert upd.create_time is not None
    assert upd.create_time.astimezone(UTC) == datetime(2026, 10, 19, tzinfo=UTC)

    unl = await update_novel_metadata(502, {"author_id": None, "series_id": None}, uow=uow)
    assert (unl.author_id, unl.author_name, unl.series_id, unl.series_name, unl.series_index) == (
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_batch_tag_export_delete_and_delete_oserror_resilience(
    committed_session_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage, exports_dir = FileStorage(str(tmp_path / "download")), tmp_path / "exports"
    p1, p2 = tmp_path / "download" / "b1.txt", tmp_path / "download" / "b2.txt"
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_text("body 1", encoding="utf-8")
    p2.write_text("body 2", encoding="utf-8")
    p3 = storage.save_novel_text(3001, "ToDel", "body", source="pixiv")
    now = datetime.now(UTC)

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.Author(author_id=10, author_name="Auth10", source="pixiv", source_key="10"))
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=1001,
                    title="B1",
                    author_id=10,
                    path=str(p1),
                    char_count=6,
                    create_time=now,
                    tags=["old"],
                    source="pixiv",
                    source_key="1001",
                ),
                models.Novel(
                    id=1002,
                    title="B2",
                    author_id=10,
                    path=str(p2),
                    char_count=6,
                    create_time=now,
                    tags=[],
                    source="pixiv",
                    source_key="1002",
                ),
                models.Novel(
                    id=3001,
                    title="ToDel",
                    author_id=10,
                    path=str(p3),
                    create_time=now,
                    source="pixiv",
                    source_key="3001",
                ),
            ]
        )
        uow.session.add(models.FailedNovel(source="pixiv", source_key="1001", error_message="err"))
        SQLAlchemyTagRepository(uow.session).create_alias({"source": "alias_src", "target": "alias_dst"})
        tr = models.TaskHistory(name="exp", task_func="batch_export", status="running", start_time=now)
        uow.session.add(tr)
        uow.session.flush()
        tid = tr.id

    assert batch_tag("add_tags", [1001, 1002], ["alias_src"], uow=uow) == 2
    assert batch_tag("remove_tags", [1001], ["old"], uow=uow) == 1
    with uow.begin():
        tags = uow.session.get(models.Novel, 1001).tags  # type: ignore[union-attr]
        assert "alias_dst" in tags
        assert "old" not in tags

    ctx = TaskContext(
        uow=uow,
        session_factory=committed_session_factory,
        file_storage=storage,
        exports_dir=str(exports_dir),
        task_id=tid,
    )
    res = await batch_export(BatchExportArgs(novel_ids=[1001, 1002, 999999], format_mode="txt"), ctx)
    assert "批量导出完成：共 2/3 篇" in res.summary
    with zipfile.ZipFile(exports_dir / f"batch_export_{tid}.zip") as zf:
        assert len(zf.namelist()) == 2
    with pytest.raises(ValidationError):
        await batch_export(BatchExportArgs(novel_ids=[999999]), ctx)

    assert batch_delete([1001, 1002, 999999], uow=uow, file_storage=storage) == 2
    assert not p1.exists()
    assert not p2.exists()

    # Single delete resilience against OSError after DB commit
    monkeypatch.setattr(storage, "delete_novel_files", lambda _p: (_ for _ in ()).throw(OSError("ro")))
    delete_novel(3001, uow=uow, file_storage=storage)
    with pytest.raises(NotFoundError):
        delete_novel(3001, uow=uow, file_storage=storage)


@pytest.mark.asyncio
async def test_sync_novel_series_transitions_and_redownload_skips_ledger(
    committed_session_factory, fake_pixiv_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.Author(author_id=20, author_name="KeepMe", source="pixiv", source_key="20"))
        uow.session.add(
            models.Series(series_id=300, series_name="OldS", author_id=20, source="pixiv", source_key="300")
        )
        uow.session.flush()
        uow.session.add(
            models.Novel(
                id=2001,
                title="Old",
                author_id=20,
                series_id=300,
                series_index=5,
                path=str(tmp_path / "2001.txt"),
                source="pixiv",
                source_key="2001",
                create_time=datetime.now(UTC),
            )
        )

    reg = SourceRegistry([PixivSourcePlugin(client=fake_pixiv_client)])
    # Removed from series + user_detail fetch failure preserves author_name
    fake_pixiv_client.user_detail_responses[20] = None
    fake_pixiv_client.webview_responses[2001] = _wv(2001, "NewTitle", author_id=20)
    u1 = await sync_novel(2001, uow=uow, download_dir=str(tmp_path), source_registry=reg)
    assert (u1.title, u1.author_name, u1.series_id, u1.series_index) == ("NewTitle", "KeepMe", None, None)

    # Moved into a new series resolves series_index
    fake_pixiv_client.webview_responses[2001] = _wv(
        2001, "Moved", author_id=20, series_id=601, series_title="NewS"
    )
    fake_pixiv_client.series_responses[601] = {"novels": [SimpleNamespace(id=6000), SimpleNamespace(id=2001)]}
    u2 = await sync_novel(2001, uow=uow, download_dir=str(tmp_path), source_registry=reg)
    assert u2.series_id not in (None, 300)
    assert (u2.series_name, u2.series_index) == ("NewS", 2)

    # force=True redownload must skip get_skip_keys and merge done outcomes -> has_epub=True
    monkeypatch.setattr(
        FailedNovelRepository,
        "get_skip_keys",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not call")),
    )
    fake_pixiv_client.webview_responses[4001] = _wv(
        4001, "WithImg", author_id=40, text="正文 [uploadedimage:1]"
    )
    fake_pixiv_client.user_detail_responses[40] = {"user": {"id": 40, "name": "Auth40"}}
    out = await ingest(
        novels=[_info(4001, "WithImg", author_id=40, author_name="Auth40")],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=FileStorage(str(tmp_path)),
        image_downloader=_DummyDownloader(done=True),
        force=True,
    )
    assert out.new_count == 1
    with committed_session_factory() as s:
        assert (
            s.execute(select(models.Novel.has_epub).where(models.Novel.source_key == "4001")).scalar_one()
            is True
        )


@pytest.mark.asyncio
async def test_ingest_series_index_resolution_and_failure_retry_limits(
    committed_session_factory, fake_pixiv_client, tmp_path: Path
):
    now = datetime.now(UTC)
    with committed_session_factory() as s:
        s.add(models.Author(author_id=50, author_name="Auth50", source="pixiv", source_key="50"))
        s.add_all(
            [
                models.Series(
                    series_id=500, series_name="S500", author_id=50, source="pixiv", source_key="500"
                ),
                models.Series(
                    series_id=501,
                    series_name="S501",
                    author_id=50,
                    source="pixiv",
                    source_key="501",
                    index_sync_failures=3,
                    index_sync_retired_at=now,
                ),
            ]
        )
        s.flush()
        s.add_all(
            [
                models.Novel(
                    id=5001,
                    title="S2S",
                    author_id=50,
                    source="pixiv",
                    source_key="5001",
                    create_time=now,
                ),
                models.Novel(
                    id=5002,
                    title="Idx",
                    author_id=50,
                    series_id=500,
                    series_index=1,
                    source="pixiv",
                    source_key="5002",
                    create_time=now,
                ),
                models.Novel(
                    id=5003,
                    title="Ret",
                    author_id=50,
                    series_id=501,
                    series_index=None,
                    source="pixiv",
                    source_key="5003",
                    create_time=now,
                ),
                models.Novel(
                    id=7001,
                    title="RetryOk",
                    author_id=50,
                    source="pixiv",
                    source_key="7001",
                    create_time=now,
                ),
                models.Novel(
                    id=7002,
                    title="RetryMax",
                    author_id=50,
                    source="pixiv",
                    source_key="7002",
                    create_time=now,
                ),
            ]
        )
        s.add_all(
            [
                models.FailedNovel(source="pixiv", source_key="7001", error_message="EPUB", failed_times=1),
                models.FailedNovel(
                    source="pixiv", source_key="7002", error_message="EPUB", failed_times=MAX_RETRIES
                ),
            ]
        )
        s.commit()

    fake_pixiv_client.series_responses[500] = {"novels": [SimpleNamespace(id=5002), SimpleNamespace(id=5001)]}
    fake_pixiv_client.webview_responses[7001] = _wv(7001, "RetryOk", author_id=50)
    await ingest(
        [
            _info(5001, "S2S", author_id=50, series=SimpleNamespace(id=500, title="S500")),
            _info(5002, "Idx", author_id=50, series=SimpleNamespace(id=500, title="S500")),
            _info(5003, "Ret", author_id=50, series=SimpleNamespace(id=501, title="S501")),
            _info(7001, "RetryOk", author_id=50),
            _info(7002, "RetryMax", author_id=50),
        ],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=FileStorage(str(tmp_path)),
        image_downloader=_DummyDownloader(),
    )
    assert ("novel_series", (500, True)) in fake_pixiv_client.calls
    assert ("webview_novel", 7001) in fake_pixiv_client.calls
    assert (
        "webview_novel",
        7002,
    ) not in fake_pixiv_client.calls
    with committed_session_factory() as s:
        assert (s.get(models.Novel, 5001).series_id, s.get(models.Novel, 5001).series_index) == (500, 2)  # type: ignore[union-attr]
        assert s.execute(select(models.FailedNovel.source_key)).scalars().all() == ["7002"]

    fake_pixiv_client.calls.clear()
    await ingest(
        [
            _info(5001, "S2S", author_id=50, series=SimpleNamespace(id=500, title="S500")),
            _info(5003, "Ret", author_id=50, series=SimpleNamespace(id=501, title="S501")),
        ],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=FileStorage(str(tmp_path)),
        image_downloader=_DummyDownloader(),
    )
    assert fake_pixiv_client.calls == []


@pytest.mark.asyncio
async def test_ingest_pixiv_colliding_with_esj_primary_keys_does_not_skip_or_corrupt(
    committed_session_factory, fake_pixiv_client, tmp_path: Path
):
    """Pixiv external IDs colliding with ESJ surrogate PKs allocate new IDs and leave ESJ untouched."""
    esj_aid, esj_sid, esj_nid = 90010, 90020, 90030
    esj_path = str(tmp_path / "esj" / "book_90020" / "0001_ESJ原章节_90030.txt")
    with committed_session_factory() as s:
        s.add(models.Author(author_id=esj_aid, source="esj", source_key="uid:999", author_name="ESJ原作者"))
        s.flush()
        s.add(
            models.Series(
                series_id=esj_sid,
                source="esj",
                source_key="1746021105",
                series_name="ESJ原书",
                author_id=esj_aid,
            )
        )
        s.flush()
        s.add(
            models.Novel(
                id=esj_nid,
                source="esj",
                source_key="1746021105/123",
                title="ESJ原章节",
                author_id=esj_aid,
                series_id=esj_sid,
                series_index=1,
                path=esj_path,
                likes=5000,
                views=99999,
                char_count=3210,
                tags=["esj_tag"],
                body_locked=True,
                create_time=datetime.now(UTC),
            )
        )
        s.flush()
        er = EntityResolver(s)
        for tbl, pk, nxt in (
            ("author", "author_id", esj_aid + 1),
            ("series", "series_id", esj_sid + 1),
            ("novel", "id", esj_nid + 1),
        ):
            er.sync_sequence(tbl, pk, nxt)
        s.commit()

    storage = FileStorage(str(tmp_path))
    fake_pixiv_client.webview_responses[esj_nid] = _wv(
        esj_nid,
        "Pixiv新书",
        author_id=esj_aid,
        series_id=esj_sid,
        series_title="Pixiv新系列",
        text="正文 [uploadedimage:1]",
    )
    fake_pixiv_client.user_detail_responses[esj_aid] = {"user": {"id": esj_aid, "name": "Pixiv新作者"}}
    out = await ingest(
        [
            _info(
                esj_nid,
                "Pixiv新书",
                author_id=esj_aid,
                author_name="Pixiv新作者",
                series=SimpleNamespace(id=esj_sid, title="Pixiv新系列", index=1),
            )
        ],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=_DummyDownloader(done=True),
    )
    assert (out.new_count, out.new_titles) == (1, ["Pixiv新书"])
    assert (
        "webview_novel",
        esj_nid,
    ) in fake_pixiv_client.calls

    with committed_session_factory() as s:
        en = s.get(models.Novel, esj_nid)
        assert en is not None
        assert (
            en.source,
            en.title,
            en.likes,
            en.views,
            en.char_count,
            en.tags,
            en.path,
        ) == ("esj", "ESJ原章节", 5000, 99999, 3210, ["esj_tag"], esj_path)
        assert s.get(models.Author, esj_aid).author_name == "ESJ原作者"  # type: ignore[union-attr]
        assert s.get(models.Series, esj_sid).series_name == "ESJ原书"  # type: ignore[union-attr]
        pn = s.execute(
            select(models.Novel).where(
                models.Novel.source == "pixiv", models.Novel.source_key == str(esj_nid)
            )
        ).scalar_one()
        assert pn.id != esj_nid
        assert pn.has_epub is True
        assert Path(pn.path).is_file()
        assert s.get(models.Author, pn.author_id).author_id != esj_aid  # type: ignore[union-attr]
        assert s.get(models.Series, pn.series_id).series_id != esj_sid  # type: ignore[union-attr]
        pn_id = pn.id

    # Repeat ingest deduplicates cleanly; direct source_keys bypasses ESJ body_locked=True
    fake_pixiv_client.calls.clear()
    out2 = await ingest(
        [
            _info(
                esj_nid,
                "Pixiv新书_v2",
                author_id=esj_aid,
                author_name="Pixiv新作者",
                series=SimpleNamespace(id=esj_sid, title="Pixiv新系列", index=1),
            )
        ],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=_DummyDownloader(done=True),
    )
    assert out2.new_count == 0
    assert ("webview_novel", esj_nid) not in fake_pixiv_client.calls
    with committed_session_factory() as s:
        assert s.get(models.Novel, esj_nid).title == "ESJ原章节"  # type: ignore[union-attr]
        assert s.get(models.Novel, pn_id).title == "Pixiv新书_v2"  # type: ignore[union-attr]

    fake_pixiv_client.calls.clear()
    await ingest(
        source_keys=[str(esj_nid)],
        force=True,
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=_DummyDownloader(done=True),
    )
    assert ("webview_novel", esj_nid) in fake_pixiv_client.calls
    with committed_session_factory() as s:
        assert s.get(models.Novel, esj_nid).body_locked is True  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_ingest_allocates_ids_ascending_and_preserves_second_precision_create_date(
    committed_session_factory, fake_pixiv_client, tmp_path: Path
):
    """Newest-first feed items still allocate older < newer IDs and preserve listing timestamps."""
    older = _info(8100, "Older", author_id=80, author_name="Auth80", create_date="2026-12-22T14:25:36+09:00")
    newer = _info(8200, "Newer", author_id=80, author_name="Auth80", create_date="2026-12-25T03:12:45+09:00")
    fake_pixiv_client.webview_responses[8100] = _wv(8100, "Older", author_id=80, cdate="2026-12-22")
    fake_pixiv_client.webview_responses[8200] = _wv(8200, "Newer", author_id=80, cdate="2026-12-25")
    fake_pixiv_client.user_detail_responses[80] = {"user": {"id": 80, "name": "Auth80"}}

    out = await ingest(
        [newer, older],
        session_factory=committed_session_factory,
        client=fake_pixiv_client,
        file_storage=FileStorage(str(tmp_path)),
        image_downloader=_DummyDownloader(),
    )
    assert out.new_count == 2
    with committed_session_factory() as s:
        rows = {
            r.source_key: r
            for r in s.execute(
                select(models.Novel).where(
                    models.Novel.source == "pixiv", models.Novel.source_key.in_(["8100", "8200"])
                )
            ).scalars()
        }
        assert rows["8100"].id < rows["8200"].id
        assert rows["8100"].create_time.astimezone(UTC) == datetime(2026, 12, 22, 5, 25, 36, tzinfo=UTC)
        assert rows["8200"].create_time.astimezone(UTC) == datetime(2026, 12, 24, 18, 12, 45, tzinfo=UTC)


@pytest.mark.asyncio
async def test_case_insensitive_batch_tags_removed_tags_tombstones_and_series_epub_tags(
    committed_session_factory, tmp_path: Path
):
    from copixiv.core.draft import NovelDraft
    from copixiv.core.sources import ExternalBookOutline, ExternalChapterEntry, ExternalSeries
    from copixiv.features.novels.ingest.book_persist import _update_existing_metadata_rows
    from copixiv.features.novels.ingest.book_types import _ExistingChapterRow
    from copixiv.features.novels.repo import SQLAlchemyNovelRepository
    from copixiv.features.novels.use_cases.get_series_file import build_series_download
    from copixiv.features.novels.use_cases.series_actions import update_series_metadata
    from copixiv.features.tags.resolver import TagAliasResolver
    from copixiv.storage.epub import reader as epub_reader

    now = datetime.now(UTC)
    legacy_path = tmp_path / "legacy.txt"
    ch1_path = tmp_path / "ch1.txt"
    ch2_path = tmp_path / "ch2.txt"
    legacy_path.write_text("单篇正文内容", encoding="utf-8")
    ch1_path.write_text("第一章正文内容", encoding="utf-8")
    ch2_path.write_text("第二章正文内容", encoding="utf-8")

    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(models.Author(author_id=91, author_name="TagAuth", source="pixiv", source_key="91"))
        uow.session.add(
            models.Series(
                series_id=92, series_name="TagSeries", author_id=91, source="pixiv", source_key="92"
            )
        )
        uow.session.flush()
        uow.session.add_all(
            [
                models.Novel(
                    id=9101,
                    title="LegacyCase",
                    author_id=91,
                    path=str(legacy_path),
                    likes=100,
                    views=200,
                    char_count=10,
                    create_time=now,
                    tags=["R-18", "百合"],
                    source="pixiv",
                    source_key="9101",
                ),
                models.Novel(
                    id=9102,
                    title="SeriesCh1",
                    author_id=91,
                    series_id=92,
                    series_index=1,
                    path=str(ch1_path),
                    likes=10,
                    views=20,
                    char_count=10,
                    create_time=now,
                    tags=["R-18", "日常"],
                    source="pixiv",
                    source_key="9102",
                ),
                models.Novel(
                    id=9103,
                    title="SeriesCh2",
                    author_id=91,
                    series_id=92,
                    series_index=2,
                    path=str(ch2_path),
                    likes=10,
                    views=20,
                    char_count=10,
                    create_time=now,
                    tags=["科幻"],
                    source="pixiv",
                    source_key="9103",
                ),
            ]
        )
        SQLAlchemyTagRepository(uow.session).create_alias({"source": "yuri_alias", "target": "百合"})

    # 1. Case-insensitive add_tags_to_novels never duplicates "R-18" + "r-18"
    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        assert repo.add_tags_to_novels([9101], {"r-18"}) == 0
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert row.tags == ["R-18", "百合"]

        assert repo.add_tags_to_novels([9101], {"r-18", "奇幻"}) == 1
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert row.tags == ["r-18", "奇幻", "百合"]

        # Case-insensitive remove_tags_from_novels removes "r-18" and records tombstone
        assert repo.remove_tags_from_novels([9101], {"R-18"}) == 1
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert row.tags == ["奇幻", "百合"]
        assert row.removed_tags == ["r-18"]

    # 2. Single-novel metadata edit records removed tag in removed_tags
    await update_novel_metadata(9101, {"tags": ["奇幻"]}, uow=uow)
    with uow.begin(read_only=True):
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert row.tags == ["奇幻"]
        assert set(row.removed_tags) == {"r-18", "百合"}

    # 3. Upstream sync paths do NOT resurrect tombstoned tags (including via alias), while adding new tags
    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        draft = NovelDraft(
            source="pixiv",
            source_key="9101",
            title="LegacyCase",
            likes=200,
            views=500,
            char_count=10,
            tags=["r-18", "yuri_alias", "新标签"],
        )
        repo.refresh_passive_metadata([draft])
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert row.tags == ["奇幻", "新标签"]

        repo.persist_downloaded_novels([draft])
        assert row.tags == ["奇幻", "新标签"]

        repo.apply_source_sync(draft)
        assert row.tags == ["奇幻", "新标签"]

    # 4. Manually re-adding a previously removed tag clears its tombstone
    with uow.begin():
        repo = SQLAlchemyNovelRepository(uow.session)
        assert repo.add_tags_to_novels([9101], {"r-18"}) == 1
        row = uow.session.get(models.Novel, 9101)
        assert row is not None
        assert "r-18" in row.tags
        assert "r-18" not in row.removed_tags

    # 5. Series metadata edit: keeping legacy "R-18" as "r-18" does not delete it; removing "日常" tombstones all chapters
    await update_series_metadata(92, {"tags": ["r-18", "科幻"]}, uow=uow)
    with uow.begin():
        ch1 = uow.session.get(models.Novel, 9102)
        ch2 = uow.session.get(models.Novel, 9103)
        assert ch1 is not None
        assert ch2 is not None
        assert "日常" not in ch1.tags
        assert "R-18" in ch1.tags or "r-18" in ch1.tags
        assert "日常" in ch1.removed_tags
        assert "日常" in ch2.removed_tags

        # Book outline metadata update must NOT resurrect "日常" on either chapter
        outline = ExternalBookOutline(
            series=ExternalSeries(source_key="92", title="TagSeries"),
            tags=("日常", "大纲新标签"),
            like=50,
            view=100,
            chapter_entries=(),
        )
        _update_existing_metadata_rows(
            session=uow.session,
            tag_resolver=TagAliasResolver(uow.session),
            outline=outline,
            series_id=92,
            metadata_updates=[
                (
                    ExternalChapterEntry(source_key="9102", title="SeriesCh1", series_index=1),
                    _ExistingChapterRow(id=9102, source_key="9102", path=str(ch1_path), title="SeriesCh1"),
                ),
                (
                    ExternalChapterEntry(source_key="9103", title="SeriesCh2", series_index=2),
                    _ExistingChapterRow(id=9103, source_key="9103", path=str(ch2_path), title="SeriesCh2"),
                ),
            ],
        )
        assert "日常" not in ch1.tags
        assert "大纲新标签" in ch1.tags
        assert "日常" not in ch2.tags
        assert "大纲新标签" in ch2.tags

    # 6. Series EPUB export includes folded union tags as <dc:subject>
    with uow.begin(read_only=True):
        tmp_epub, _fname, _mtype = build_series_download(
            92,
            fmt="epub",
            novel_repo=SQLAlchemyNovelRepository(uow.session),
            download_root=str(tmp_path),
        )
    try:
        parsed_epub = epub_reader.read_epub(tmp_epub.read_bytes())
        assert "科幻" in parsed_epub.tags
        assert "大纲新标签" in parsed_epub.tags
    finally:
        tmp_epub.unlink(missing_ok=True)
