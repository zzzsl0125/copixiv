"""Layer 3 integration tests: POST /api/library/uploads HTTP contract."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.factories import make_simple_epub, make_test_app

from copixiv.db import models
from copixiv.features.library import api as library_api


def test_library_uploads_http_contract(
    db_session_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app = make_test_app(db_session_factory, tmp_path)
    epub_bytes = make_simple_epub("HTTP测试EPUB", "HTTP作者", "这是HTTP上传的EPUB正文")
    txt_bytes = "这是HTTP上传的TXT正文内容".encode()

    with db_session_factory() as session:
        session.add(
            models.Author(author_id=9001, source="esj", source_key="uid:9001", author_name="ESJ预设作者")
        )
        session.commit()

    with TestClient(app, base_url="http://localhost") as client:
        # 1. Missing files -> 400
        no_files = client.post("/api/library/uploads")
        assert no_files.status_code == 400

        # 2. Invalid author_id -> 400 (non-positive / nonexistent) / 422 (non-int)
        bad_author = client.post(
            "/api/library/uploads",
            files=[("files", ("a.txt", txt_bytes, "text/plain"))],
            data={"author_id": "0"},
        )
        assert bad_author.status_code == 400

        missing_author = client.post(
            "/api/library/uploads",
            files=[("files", ("a.txt", txt_bytes, "text/plain"))],
            data={"author_id": "999999"},
        )
        assert missing_author.status_code == 400

        non_int_author = client.post(
            "/api/library/uploads",
            files=[("files", ("a.txt", txt_bytes, "text/plain"))],
            data={"author_id": "abc"},
        )
        assert non_int_author.status_code == 422

        # 3. Mixed batch (TXT + EPUB + invalid) -> 200 with per-item statuses
        resp = client.post(
            "/api/library/uploads",
            files=[
                ("files", ("《第一本》作者：甲.txt", txt_bytes, "text/plain")),
                ("files", ("book.epub", epub_bytes, "application/epub+zip")),
                ("files", ("broken.epub", b"not-a-zip", "application/epub+zip")),
            ],
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["created"] == 2
        assert body["duplicate"] == 0
        assert body["failed"] == 1
        assert [r["status"] for r in body["results"]] == ["created", "created", "failed"]
        assert all(r["novel_id"] > 0 for r in body["results"][:2])

        # 4. Duplicate TXT with existing ESJ preset author_id -> 200 duplicate, no fake pixiv author row
        dup_resp = client.post(
            "/api/library/uploads",
            files=[("files", ("dup.txt", txt_bytes, "text/plain"))],
            data={"author_id": "9001"},
        )
        assert dup_resp.status_code == 200
        dup_body = dup_resp.json()
        assert dup_body["created"] == 0
        assert dup_body["duplicate"] == 1
        assert dup_body["results"][0]["status"] == "duplicate"
        with db_session_factory() as session:
            from sqlalchemy import select

            assert (
                session.execute(
                    select(models.Author).where(
                        models.Author.source == "pixiv",
                        models.Author.source_key == "9001",
                    )
                ).scalar_one_or_none()
                is None
            )

        # 4b. Case-insensitive local author deduplication between API create and filename upload
        created_author = client.post("/api/novels/author", json={"author_name": "M月"})
        assert created_author.status_code == 201
        created_aid = created_author.json()["author_id"]
        assert created_author.json()["source_key"] == "name:m月"

        ci_resp = client.post(
            "/api/library/uploads",
            files=[("files", ("m月 - 大小写测试.txt", "独特的大小写测试正文".encode(), "text/plain"))],
        )
        assert ci_resp.status_code == 200
        ci_nid = ci_resp.json()["results"][0]["novel_id"]
        with db_session_factory() as session:
            assert session.get(models.Novel, ci_nid).author_id == created_aid

        # 5. Batch total byte limit -> 400
        monkeypatch.setattr(library_api, "MAX_BATCH_UPLOAD_BYTES", 10)
        too_big_batch = client.post(
            "/api/library/uploads",
            files=[
                ("files", ("a.txt", b"123456", "text/plain")),
                ("files", ("b.txt", b"123456", "text/plain")),
            ],
        )
        assert too_big_batch.status_code == 400
