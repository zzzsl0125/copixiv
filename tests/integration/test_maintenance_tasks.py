"""Integration tests: maintenance tasks (check_epub, fix_series_index, prune_orphan_files)."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from tests.factories import make_local_novel, make_test_app, seed_novels, write_epub_zip

from copixiv.core.draft import build_novel
from copixiv.db import models
from copixiv.db.backup import backup_database_async
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.ingest import IngestOutcome
from copixiv.features.novels.use_cases import discovery as discovery_mod
from copixiv.features.novels.use_cases.discovery import fan_out_author_fetch, fetch_author_novels
from copixiv.features.novels.use_cases.epub_reconcile import (
    _sweep,
    _SweepCancelledError,
    reconcile_epub_status,
)
from copixiv.features.series.service import run_series_repair
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.pixiv.errors import PixivApiError
from copixiv.sources import LocalSourcePlugin, PixivSourcePlugin, SourceRegistry
from copixiv.sources.esj import EsjSourcePlugin
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks import registry
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.maintenance import backup as backup_task_mod
from copixiv.tasks.maintenance.epub import check_epub
from copixiv.tasks.maintenance.files import PruneOrphanFilesArgs, prune_orphan_files
from copixiv.tasks.maintenance.series import FixSeriesIndexArgs, fix_series_index


@pytest.mark.asyncio
async def test_check_epub_covers_valid_raw_and_missing_files(uow: SqlUnitOfWork, tmp_path: Path):
    txt_noimg = tmp_path / "plain_101.txt"
    txt_noimg.write_text("纯文本无图", encoding="utf-8")
    txt_raw = tmp_path / "raw_102.txt"
    txt_raw.write_text("正文 [pixivimage:999]", encoding="utf-8")
    write_epub_zip(txt_raw.with_suffix(".epub"), xhtml_body="<p>[pixivimage:999]</p>", with_image=True)
    txt_ready = tmp_path / "ready_103.txt"
    txt_ready.write_text("正文 [uploadedimage:1]", encoding="utf-8")
    write_epub_zip(
        txt_ready.with_suffix(".epub"), xhtml_body='<p><img src="images/1.jpg"/></p>', with_image=True
    )
    local_missing = tmp_path / "local_missing_50.txt"

    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(id=101, title="P101", author_id=1, author_name="A", has_epub=False),
                build_novel(id=102, title="P102", author_id=1, author_name="A", has_epub=True),
                build_novel(id=103, title="P103", author_id=1, author_name="A", has_epub=False),
            ],
        )
        for nid, p in ((101, txt_noimg), (102, txt_raw), (103, txt_ready)):
            uow.session.get(models.Novel, nid).path = str(p)  # type: ignore[union-attr]
        uow.session.add(
            make_local_novel(
                50, title="LocalMissing", author_id=1, path=str(local_missing), source_key="sha_missing"
            )
        )
        uow.session.add_all(
            [
                models.FailedNovel(source="pixiv", source_key=str(k), error_message="err", failed_times=1)
                for k in (101, 102, 103)
            ]
        )

    await check_epub(TaskContext(uow=uow))
    with uow.begin():
        assert (
            uow.session.get(models.Novel, 101).has_epub,
            uow.session.get(models.Novel, 101).file_missing,
        ) == (False, False)  # type: ignore[union-attr]
        assert (
            uow.session.get(models.Novel, 102).has_epub,
            uow.session.get(models.Novel, 102).file_missing,
        ) == (False, False)  # type: ignore[union-attr]
        assert (
            uow.session.get(models.Novel, 103).has_epub,
            uow.session.get(models.Novel, 103).file_missing,
        ) == (True, False)  # type: ignore[union-attr]
        assert (
            uow.session.get(models.Novel, 50).has_epub,
            uow.session.get(models.Novel, 50).file_missing,
        ) == (False, True)  # type: ignore[union-attr]
        assert set(uow.session.execute(select(models.FailedNovel.source_key)).scalars()) == {"101", "102"}


@pytest.mark.asyncio
async def test_fix_series_index_args_single_multi_retirement_and_cap(uow: SqlUnitOfWork, fake_pixiv_client):
    legacy = FixSeriesIndexArgs.model_validate(
        {"max_sweep": "", "sweep_all": False, "max_series": "200", "max_orphans": "200"}
    )
    assert legacy.max_series == 200
    assert FixSeriesIndexArgs.model_validate({"max_series": ""}).max_series is None
    with pytest.raises(ValidationError):
        FixSeriesIndexArgs(max_series=0)
    with pytest.raises(ValidationError):
        FixSeriesIndexArgs(max_series=-1)
    assert registry.get_spec("fix_series_index").notify is False  # type: ignore[union-attr]

    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=1, title="Solo", author_id=1, author_name="A", series_id=10, series_name="S10"
                ),
                build_novel(
                    id=201,
                    title="M2",
                    author_id=1,
                    author_name="A",
                    series_id=20,
                    series_name="S20",
                    series_index=1,
                ),
                build_novel(
                    id=202, title="M1", author_id=1, author_name="A", series_id=20, series_name="S20"
                ),
                build_novel(
                    id=401, title="D1", author_id=1, author_name="A", series_id=40, series_name="S40"
                ),
                build_novel(
                    id=402, title="D2", author_id=1, author_name="A", series_id=40, series_name="S40"
                ),
                build_novel(id=601, title="P", author_id=1, author_name="A", series_id=60, series_name="S60"),
                build_novel(
                    id=602, title="Del", author_id=1, author_name="A", series_id=60, series_name="S60"
                ),
                build_novel(
                    id=701, title="S70-1", author_id=1, author_name="A", series_id=70, series_name="S70"
                ),
                build_novel(
                    id=702, title="S70-2", author_id=1, author_name="A", series_id=70, series_name="S70"
                ),
            ],
        )
    fake_pixiv_client.series_responses[20] = {"novels": [SimpleNamespace(id=202), SimpleNamespace(id=201)]}
    fake_pixiv_client.series_responses[60] = {"novels": [SimpleNamespace(id=601)]}
    fake_pixiv_client.series_responses[70] = {"novels": [SimpleNamespace(id=701), SimpleNamespace(id=702)]}
    fake_pixiv_client.errors[("novel_series", 40)] = PixivApiError("gone", status_code=404)

    ctx = TaskContext(uow=uow, source_registry=SourceRegistry([PixivSourcePlugin(client=fake_pixiv_client)]))
    first_summary = (await fix_series_index(FixSeriesIndexArgs(max_series=1), ctx)).summary
    assert "本轮达上限" in first_summary
    assert "单本补号 1 本" in first_summary
    await fix_series_index(FixSeriesIndexArgs(), ctx)
    with pytest.raises(RuntimeError, match="全部 1 个系列 API 请求失败"):
        await fix_series_index(FixSeriesIndexArgs(), ctx)
    with pytest.raises(RuntimeError, match="全部 1 个系列 API 请求失败"):
        await fix_series_index(FixSeriesIndexArgs(), ctx)
    with uow.begin():
        assert (
            uow.session.get(models.Novel, 1).series_index,
            uow.session.get(models.Novel, 202).series_index,
            uow.session.get(models.Novel, 201).series_index,
        ) == (1, 1, 2)  # type: ignore[union-attr]
        assert (
            uow.session.get(models.Novel, 601).series_index,
            uow.session.get(models.Novel, 602).series_index,
        ) == (1, None)  # type: ignore[union-attr]
        assert (
            uow.session.get(models.Novel, 701).series_index,
            uow.session.get(models.Novel, 702).series_index,
        ) == (1, 2)  # type: ignore[union-attr]
        s40 = uow.session.get(models.Series, 40)
        assert s40 is not None
        assert s40.index_sync_failures == 3
        assert s40.index_sync_retired_at is not None

    fake_pixiv_client.calls.clear()
    await fix_series_index(FixSeriesIndexArgs(), ctx)
    assert fake_pixiv_client.calls == []


@pytest.mark.asyncio
async def test_prune_orphan_files_protects_db_exports_fresh_and_cleans_empty_dirs(
    uow: SqlUnitOfWork, tmp_path: Path
):
    dl, exp = tmp_path / "download", tmp_path / "exports"
    pixiv_old = dl / "pixiv" / "old_series"
    pixiv_kept = dl / "pixiv" / "0000"
    esj_old = dl / "esj" / "old_empty"
    esj_fresh = dl / "esj" / "fresh_empty"
    local_dir = dl / "local"
    legacy_sub = dl / "0000" / "sub_kept"
    for d in (pixiv_old, pixiv_kept, esj_old, esj_fresh, local_dir, legacy_sub, exp):
        d.mkdir(parents=True)

    kept_db = pixiv_kept / "36.legacy_1.txt"
    kept_epub = pixiv_kept / "36.legacy_1.epub"
    local_kept = local_dir / "local_50.txt"
    orphan = pixiv_old / "orphan_100.txt"
    stale_renamed = pixiv_kept / "old_title_36.txt"
    fresh = legacy_sub / "fresh.txt"
    exp_old, exp_new = exp / "batch_export_99.zip", exp / "batch_export_100.zip"
    for p in (kept_db, kept_epub, local_kept, orphan, stale_renamed, fresh, exp_old, exp_new):
        p.write_bytes(b"x")

    old_ts = time.time() - 10 * 86400
    for p in (kept_db, kept_epub, local_kept, orphan, stale_renamed, exp_old, pixiv_old, esj_old, local_dir):
        os.utime(p, (old_ts, old_ts))

    with uow.begin():
        seed_novels(uow, [build_novel(id=36, title="Keep", author_id=1, author_name="A")])
        uow.session.get(models.Novel, 36).path = str(kept_db)  # type: ignore[union-attr]
        uow.session.add(
            make_local_novel(50, title="Local", author_id=1, path=str(local_kept), source_key="sha_kept")
        )

    reg = SourceRegistry([PixivSourcePlugin(), LocalSourcePlugin(), EsjSourcePlugin()])
    ctx = TaskContext(uow=uow, file_storage=FileStorage(str(dl)), exports_dir=str(exp), source_registry=reg)
    dry = await prune_orphan_files(PruneOrphanFilesArgs(apply=False, min_age_days=7), ctx)
    assert "空目录" in dry.summary
    assert orphan.exists()
    assert exp_old.exists()
    assert pixiv_old.is_dir()

    res = await prune_orphan_files(PruneOrphanFilesArgs(apply=True, min_age_days=7), ctx)
    assert "空目录" in res.summary
    assert not orphan.exists()
    assert not stale_renamed.exists()
    assert not exp_old.exists()
    assert not pixiv_old.exists()
    assert not esj_old.exists()
    assert kept_db.exists()
    assert kept_epub.exists()
    assert local_kept.exists()
    assert fresh.exists()
    assert exp_new.exists()
    assert (dl / "pixiv").is_dir()
    assert (dl / "esj").is_dir()
    assert esj_fresh.is_dir()
    assert local_dir.is_dir()


@pytest.mark.asyncio
async def test_fetch_author_novels_cooldown_force_and_jp_placeholder(
    uow: SqlUnitOfWork, fake_pixiv_client, tmp_path: Path
):
    now = datetime.now(UTC)
    with uow.begin():
        uow.session.add_all(
            [
                models.Author(
                    author_id=101, author_name="Fresh", last_update=now, source="pixiv", source_key="101"
                ),
                models.Author(
                    author_id=102,
                    author_name="Stale",
                    last_update=now - timedelta(days=2),
                    source="pixiv",
                    source_key="102",
                ),
                models.Author(
                    author_id=103,
                    author_name="DriftOk",
                    last_update=now - timedelta(hours=23, minutes=5),
                    source="pixiv",
                    source_key="103",
                ),
                models.Author(
                    author_id=104,
                    author_name="Cool",
                    last_update=now - timedelta(hours=22),
                    source="pixiv",
                    source_key="104",
                ),
            ]
        )
        uow.session.flush()
        EntityResolver(uow.session).sync_sequence("author", "author_id", 105)
        seed_novels(uow, [build_novel(id=1011, title="中文已有", author_id=101, author_name="Fresh")])

    storage = FileStorage(tmp_path)
    fake_pixiv_client.user_novels_responses[102] = {"novels": []}
    fake_pixiv_client.user_novels_responses[103] = {"novels": []}
    assert (
        "跳过"
        in (
            await fetch_author_novels(
                "101",
                force=False,
                uow=uow,
                client=fake_pixiv_client,
                file_storage=storage,
                image_downloader=None,
            )
        ).summary
    )
    assert (
        "跳过"
        in (
            await fetch_author_novels(
                "104",
                force=False,
                uow=uow,
                client=fake_pixiv_client,
                file_storage=storage,
                image_downloader=None,
            )
        ).summary
    )
    assert (
        "跳过"
        not in (
            await fetch_author_novels(
                "102",
                force=False,
                uow=uow,
                client=fake_pixiv_client,
                file_storage=storage,
                image_downloader=None,
            )
        ).summary
    )
    assert (
        "跳过"
        not in (
            await fetch_author_novels(
                "103",
                force=False,
                uow=uow,
                client=fake_pixiv_client,
                file_storage=storage,
                image_downloader=None,
            )
        ).summary
    )

    # force=True redownloads existing novel and fan_out deduplicates seen_authors
    fake_pixiv_client.calls.clear()
    info = SimpleNamespace(
        id=1011,
        title="中文已有",
        caption="中文",
        tags=[SimpleNamespace(name="中文")],
        user=SimpleNamespace(id=101, name="Fresh"),
        series=None,
        total_bookmarks=10,
        total_view=20,
        text_length=4,
        create_date="2026-01-01T00:00:00+09:00",
    )
    fake_pixiv_client.user_novels_responses[101] = {"novels": [info]}
    fake_pixiv_client.webview_responses[1011] = SimpleNamespace(
        id=1011,
        title="中文已有",
        user_id=101,
        rating={"bookmark": 10, "view": 20},
        caption="中文",
        series_id=None,
        series_title=None,
        series_navigation=None,
        cdate="2026-01-01T00:00:00+09:00",
        tags=["中文"],
        text="重抓正文",
        images=[],
        illusts=[],
        cover_url=None,
    )
    seen: set[str] = set()
    await fan_out_author_fetch(
        [info],
        force=True,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=None,
        child_uow_factory=lambda: SqlUnitOfWork(uow.session_factory),
        seen_authors=seen,
    )
    assert ("webview_novel", 1011) in fake_pixiv_client.calls
    assert seen == {"101"}
    fake_pixiv_client.calls.clear()
    await fan_out_author_fetch(
        [info],
        force=True,
        client=fake_pixiv_client,
        file_storage=storage,
        image_downloader=None,
        child_uow_factory=lambda: SqlUnitOfWork(uow.session_factory),
        seen_authors=seen,
    )
    assert fake_pixiv_client.calls == []

    # JP-only new author still gets placeholder row + cooldown
    fake_pixiv_client.user_novels_responses[105] = {
        "user": {"id": 105, "name": "JpOnly"},
        "novels": [
            SimpleNamespace(
                id=99001,
                title="これは日本語です",
                caption="日本語",
                tags=[],
                user=SimpleNamespace(id=105, name="JpOnly"),
            )
        ],
    }
    await fetch_author_novels(
        "105", force=False, uow=uow, client=fake_pixiv_client, file_storage=storage, image_downloader=None
    )
    assert ("user_follow_add", 105) in fake_pixiv_client.calls
    fake_pixiv_client.calls.clear()
    assert (
        "跳过"
        in (
            await fetch_author_novels(
                "105",
                force=False,
                uow=uow,
                client=fake_pixiv_client,
                file_storage=storage,
                image_downloader=None,
            )
        ).summary
    )


def test_batch_export_preview_highest_id(db_session_factory, uow: SqlUnitOfWork, tmp_path: Path):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(id=i, title=t, author_id=1, author_name="Auth")
                for i, t in ((10, "Ten"), (50, "Fifty"), (30, "Thirty"))
            ],
        )
    with TestClient(make_test_app(db_session_factory, tmp_path), base_url="http://localhost") as client:
        assert client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [10, 50, 30], "naming_template": "{title}_{id}"},
        ).json() == {"path": "Fifty_50.txt"}
        assert client.post(
            "/api/novels/batch-export/preview", json={"novel_ids": [9999], "naming_template": "{title}_{id}"}
        ).json() == {"path": None}
        assert client.post("/api/novels/batch-export/preview", json={"novel_ids": []}).json() == {
            "path": None
        }
        assert (
            client.post(
                "/api/novels/batch-export/preview", json={"novel_ids": [10], "naming_template": "{title}"}
            ).status_code
            == 400
        )


@pytest.mark.asyncio
async def test_retry_failed_chunk_batches(
    uow: SqlUnitOfWork, fake_pixiv_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with uow.begin():
        repo = FailedNovelRepository(uow.session)
        for i in range(1, 61):
            repo.record("pixiv", str(i), "timeout", title=f"N{i}")
        failed_ids = repo.all_ids()

    chunks: list[int] = []

    async def _fake(*, source_keys, force, **_kw):
        assert force is True
        chunks.append(len(source_keys))
        return IngestOutcome(new_titles=[f"N{k}" for k in source_keys])

    from copixiv.features.novels.ingest import source_actions as source_actions_mod

    monkeypatch.setattr(source_actions_mod, "ingest", _fake)
    res = await discovery_mod.retry_failed_novels(
        ids=failed_ids,
        session_factory=uow.session_factory,
        file_storage=FileStorage(str(tmp_path)),
        image_downloader=None,
        source_registry=SourceRegistry([PixivSourcePlugin(client=fake_pixiv_client)]),
    )
    assert chunks == [50, 10]
    assert "成功 60/60" in res.summary


@pytest.mark.asyncio
async def test_backup_database_async_cancel_timeout_error_and_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_url = "postgresql+psycopg2://u:SUPER_SECRET_PW@127.0.0.1:5433/db"

    class _FakeProc:
        def __init__(self, *, returncode=0, stderr=b"", hang=False, ignore_terminate=False):
            self.returncode = returncode if not hang else None
            self._stderr = stderr
            self._hang = hang
            self._ignore_terminate = ignore_terminate
            self.terminated = False
            self.killed = False
            self.waited = False
            self._stopped = asyncio.Event()

        async def communicate(self):
            if self._hang:
                await self._stopped.wait()
            return b"", self._stderr

        def terminate(self):
            self.terminated = True
            if not self._ignore_terminate:
                self.returncode = -15
                self._stopped.set()

        def kill(self):
            self.killed = True
            self.returncode = -9
            self._stopped.set()

        async def wait(self):
            await self._stopped.wait()
            self.waited = True
            return self.returncode

    # 1. Non-zero exit redacts password and cleans temp file
    async def _fail_exec(*cmd, **_kw):
        tmp_file = Path(cmd[cmd.index("--file") + 1])
        tmp_file.write_bytes(b"partial")
        return _FakeProc(returncode=1, stderr=b"bad auth for SUPER_SECRET_PW")

    monkeypatch.setattr("copixiv.db.backup.asyncio.create_subprocess_exec", _fail_exec)
    with pytest.raises(RuntimeError, match="pg_dump failed") as ei:
        await backup_database_async(secret_url, backup_dir=str(tmp_path))
    assert "SUPER_SECRET_PW" not in str(ei.value)
    assert list(tmp_path.glob("*.tmp")) == []

    # 2. Cancellation terminates, escalates to kill when SIGTERM ignored, cleans temp file
    cancel_proc = _FakeProc(hang=True, ignore_terminate=True)
    started = asyncio.Event()

    async def _hang_exec(*cmd, **_kw):
        tmp_file = Path(cmd[cmd.index("--file") + 1])
        tmp_file.write_bytes(b"partial")
        started.set()
        return cancel_proc

    monkeypatch.setattr("copixiv.db.backup.asyncio.create_subprocess_exec", _hang_exec)
    task = asyncio.create_task(backup_database_async(secret_url, backup_dir=str(tmp_path)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_proc.terminated is True
    assert cancel_proc.killed is True
    assert cancel_proc.waited is True
    assert list(tmp_path.glob("*.tmp")) == []

    # 3. Timeout terminates and raises sanitized RuntimeError
    timeout_proc = _FakeProc(hang=True)

    async def _timeout_exec(*cmd, **_kw):
        tmp_file = Path(cmd[cmd.index("--file") + 1])
        tmp_file.write_bytes(b"partial")
        return timeout_proc

    monkeypatch.setattr("copixiv.db.backup.asyncio.create_subprocess_exec", _timeout_exec)
    with pytest.raises(RuntimeError, match="timed out") as ti:
        await backup_database_async(secret_url, backup_dir=str(tmp_path), timeout=0.05)
    assert "SUPER_SECRET_PW" not in str(ti.value)
    assert timeout_proc.terminated is True
    assert list(tmp_path.glob("*.tmp")) == []

    # 4. Success atomically replaces final dump file
    async def _ok_exec(*cmd, **_kw):
        tmp_file = Path(cmd[cmd.index("--file") + 1])
        tmp_file.write_bytes(b"PGDMP-ok")
        return _FakeProc(returncode=0)

    monkeypatch.setattr("copixiv.db.backup.asyncio.create_subprocess_exec", _ok_exec)
    dest = Path(await backup_database_async(secret_url, backup_dir=str(tmp_path)))
    assert dest.read_bytes() == b"PGDMP-ok"
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_backup_database_task_reports_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dest = tmp_path / "2026-W52.dump"
    dest.write_bytes(b"dump-bytes")
    events: list[str] = []

    async def _fake_dump(url: str, backup_dir: str | None = None, *, timeout: float | None = None) -> str:
        assert timeout is None
        assert backup_dir == str(tmp_path)
        assert url == "postgresql+psycopg2://u:p@localhost/db"
        events.append("dump")
        return str(dest)

    def _fake_cleanup(keep_count: int, backup_dir: str | None = None) -> list[str]:
        assert keep_count == 4
        assert backup_dir == str(tmp_path)
        events.append("cleanup")
        return []

    monkeypatch.setattr(backup_task_mod, "backup_database_async", _fake_dump)
    monkeypatch.setattr(backup_task_mod, "cleanup_old_backups", _fake_cleanup)
    monkeypatch.setattr(
        backup_task_mod,
        "_database_url",
        lambda _ctx: "postgresql+psycopg2://u:p@localhost/db",
    )

    class _ProgressCtx(TaskContext):
        async def report_progress(self, progress) -> None:
            events.append(f"progress:{progress}")

    res = await backup_task_mod.backup_database(
        backup_task_mod.BackupDatabaseArgs(keep_count=4),
        _ProgressCtx(backup_dir=str(tmp_path)),
    )
    assert "数据库备份完成" in res.summary
    assert events[0].startswith("progress:")
    assert events[1] == "dump"
    assert events[2].startswith("progress:")
    assert events[3] == "cleanup"


@pytest.mark.asyncio
async def test_check_epub_cancellation_and_progress(uow: SqlUnitOfWork):
    # Pre-set cancel_event inside _sweep
    ev = threading.Event()
    ev.set()
    with pytest.raises(_SweepCancelledError):
        _sweep([(1, None, False, False)], cancel_event=ev)

    # Cancel event tripping mid-sweep (row 256)
    class _TripAfterEvent:
        def __init__(self):
            self.checks = 0

        def is_set(self) -> bool:
            self.checks += 1
            return self.checks >= 2

    rows = [(i, None, False, False) for i in range(1, 260)]
    with pytest.raises(_SweepCancelledError):
        _sweep(rows, cancel_event=_TripAfterEvent())  # type: ignore[arg-type]

    # Seed one novel so reconcile_epub_status executes a sweep chunk
    with uow.begin():
        seed_novels(uow, [build_novel(id=501, title="P501", author_id=1, author_name="A")])

    with pytest.raises(asyncio.CancelledError):
        await reconcile_epub_status(uow, cancel_event=ev)

    progress: list[str] = []

    async def _on_progress(msg: str) -> None:
        progress.append(msg)

    await reconcile_epub_status(uow, on_progress=_on_progress)
    assert any("EPUB 状态检查：已核对 1 本" in p for p in progress)


@pytest.mark.asyncio
async def test_fix_series_index_all_failed_and_progress(uow: SqlUnitOfWork, fake_pixiv_client):
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=801, title="M1", author_id=1, author_name="A", series_id=80, series_name="S80"
                ),
                build_novel(
                    id=802, title="M2", author_id=1, author_name="A", series_id=80, series_name="S80"
                ),
            ],
        )
    fake_pixiv_client.errors[("novel_series", 80)] = PixivApiError("down", status_code=500)

    progress: list[str] = []

    async def _on_progress(msg: str) -> None:
        progress.append(msg)

    with pytest.raises(RuntimeError, match="全部 1 个系列 API 请求失败"):
        await run_series_repair(uow=uow, client=fake_pixiv_client, on_progress=_on_progress)
    assert progress == ["系列章节号修复：正在检查第 1/1 个系列…"]

    # With a single-book repair succeeding alongside a failing multi-book series, return warning summary.
    with uow.begin():
        seed_novels(
            uow,
            [
                build_novel(
                    id=811, title="Solo", author_id=1, author_name="A", series_id=81, series_name="S81"
                ),
            ],
        )
    res = await run_series_repair(uow=uow, client=fake_pixiv_client)
    assert "单本系列补号 1 本" in res.summary
    assert "1 个多本系列 API 请求全部失败" in res.summary


@pytest.mark.asyncio
async def test_prune_orphan_files_respects_export_retention_hours(uow: SqlUnitOfWork, tmp_path: Path):
    dl, exp = tmp_path / "download", tmp_path / "exports"
    dl.mkdir(parents=True)
    exp.mkdir(parents=True)

    recent_zip = exp / "batch_export_recent.zip"
    expired_zip = exp / "batch_export_expired.zip"
    recent_zip.write_bytes(b"recent")
    expired_zip.write_bytes(b"expired")

    now = time.time()
    os.utime(recent_zip, (now - 3600, now - 3600))  # 1 hour old
    os.utime(expired_zip, (now - 50 * 3600, now - 50 * 3600))  # 50 hours old

    with uow.begin():
        uow.session.merge(models.Setting(key="export_retention_hours", value="48"))

    reg = SourceRegistry([PixivSourcePlugin(), LocalSourcePlugin(), EsjSourcePlugin()])
    ctx = TaskContext(uow=uow, file_storage=FileStorage(str(dl)), exports_dir=str(exp), source_registry=reg)
    await prune_orphan_files(PruneOrphanFilesArgs(apply=True, min_age_days=0), ctx)

    assert recent_zip.exists()
    assert not expired_zip.exists()
