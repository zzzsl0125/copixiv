"""HTTP API integration tests exercising the full FastAPI + Rust query engine stack."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from tests.factories import make_test_app, seed_novels

from copixiv.core.draft import NovelDraft
from copixiv.db.uow import SqlUnitOfWork
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.executor import TaskContext


def test_http_endpoints_rust_engine_and_live_mutations(
    committed_session_factory,
    tmp_path: Path,
):
    from copixiv.db import models

    uow = SqlUnitOfWork(committed_session_factory)
    novel1_txt = tmp_path / "download" / "0000" / "One_1.txt"
    novel1_txt.parent.mkdir(parents=True, exist_ok=True)
    novel1_txt.write_text("Novel One Body", encoding="utf-8")
    with uow.begin():
        seed_novels(
            uow,
            [
                NovelDraft(
                    id=1,
                    source_key="1",
                    title="One",
                    path=str(novel1_txt),
                    author_id=10,
                    author_name="Auth10",
                    likes=100,
                    char_count=1000,
                    tags=["tagA"],
                ),
                NovelDraft(
                    id=2,
                    source_key="2",
                    title="Two",
                    path="i/2.txt",
                    author_id=10,
                    author_name="Auth10",
                    likes=200,
                    char_count=2000,
                    tags=["tagA", "spoiler"],
                ),
                NovelDraft(
                    id=5,
                    source_key="5",
                    title="LocalFive",
                    path="i/local5.txt",
                    author_id=10,
                    author_name="Auth10",
                    likes=300,
                    char_count=3000,
                    tags=["tagA"],
                ),
                NovelDraft(
                    id=4,
                    source_key="4",
                    title="Four",
                    path="i/4.txt",
                    author_id=20,
                    author_name="Auth20",
                    likes=50,
                    char_count=500,
                    tags=["tagB"],
                ),
            ],
        )
        local_row = uow.session.get(models.Novel, 5)
        assert local_row is not None
        local_row.source = "local"

    app = make_test_app(committed_session_factory, tmp_path)

    with TestClient(app, base_url="http://localhost") as client:
        assert app.state.query_engine is not None
        assert app.state.query_engine.ready()

        # Paginated listing & count
        r = client.get("/api/novels?order_by=like&order_direction=DESC&per_page=2")
        assert r.status_code == 200
        body = r.json()
        assert [n["id"] for n in body["novels"]] == [5, 2]
        assert body["cursor"] is not None

        r_p2 = client.get(
            "/api/novels",
            params={
                "order_by": "like",
                "order_direction": "DESC",
                "per_page": 2,
                "cursor": json.dumps({"id": body["cursor"]["id"], "like": body["cursor"]["like"]}),
            },
        )
        assert r_p2.status_code == 200
        assert [n["id"] for n in r_p2.json()["novels"]] == [1, 4]

        # Count, ids, sort-ids, match-ids
        assert client.get("/api/novels/count").json()["total"] == 4
        assert client.get("/api/novels/ids").json() == {
            "novel_ids": [1, 2, 4, 5],
            "series_ids": [],
            "total": 4,
        }
        assert client.post(
            "/api/novels/sort-ids",
            json={"novel_ids": [4, 1, 5], "order_by": "id", "order_direction": "DESC"},
        ).json() == {
            "items": [
                {"kind": "novel", "id": 5},
                {"kind": "novel", "id": 4},
                {"kind": "novel", "id": 1},
            ],
            "total": 3,
        }
        assert client.post(
            "/api/novels/match-ids",
            json={"novel_ids": [1, 2, 4], "q": "One"},
        ).json() == {"matching_novel_ids": [1], "matching_series_ids": []}

        # Random pagination across full corpus yields every ID once with string hex cursors
        rand_ids: list[int] = []
        cursor_obj = None
        for _ in range(5):
            params = {"order_by": "random", "per_page": 2}
            if cursor_obj is not None:
                params["cursor"] = json.dumps(cursor_obj)
            rr = client.get("/api/novels", params=params)
            assert rr.status_code == 200
            rb = rr.json()
            rand_ids.extend(n["id"] for n in rb["novels"])
            cursor_obj = rb["cursor"]
            if cursor_obj is None:
                break
            assert isinstance(cursor_obj["seed"], str)
            assert isinstance(cursor_obj["h"], str)
        assert set(rand_ids) == {5, 1, 2, 4}
        assert len(rand_ids) == 4

        # Block tag via HTTP API -> immediate exclusion in /count, only_blocked, has_excluded
        rp = client.post(
            "/api/tag-preferences",
            json={"tag": "spoiler", "preference": "blocked", "sort_index": 0},
        )
        assert rp.status_code in (200, 201)
        assert client.get("/api/novels/blocked-ids").status_code == 405
        r_blk = client.get("/api/novels", params={"only_blocked": True}).json()
        assert [n["id"] for n in r_blk["novels"]] == [2]
        rc = client.get("/api/novels/count").json()
        assert rc["total"] == 3
        assert "excluded" not in rc
        r_search = client.get("/api/novels", params={"tags": ["spoiler"]}).json()
        assert r_search["novels"] == []
        assert r_search["has_excluded"] is True

        # Toggle system exclude_blocked_tag_novels=false -> all 4 visible immediately
        r_sys = client.put("/api/system/config", json={"exclude_blocked_tag_novels": False})
        assert r_sys.status_code == 200
        rc2 = client.get("/api/novels/count").json()
        assert rc2["total"] == 4
        r_blk2 = client.get("/api/novels", params={"only_blocked": True}).json()
        assert r_blk2["novels"] == []

        # Toggle favourite + special follow -> filtered search reflects immediately
        assert client.post("/api/novels/1/favourite").status_code == 204
        assert client.post("/api/novels/author/10/follow").status_code == 204
        rfav = client.get("/api/novels/ids", params={"view": "favourites"}).json()
        assert rfav["novel_ids"] == [1]
        assert "truncated" not in rfav
        rsf = client.get("/api/novels/ids", params={"view": "special_follow"}).json()
        assert rsf["novel_ids"] == [1, 2, 5]

        # Direct Rust-hydrated /by-ids card projection preserves order, reflects bool flags,
        # and excludes removed `caption` field across both listing and PATCH contracts.
        by_ids = client.post("/api/novels/by-ids", json={"novel_ids": [4, 1, 5, 999999]})
        assert by_ids.status_code == 200
        by_ids_body = by_ids.json()
        assert "truncated" not in by_ids_body
        by_ids_novels = by_ids_body["novels"]
        assert [n["id"] for n in by_ids_novels] == [4, 1, 5]
        assert by_ids_novels[1]["is_favourite"] is True
        assert by_ids_novels[1]["is_special_follow"] is True
        assert by_ids_novels[0]["is_favourite"] is False
        assert by_ids_novels[0]["is_special_follow"] is False
        assert all("caption" not in n for n in by_ids_novels)
        assert all("caption" not in n for n in body["novels"])

        bad_caption = client.patch("/api/novels/5", json={"caption": "nope"})
        assert bad_caption.status_code == 422

        # Legacy sync batch-download endpoints are removed; unified export runs via preview + batch-export + download
        # /batch-download matches /{novel_id} path shape (PATCH/DELETE) -> 405; /batch-download/preview -> 404
        assert client.post("/api/novels/batch-download", json={"novel_ids": [1]}).status_code == 405
        assert client.post("/api/novels/batch-download/preview", json={"novel_ids": [1]}).status_code == 404

        prev = client.post(
            "/api/novels/batch-export/preview",
            json={"novel_ids": [1, 2], "format_mode": "txt", "naming_template": "{title}_{id}"},
        )
        assert prev.status_code == 200
        assert prev.json() == {"path": "Two_2.txt"}

        exp = client.post(
            "/api/novels/batch-export",
            json={
                "novel_ids": [1],
                "zip_name": "my.top.zip",
                "format_mode": "txt",
                "naming_template": "{author_name}/{title}_{id}",
            },
        )
        assert exp.status_code == 200
        exp_body = exp.json()
        assert exp_body["matched"] == 1
        task_id = exp_body["task_id"]

        asyncio.run(
            batch_export(
                BatchExportArgs(
                    novel_ids=[1],
                    zip_name="my.top.zip",
                    format_mode="txt",
                    naming_template="{author_name}/{title}_{id}",
                ),
                TaskContext(
                    uow=uow,
                    session_factory=committed_session_factory,
                    file_storage=FileStorage(str(tmp_path / "download")),
                    exports_dir=str(app.state.config.exports_dir),
                    task_id=task_id,
                ),
            )
        )

        dl = client.get(f"/api/novels/export/{task_id}/download")
        assert dl.status_code == 200
        assert "my.top.zip" in dl.headers.get("content-disposition", "")
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            assert zf.namelist() == ["Auth10/One_1.txt"]
            assert zf.read("Auth10/One_1.txt") == b"Novel One Body"

        # PATCH returns NovelBase serialized directly from StoredNovel (no caption/source_key/path)
        patched = client.patch("/api/novels/5", json={"title": "LocalFiveEdited"})
        assert patched.status_code == 200
        patched_body = patched.json()
        assert patched_body["id"] == 5
        assert patched_body["title"] == "LocalFiveEdited"
        assert patched_body["is_special_follow"] is True
        assert "title" in patched_body["editable_fields"]
        assert "caption" not in patched_body
        assert "source_key" not in patched_body
        assert "path" not in patched_body
