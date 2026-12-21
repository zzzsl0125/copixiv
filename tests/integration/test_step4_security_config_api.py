"""Step 4 integration tests: SSRF guard on esj.base_url, default_export_format wiring,
structured query with semicolons/source_key, typed {novel_ids, series_ids} selection endpoints,
and Entity Combobox search/create/import without PATCH Pixiv side effects.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.conftest import FakePixivClient
from tests.factories import make_local_novel, make_simple_epub, make_test_app

from copixiv.core.models import SOURCE_ESJ, SOURCE_LOCAL, SOURCE_PIXIV
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork

# ---------------------------------------------------------------------------
# 1. SSRF validation on esj.base_url (while allowing loopback proxy_url)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080",
        "http://localhost/esj",
        "https://sub.localhost",
        "http://nas.local",
        "http://metadata.internal",
        "http://10.0.0.1",
        "http://192.168.1.5",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]:9000",
        "http://[::ffff:127.0.0.1]",
        "ftp://www.esjzone.cc",
    ],
)
def test_esj_base_url_ssrf_guard_rejects_internal_targets_but_allows_loopback_proxy(
    committed_session_factory,
    tmp_path: Path,
    bad_url: str,
) -> None:
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        res = client.put("/api/sources/esj/config", json={"config": {"base_url": bad_url}})
        assert res.status_code == 400


def test_esj_base_url_allows_public_mirror_with_loopback_proxy(
    committed_session_factory,
    tmp_path: Path,
) -> None:
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        ok = client.put(
            "/api/sources/esj/config",
            json={
                "config": {
                    "base_url": "https://mirror.esjzone.example",
                    "proxy_mode": "custom",
                    "proxy_url": "http://127.0.0.1:7890",
                }
            },
        )
        assert ok.status_code == 200
        cfg = ok.json()["config"]
        assert cfg["base_url"] == "https://mirror.esjzone.example"
        assert cfg["proxy_url"] == "http://127.0.0.1:7890"


# ---------------------------------------------------------------------------
# 2. default_export_format end-to-end wiring
# ---------------------------------------------------------------------------


def test_default_export_format_wired_across_downloads_and_batch_preview(
    committed_session_factory,
    tmp_path: Path,
) -> None:
    dl_dir = tmp_path / "download" / "pixiv" / "00"
    dl_dir.mkdir(parents=True, exist_ok=True)
    txt_path = dl_dir / "Story_101.txt"
    txt_path.write_text("hello body", encoding="utf-8")
    epub_path = dl_dir / "Story_101.epub"
    epub_path.write_bytes(make_simple_epub("Story", "Author", ["hello body"]))

    now = datetime.now(UTC)
    with committed_session_factory() as s:
        author = models.Author(source=SOURCE_PIXIV, source_key="50", author_name="Author50")
        s.add(author)
        s.flush()
        s.add(
            models.Novel(
                id=101,
                source=SOURCE_PIXIV,
                source_key="77788899",
                title="Steins;Gate;Zero",
                author_id=author.author_id,
                path=str(txt_path),
                has_epub=True,
                likes=500,
                char_count=1000,
                create_time=now,
                ingested_at=now,
            )
        )
        s.commit()

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        # Default is txt
        assert client.get("/api/novels/101/download").headers["content-type"].startswith("text/plain")
        assert client.post("/api/novels/batch-export/preview", json={"novel_ids": [101]}).json() == {
            "path": "Author50/Steins;Gate;Zero_101.txt"
        }

        # Switch default_export_format -> prefer_epub
        upd = client.put("/api/system/config", json={"default_export_format": "prefer_epub"})
        assert upd.status_code == 200
        assert upd.json()["default_export_format"] == "prefer_epub"

        # Omitting format/format_mode now serves EPUB automatically!
        dl_epub = client.get("/api/novels/101/download")
        assert dl_epub.status_code == 200
        assert dl_epub.headers["content-type"] == "application/epub+zip"
        assert client.post("/api/novels/batch-export/preview", json={"novel_ids": [101]}).json() == {
            "path": "Author50/Steins;Gate;Zero_101.epub"
        }

        # Structured free-text q with ';' is NEVER split, and bare external ID hits source_key!
        semi = client.get("/api/novels", params={"q": "Steins;Gate;Zero"})
        assert semi.status_code == 200
        assert [n["id"] for n in semi.json()["novels"]] == [101]

        ext_hit = client.get("/api/novels", params={"q": "77788899"})
        assert ext_hit.status_code == 200
        assert [n["id"] for n in ext_hit.json()["novels"]] == [101]

        url_hit = client.get("/api/novels", params={"q": "https://www.pixiv.net/novel/show.php?id=77788899"})
        assert url_hit.status_code == 200
        assert [n["id"] for n in url_hit.json()["novels"]] == [101]


# ---------------------------------------------------------------------------
# 3. Typed {novel_ids, series_ids} across /ids, /sort-ids, /by-ids, /match-ids
# ---------------------------------------------------------------------------


def test_typed_selection_endpoints_handle_mixed_novels_and_folded_series(
    committed_session_factory,
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    with committed_session_factory() as s:
        a = models.Author(source=SOURCE_ESJ, source_key="uid:1", author_name="ESJAuth")
        s.add(a)
        s.flush()
        ser = models.Series(
            series_id=50,
            source=SOURCE_ESJ,
            source_key="500",
            series_name="Folded ESJ Book",
            author_id=a.author_id,
        )
        s.add(ser)
        s.flush()
        s.add_all(
            [
                models.Novel(
                    id=10,
                    source=SOURCE_PIXIV,
                    source_key="10000010",
                    title="Standalone Low",
                    likes=100,
                    char_count=1000,
                    tags=["magic"],
                    create_time=now,
                    ingested_at=now,
                ),
                models.Novel(
                    id=20,
                    source=SOURCE_PIXIV,
                    source_key="10000020",
                    title="Standalone High",
                    likes=900,
                    char_count=2000,
                    tags=["romance"],
                    create_time=now,
                    ingested_at=now,
                ),
                models.Novel(
                    id=30,
                    source=SOURCE_ESJ,
                    source_key="500:30",
                    title="Ch1",
                    author_id=a.author_id,
                    series_id=50,
                    series_index=1,
                    likes=500,
                    char_count=1500,
                    tags=["magic"],
                    create_time=now,
                    ingested_at=now,
                ),
            ]
        )
        s.commit()

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        ids_res = client.get("/api/novels/ids")
        assert ids_res.status_code == 200
        assert ids_res.json() == {"novel_ids": [10, 20], "series_ids": [50], "total": 3}

        sort_res = client.post(
            "/api/novels/sort-ids",
            json={"novel_ids": [10, 20], "series_ids": [50], "order_by": "like", "order_direction": "DESC"},
        )
        assert sort_res.status_code == 200
        items = sort_res.json()["items"]
        assert items == [
            {"kind": "novel", "id": 20},
            {"kind": "series", "id": 50},
            {"kind": "novel", "id": 10},
        ]

        # /by-ids preserves exact interleaved items ordering
        by_ids = client.post("/api/novels/by-ids", json={"items": items})
        assert by_ids.status_code == 200
        cards = by_ids.json()["novels"]
        assert [(c["is_series"], c["series_id"] if c["is_series"] else c["id"]) for c in cards] == [
            (False, 20),
            (True, 50),
            (False, 10),
        ]

        # /match-ids filters mixed selection cleanly by structured tags
        match_res = client.post(
            "/api/novels/match-ids",
            json={"novel_ids": [10, 20], "series_ids": [50], "tags": ["magic"]},
        )
        assert match_res.status_code == 200
        assert match_res.json() == {"matching_novel_ids": [10], "matching_series_ids": [50]}


# ---------------------------------------------------------------------------
# 4. Entity Combobox create/import & zero Pixiv side effects inside PATCH
# ---------------------------------------------------------------------------


def test_entity_combobox_create_import_and_patch_has_zero_pixiv_side_effects(
    committed_session_factory,
    tmp_path: Path,
) -> None:
    uow = SqlUnitOfWork(committed_session_factory)
    with uow.begin():
        uow.session.add(make_local_novel(500, title="Editable Local", author_id=None))

    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app, base_url="http://localhost") as client:
        fake = FakePixivClient()
        fake.user_detail_responses[88801] = {"user": {"id": 88801, "name": "PixivImportedAuthor"}}
        fake.series_responses[99901] = {
            "novel_series_detail": {
                "id": 99901,
                "title": "PixivImportedSeries",
                "user": {"id": 88801, "name": "PixivImportedAuthor"},
            }
        }
        app.state.client = fake

        # 1. PATCH with unknown author_id fails locally WITHOUT calling Pixiv API!
        bad_patch = client.patch("/api/novels/500", json={"author_id": 88801})
        assert bad_patch.status_code == 400
        assert fake.calls == []

        # 2. Explicit local create endpoints
        local_author = client.post("/api/novels/author", json={"author_name": "本地原创作者"})
        assert local_author.status_code == 201
        la = local_author.json()
        assert la["source"] == SOURCE_LOCAL
        assert la["author_name"] == "本地原创作者"

        local_series = client.post(
            "/api/novels/series",
            json={"series_name": "本地合集", "author_id": la["author_id"]},
        )
        assert local_series.status_code == 201
        ls = local_series.json()
        assert ls["source"] == SOURCE_LOCAL
        assert ls["series_name"] == "本地合集"

        # 3. Explicit Pixiv import endpoints + Combobox search matching source_key
        imp_author = client.post("/api/novels/author/import-pixiv", json={"pixiv_uid": 88801})
        assert imp_author.status_code == 200
        ia = imp_author.json()
        assert ia["source"] == SOURCE_PIXIV
        assert ia["source_key"] == "88801"
        assert ia["author_name"] == "PixivImportedAuthor"

        search_by_key = client.get("/api/novels/author/search", params={"q": "88801"})
        assert search_by_key.status_code == 200
        assert search_by_key.json()[0]["author_id"] == ia["author_id"]

        imp_series = client.post("/api/novels/series/import-pixiv", json={"pixiv_series_id": 99901})
        assert imp_series.status_code == 200
        iser = imp_series.json()
        assert iser["source"] == SOURCE_PIXIV
        assert iser["source_key"] == "99901"
        assert iser["series_name"] == "PixivImportedSeries"

        # 4. Now PATCH succeeds purely against local DB (no new Pixiv calls)
        call_count_before = len(fake.calls)
        ok_patch = client.patch(
            "/api/novels/500",
            json={"author_id": ia["author_id"], "series_id": iser["series_id"]},
        )
        assert ok_patch.status_code == 200
        assert ok_patch.json()["author_name"] == "PixivImportedAuthor"
        assert ok_patch.json()["series_name"] == "PixivImportedSeries"
        assert len(fake.calls) == call_count_before


def test_healthz_returns_200_ok(committed_session_factory, tmp_path: Path) -> None:
    app = make_test_app(committed_session_factory, tmp_path)
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
