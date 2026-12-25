"""Integration tests: in-place body replacement (`PUT /api/novels/{id}/content`) and `body_locked` guards."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from tests.factories import make_simple_epub, make_test_app, seed_novels

from copixiv.core.draft import NovelDraft
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.novels.ingest.pipeline import _plan_batch, _plan_round
from copixiv.features.novels.repo import SQLAlchemyNovelRepository


def test_replace_content_and_body_locked_guards(db_session_factory, tmp_path: Path):
    app = make_test_app(db_session_factory, tmp_path)
    txt_file = tmp_path / "download" / "pixiv" / "1001" / "试读_100100.txt"
    txt_file.parent.mkdir(parents=True, exist_ok=True)
    txt_file.write_text("简短试读内容", encoding="utf-8")
    stale_epub = txt_file.with_suffix(".epub")
    stale_epub.write_bytes(make_simple_epub("旧试读", "作者A", "旧试读插图版"))

    uow = SqlUnitOfWork(db_session_factory)
    with uow.begin():
        seed_novels(
            uow,
            [
                NovelDraft(
                    id=100100,
                    source="pixiv",
                    source_key="100100",
                    title="试读作品",
                    author_id=42,
                    author_name="作者A",
                    author_source_key="42",
                    likes=100,
                    views=500,
                    char_count=len("简短试读内容"),
                    path=str(txt_file),
                    has_epub=True,
                    file_missing=False,
                    tags=["试读"],
                )
            ],
        )

    full_text = "这是本地下载的完整付费全本正文内容，字数远远超过试读版！" * 50

    with TestClient(app, base_url="http://localhost") as client:
        # 1. Replace with TXT: removes stale EPUB, updates char_count, locks body
        resp = client.put(
            "/api/novels/100100/content",
            files={"file": ("full.txt", full_text.encode("utf-8"), "text/plain")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["text"] == len(full_text)
        assert body["has_epub"] is False
        assert body["file_missing"] is False
        assert body["body_locked"] is True
        assert txt_file.read_text(encoding="utf-8") == full_text
        assert not stale_epub.exists()

        # Verify live Rust query engine reflects updated char_count and body_locked
        list_resp = client.get("/api/novels", params={"author_id": 42})
        assert list_resp.status_code == 200
        cards = list_resp.json()["novels"]
        assert len(cards) == 1
        assert cards[0]["text"] == len(full_text)
        assert cards[0]["body_locked"] is True
        assert cards[0]["has_epub"] is False

        # 2. Crawler upsert must preserve char_count/has_epub/path while still updating likes/tags/title
        with uow.begin():
            repo = SQLAlchemyNovelRepository(uow.session)
            repo.persist_downloaded_novels(
                [
                    NovelDraft(
                        id=100100,
                        source="pixiv",
                        source_key="100100",
                        title="试读作品（改名）",
                        author_id=42,
                        author_name="作者A",
                        author_source_key="42",
                        likes=250,
                        views=900,
                        char_count=10,
                        path=str(tmp_path / "pixiv" / "other.txt"),
                        has_epub=True,
                        file_missing=True,
                        tags=["新标签"],
                    )
                ],
            )
            stored = repo.get_by_id(100100)
            assert stored is not None
            assert stored.likes == 250
            assert stored.title == "试读作品（改名）"
            assert "新标签" in stored.tags
            assert stored.char_count == len(full_text)
            assert stored.has_epub is False
            assert stored.file_missing is False
            assert stored.path == str(txt_file)
            assert stored.body_locked is True

        # 3. _plan_batch(force=True) and _plan_round(ids=[100100]) must never schedule locked novel for download
        fake_info = SimpleNamespace(
            id=100100,
            title="试读作品",
            user=SimpleNamespace(id=42, name="作者A"),
            series=None,
            total_bookmarks=300,
            total_view=1000,
            text_length=10,
            create_date="2026-01-01T00:00:00+09:00",
            tags=[],
        )
        with uow.begin(read_only=True):
            existing_meta, _, download_ids, _, _ = _plan_batch([fake_info], uow, force=True)
            assert download_ids == []
            assert [d.source_key for d in existing_meta] == ["100100"]

            round_plan = _plan_round(None, ["100100"], uow, force=True)
            assert round_plan.download_keys == []

        # 4. Replace with EPUB: writes .epub and extracted .txt, sets has_epub=True
        # Also seed a failed_novel row keyed by (source, source_key) to verify cleanup.
        with uow.begin():
            uow.session.add(
                models.FailedNovel(
                    source="pixiv",
                    source_key="100100",
                    error_message="asset failed",
                    failed_times=1,
                )
            )
        epub_bytes = make_simple_epub("全本EPUB", "作者A", "全本EPUB正文内容")
        resp_epub = client.put(
            "/api/novels/100100/content",
            files={"file": ("full.epub", epub_bytes, "application/epub+zip")},
        )
        assert resp_epub.status_code == 200
        ebody = resp_epub.json()
        assert ebody["has_epub"] is True
        assert ebody["body_locked"] is True
        assert stale_epub.is_file()
        assert "全本EPUB正文内容" in txt_file.read_text(encoding="utf-8")
        with uow.begin(read_only=True):
            assert (
                uow.session.query(models.FailedNovel).filter_by(source="pixiv", source_key="100100").first()
                is None
            )

        # 5. Unlock clears body_locked
        unlock_resp = client.delete("/api/novels/100100/content-lock")
        assert unlock_resp.status_code == 200
        assert unlock_resp.json()["body_locked"] is False

        # 6. Empty file -> 400; missing novel -> 404
        empty_resp = client.put(
            "/api/novels/100100/content",
            files={"file": ("empty.txt", b"   \n  ", "text/plain")},
        )
        assert empty_resp.status_code == 400
        missing_resp = client.put(
            "/api/novels/9999999/content",
            files={"file": ("full.txt", b"hello", "text/plain")},
        )
        assert missing_resp.status_code == 404

        # 7. Replacing SOURCE_LOCAL body updates source_key fingerprint and rejects duplicates
        from copixiv.sources.local import body_fingerprint

        local_a = tmp_path / "download" / "local" / "a.txt"
        local_b = tmp_path / "download" / "local" / "b.txt"
        local_a.parent.mkdir(parents=True, exist_ok=True)
        local_a.write_text("本地书甲原始正文", encoding="utf-8")
        local_b.write_text("本地书乙原始正文", encoding="utf-8")
        with uow.begin():
            uow.session.add_all(
                [
                    models.Novel(
                        id=200101,
                        title="本地甲",
                        author_id=None,
                        path=str(local_a),
                        likes=0,
                        views=0,
                        char_count=8,
                        has_epub=False,
                        file_missing=False,
                        tags=[],
                        is_favourite=False,
                        source="local",
                        source_key=body_fingerprint("本地书甲原始正文"),
                    ),
                    models.Novel(
                        id=200102,
                        title="本地乙",
                        author_id=None,
                        path=str(local_b),
                        likes=0,
                        views=0,
                        char_count=8,
                        has_epub=False,
                        file_missing=False,
                        tags=[],
                        is_favourite=False,
                        source="local",
                        source_key=body_fingerprint("本地书乙原始正文"),
                    ),
                ]
            )

        dup_resp = client.put(
            "/api/novels/200101/content",
            files={"file": ("dup.txt", "本地书乙原始正文".encode(), "text/plain")},
        )
        assert dup_resp.status_code == 400
        assert local_a.read_text(encoding="utf-8") == "本地书甲原始正文"

        new_local_body = "本地书甲替换后的全新正文"
        ok_resp = client.put(
            "/api/novels/200101/content",
            files={"file": ("new.txt", new_local_body.encode("utf-8"), "text/plain")},
        )
        assert ok_resp.status_code == 200
        assert local_a.read_text(encoding="utf-8") == new_local_body
        with uow.begin(read_only=True):
            refreshed = uow.session.get(models.Novel, 200101)
            assert refreshed is not None
            assert refreshed.source_key == body_fingerprint(new_local_body)
