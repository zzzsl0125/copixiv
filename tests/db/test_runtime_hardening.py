"""Step 3 regression tests: HTTP manager graceful retirement, ESJ custom mirror,
Pixiv OAuth invalidation DB write-back, SourceChallengeError → 503, atomic CAS
task claiming, cooperative cancel_event, and batched series export bundle query.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from copixiv.core.exceptions import SourceChallengeError
from copixiv.core.models import SOURCE_ESJ, SOURCE_PIXIV
from copixiv.core.sources import SourceRuntimeConfig
from copixiv.db import models
from copixiv.error_handlers import register_exception_handlers
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.sources.repo import SQLAlchemySourceRepository
from copixiv.features.sources.service import SourceService
from copixiv.pixiv.account import AccountInvalidError, AccountStatus, PixivAccount, TokenInfo
from copixiv.sources.esj.parser import parse_esj_ref
from copixiv.sources.esj.plugin import EsjSourcePlugin
from copixiv.sources.http import SourceHttpManager
from copixiv.sources.registry import SourceRegistry
from copixiv.storage.orphan_cleanup import CleanupCancelledError, collect_orphan_files
from copixiv.storage.zip import ExportCancelledError, build_batch_zip_to_file
from copixiv.tasks.history_repo import SQLAlchemyTaskRepository

# ---------------------------------------------------------------------------
# 1. SourceHttpManager.borrow() in-flight graceful retirement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_manager_borrow_defers_close_until_release() -> None:
    mgr = SourceHttpManager()
    try:
        c1 = mgr.configure_source(SOURCE_ESJ, proxy_mode="direct")
        async with mgr.borrow(SOURCE_ESJ) as borrowed:
            assert borrowed is c1
            # Reconfigure while borrow is active — c1 is retired but still pinned
            c2 = mgr.configure_source(
                SOURCE_ESJ,
                proxy_mode="custom",
                proxy_url="http://127.0.0.1:7890",
            )
            assert c2 is not c1
            await mgr.aclose_retired()
            assert c1.is_closed is False

        # Once the borrower exits, c1 is closed immediately (no leak)
        assert c1.is_closed is True
        assert c2.is_closed is False

        # Same guarantee for global client & image downloader
        g1 = mgr.get_global_client()
        async with mgr.borrow_global() as g_borrowed:
            assert g_borrowed is g1
            mgr.set_global_proxy("http://127.0.0.1:7891")
            await mgr.aclose_retired()
            assert g1.is_closed is False
        assert g1.is_closed is True
    finally:
        await mgr.aclose()


# ---------------------------------------------------------------------------
# 2. ESJ custom mirror domain parsing after on_reload
# ---------------------------------------------------------------------------


def test_esj_custom_mirror_parse_ref_tracks_configured_base_url() -> None:
    mirror_url = "https://mirror.esj-custom.example"
    book_url = f"{mirror_url}/detail/987654.html"
    chapter_url = f"{mirror_url}/forum/987654/112233.html"

    # Without base_url, unknown host is rejected
    assert parse_esj_ref(book_url) is None
    assert parse_esj_ref(book_url, base_url=mirror_url) is not None

    plugin = EsjSourcePlugin()
    assert plugin.parse_ref(book_url) is None

    plugin.on_reload(
        SourceRuntimeConfig(source=SOURCE_ESJ, values={"base_url": mirror_url}),
        [],
    )
    parsed_book = plugin.parse_ref(book_url)
    assert parsed_book is not None
    assert parsed_book.kind == "book"
    assert parsed_book.series_key == "987654"

    parsed_chapter = plugin.parse_ref(chapter_url)
    assert parsed_chapter is not None
    assert parsed_chapter.kind == "chapter"
    assert parsed_chapter.series_key == "987654"
    assert parsed_chapter.chapter_key == "112233"

    # Unrelated hosts are still rejected
    assert plugin.parse_ref("https://other.example/detail/987654.html") is None


# ---------------------------------------------------------------------------
# 3. Pixiv OAuth 400/401 writes valid=False back to PostgreSQL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pixiv_oauth_400_persists_credential_invalid_in_db(committed_session_factory) -> None:
    secret_token = "dead-refresh-token-step3"
    with committed_session_factory() as s:
        repo = SQLAlchemySourceRepository(s)
        cred = repo.create_credential(
            SOURCE_PIXIV,
            name="expired-acct",
            kind="refresh_token",
            secret={"refresh_token": secret_token},
            valid=True,
        )
        cred_id = cred.id
        s.commit()

    http_manager = SourceHttpManager()
    service = SourceService(
        session_factory=committed_session_factory,
        registry=SourceRegistry([]),
        http_manager=http_manager,
    )

    def _reject_oauth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=400,
            json={"errors": {"system": {"message": "Invalid refresh token"}}},
            request=request,
        )

    transport = httpx.MockTransport(_reject_oauth)
    async with httpx.AsyncClient(transport=transport) as client:
        acc = PixivAccount(
            TokenInfo(username="expired-acct", token=secret_token),
            http_client=client,
            on_invalid=lambda token: service.mark_credential_invalid("pixiv", "refresh_token", token),
        )
        with pytest.raises(AccountInvalidError):
            await acc.authenticate()

    assert acc.status == AccountStatus.INVALID
    assert acc.token_info.valid is False

    with committed_session_factory() as s:
        reloaded = s.get(models.SourceCredential, cred_id)
        assert reloaded is not None
        assert reloaded.valid is False

    await http_manager.aclose()


# ---------------------------------------------------------------------------
# 4. Global exception handler maps SourceChallengeError -> HTTP 503
# ---------------------------------------------------------------------------


def test_source_challenge_error_maps_to_http_503() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/trigger-challenge")
    def _trigger():
        raise SourceChallengeError("Cloudflare turnstile required")

    client = TestClient(app)
    resp = client.get("/trigger-challenge")
    assert resp.status_code == 503
    assert "Cloudflare" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 5. Atomic CAS claim_next_pending vs cancel_pending
# ---------------------------------------------------------------------------


def test_task_claim_next_pending_atomic_cas_blocks_cancelled_task(db_session_factory) -> None:
    with db_session_factory() as session:
        repo = SQLAlchemyTaskRepository(session)
        t1_id = repo.add_task("first", {}, "noop")
        t2_id = repo.add_task("second", {}, "noop")
        session.flush()

        # Cancel t1 before claiming -> claim skips t1 and atomically claims t2
        assert repo.cancel_pending(t1_id) is True
        claimed = repo.claim_next_pending()
        assert claimed is not None
        claimed_id, claimed_name, claimed_func, _claimed_args, _claimed_notify = claimed
        assert claimed_id == t2_id
        assert claimed_name == "second"
        assert claimed_func == "noop"
        t2_row = session.get(models.TaskHistory, t2_id)
        assert t2_row is not None
        assert t2_row.status == "running"

        # Once claimed as running, cancel_pending MUST fail (cannot race-cancel)
        assert repo.cancel_pending(t2_id) is False
        # No further pending tasks remain
        assert repo.claim_next_pending() is None


# ---------------------------------------------------------------------------
# 6. Cooperative cancel_event for batch_export & orphan_cleanup
# ---------------------------------------------------------------------------


def test_cooperative_cancel_event_aborts_export_and_orphan_cleanup(tmp_path: Path) -> None:
    cancel_ev = threading.Event()
    cancel_ev.set()

    out_zip = tmp_path / "export.zip"
    sample_txt = tmp_path / "n1.txt"
    sample_txt.write_text("hello", encoding="utf-8")
    with pytest.raises(ExportCancelledError):
        build_batch_zip_to_file(
            [
                SimpleNamespace(
                    id=1,
                    title="Test",
                    author_name="A",
                    path=str(sample_txt),
                    has_epub=False,
                )
            ],
            out_zip,
            cancel_event=cancel_ev,
        )
    assert not out_zip.exists()
    assert not list(tmp_path.glob("*.tmp"))

    (tmp_path / "orphan.txt").write_text("stray", encoding="utf-8")
    with pytest.raises(CleanupCancelledError):
        collect_orphan_files(tmp_path, set(), 0, cancel_event=cancel_ev)


# ---------------------------------------------------------------------------
# 7. Batched get_series_book_bundles eliminates N+1 SQL queries
# ---------------------------------------------------------------------------


def test_get_series_book_bundles_uses_batched_queries_no_n_plus_1(db_session_factory) -> None:
    with db_session_factory() as session:
        now = datetime.now(UTC)
        author = models.Author(source=SOURCE_ESJ, source_key="a1", author_name="Author1")
        session.add(author)
        session.flush()

        series_ids: list[int] = []
        for s_idx in range(4):
            series = models.Series(
                source=SOURCE_ESJ,
                source_key=f"book-{s_idx}",
                series_name=f"Book {s_idx}",
                author_id=author.author_id,
            )
            session.add(series)
            session.flush()
            series_ids.append(series.series_id)
            for ch_idx in (2, 1):
                session.add(
                    models.Novel(
                        source=SOURCE_ESJ,
                        source_key=f"book-{s_idx}:ch-{ch_idx}",
                        title=f"B{s_idx} Ch{ch_idx}",
                        author_id=author.author_id,
                        series_id=series.series_id,
                        series_index=ch_idx,
                        create_time=now,
                    )
                )
        session.flush()

        executed_sql: list[str] = []

        def _on_sql(_conn, _cursor, statement, _params, _ctx, _many):
            executed_sql.append(statement)

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", _on_sql)
        try:
            repo = SQLAlchemyNovelRepository(session)
            bundles = repo.get_series_book_bundles(series_ids)
        finally:
            event.remove(engine, "before_cursor_execute", _on_sql)

        # Exactly 2 SQL queries (1 for Series+Author, 1 for Novels), regardless of 4 series!
        assert len(executed_sql) == 2
        assert set(bundles.keys()) == set(series_ids)
        for sid in series_ids:
            _series, chapters = bundles[sid]
            assert [ch.series_index for ch in chapters] == [1, 2]
