"""Layer 2 DB tests: Alembic 0008 -> 0009 v3 schema migration and scripts/migrate_to_v3.py E2E."""

from __future__ import annotations

import importlib.util
import os
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from copixiv.db.models import Base

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _isolated_schema_url(base_url, schema: str) -> str:
    return base_url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
        hide_password=False
    )


def _alembic_config_for_url(db_url: str) -> Config:
    cfg = Config(str(_PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    return cfg


def _load_migrate_script():
    script_path = _PROJECT_ROOT / "scripts" / "migrate_to_v3.py"
    spec = importlib.util.spec_from_file_location("migrate_to_v3_mod", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_0009_v3_schema_upgrade_data_integrity_and_roundtrip(pg_test_engine):
    schema = "_test_mig_0009_integrity"
    with pg_test_engine.begin() as admin_conn:
        admin_conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin_conn.execute(text(f"CREATE SCHEMA {schema}"))

    isolated_url = _isolated_schema_url(pg_test_engine.url, schema)
    isolated_engine = create_engine(isolated_url)
    alembic_cfg = _alembic_config_for_url(isolated_url)
    try:
        command.upgrade(alembic_cfg, "0008_scheduled_task_notify")

        t_old = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
        t_new = datetime(2024, 1, 3, 0, 0, tzinfo=UTC)
        t_sib = datetime(2025, 5, 10, 12, 0, tzinfo=UTC)
        t_ret = datetime(2026, 2, 1, 8, 30, tzinfo=UTC)

        with isolated_engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO author (author_id, author_name, source, source_key) VALUES
                        (100, 'PixivAuth', 'pixiv', '100'),
                        (-1, 'ExtOld', 'esj', 'u1'),
                        (-2, 'ExtNew', 'esj', 'u2')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO series (series_id, series_name, author_id, source, source_key) VALUES
                        (200, 'PixivSeries', 100, 'pixiv', '200'),
                        (-1, 'ExtSeriesOld', -1, 'esj', 's1'),
                        (-2, 'ExtSeriesNew', -2, 'esj', 's2')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO novel (
                        id, title, caption, author_id, author_name, series_id, series_name,
                        series_index, path, "like", view, text, create_time, has_epub,
                        tags, is_favourite, source, source_key
                    ) VALUES
                        (100, 'P_Old', 'cap', 100, 'PixivAuth', 200, 'PixivSeries', 1, 'p/100.txt', 11, 110, 1100, :t_old, 0, ARRAY['a'], false, 'pixiv', '100'),
                        (150, 'P_Mid', 'cap', 100, 'PixivAuth', NULL, NULL, NULL, 'p/150.txt', 15, 150, 1500, NULL, 1, ARRAY['a'], false, 'pixiv', '150'),
                        (200, 'P_New', 'cap', 100, 'PixivAuth', 200, 'PixivSeries', 2, 'p/200.txt', 22, 220, 2200, :t_new, 2, ARRAY['b'], true, 'pixiv', '200'),
                        (210, 'P_SibNull', NULL, 100, 'PixivAuth', 200, 'PixivSeries', 3, 'p/210.txt', 23, 230, 2300, NULL, 3, ARRAY[]::text[], false, 'pixiv', '210'),
                        (220, 'P_Missing', NULL, NULL, 'Alice', NULL, NULL, NULL, 'p/220.txt', 5, 50, 500, :t_sib, 4, ARRAY[]::text[], false, 'pixiv', '220'),
                        (230, 'P_OrphanCase', NULL, NULL, 'alice', NULL, NULL, NULL, 'p/230.txt', 6, 60, 600, :t_sib, 3, ARRAY[]::text[], false, 'pixiv', '230'),
                        (240, 'P_Unknown', NULL, NULL, '未知作者', NULL, NULL, NULL, 'p/240.txt', 7, 70, 700, :t_sib, 3, ARRAY[]::text[], false, 'pixiv', '240'),
                        (250, 'P_Blank', NULL, NULL, '   ', NULL, NULL, NULL, 'p/250.txt', 8, 80, 800, :t_sib, 3, ARRAY[]::text[], false, 'pixiv', '250'),
                        (-1, 'L_Old', NULL, -1, 'ExtOld', -1, 'ExtSeriesOld', 1, 'local/old.txt', 1, 10, 100, NULL, 2, ARRAY[]::text[], false, 'local', 'sha_old'),
                        (-2, 'L_New', NULL, -2, 'ExtNew', -2, 'ExtSeriesNew', 1, 'local/new.txt', 2, 20, 200, NULL, 3, ARRAY[]::text[], false, 'local', 'sha_new')
                    """
                ),
                {"t_old": t_old, "t_new": t_new, "t_sib": t_sib},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO series_dead_letter (series_id, consecutive_failures, last_error, retired_at) VALUES
                        (200, 2, 'timeout', NULL),
                        (-1, 3, '404', :t_ret),
                        (999999, 5, 'orphan', :t_ret)
                    """
                ),
                {"t_ret": t_ret},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO failed_novel (source, source_key, novel_id, error_message, failed_times)
                    VALUES ('local', 'sha_old', -1, 'err', 1)
                    """
                )
            )
            # Include both old '-1' and future new '201' to test duplicate merge safety in search_history
            conn.execute(
                text(
                    """
                    INSERT INTO search_history (type, value, timestamp) VALUES
                        ('novel_id', '-1', :t_old),
                        ('novel_id', '251', :t_new),
                        ('author_id', '-2', :t_old),
                        ('series_id', '-1', :t_old)
                    """
                ),
                {"t_old": t_old, "t_new": t_new},
            )
            conn.execute(
                text("INSERT INTO setting (key, value) VALUES ('epub_stale_days', '7'), ('keep_me', 'yes')")
            )

        # Upgrade 0008 -> 0009 first to verify v3 remap, then upgrade to head (drops failed_novel.novel_id)
        expected_head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
        command.upgrade(alembic_cfg, "0009_v3_schema")

        with isolated_engine.begin() as conn:
            assert (
                conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0009_v3_schema"
            )
            # All PKs strictly positive
            for tbl, pk in (("author", "author_id"), ("series", "series_id"), ("novel", "id")):
                assert conn.execute(text(f"SELECT COUNT(*) FROM {tbl} WHERE {pk} <= 0")).scalar_one() == 0

            # Negative IDs remapped in chronological order (-1 oldest -> smaller new ID than -2 newest)
            ext_old_a = conn.execute(
                text("SELECT author_id FROM author WHERE source = 'esj' AND source_key = 'u1'")
            ).scalar_one()
            ext_new_a = conn.execute(
                text("SELECT author_id FROM author WHERE source = 'esj' AND source_key = 'u2'")
            ).scalar_one()
            assert 100 < ext_old_a < ext_new_a

            ext_old_s = conn.execute(
                text("SELECT series_id FROM series WHERE source = 'esj' AND source_key = 's1'")
            ).scalar_one()
            ext_new_s = conn.execute(
                text("SELECT series_id FROM series WHERE source = 'esj' AND source_key = 's2'")
            ).scalar_one()
            assert 200 < ext_old_s < ext_new_s

            local_old_n = conn.execute(
                text("SELECT id FROM novel WHERE source = 'local' AND source_key = 'sha_old'")
            ).scalar_one()
            local_new_n = conn.execute(
                text("SELECT id FROM novel WHERE source = 'local' AND source_key = 'sha_new'")
            ).scalar_one()
            assert 250 < local_old_n < local_new_n

            # FK remaps preserved
            assert (
                conn.execute(
                    text("SELECT author_id FROM novel WHERE id = :id"), {"id": local_old_n}
                ).scalar_one()
                == ext_old_a
            )
            assert (
                conn.execute(
                    text("SELECT series_id FROM novel WHERE id = :id"), {"id": local_new_n}
                ).scalar_one()
                == ext_new_s
            )
            assert (
                conn.execute(
                    text("SELECT novel_id FROM failed_novel WHERE source_key = 'sha_old'")
                ).scalar_one()
                == local_old_n
            )
            hist_vals = set(conn.execute(text("SELECT type, value FROM search_history")).all())
            assert ("novel_id", str(local_old_n)) in hist_vals
            assert ("author_id", str(ext_new_a)) in hist_vals
            assert ("series_id", str(ext_old_s)) in hist_vals

            # Orphan author_name materialization: 'Alice' and 'alice' deduplicated into 1 local author
            alice_rows = conn.execute(
                text(
                    "SELECT author_id, author_name FROM author WHERE source = 'local' AND source_key = 'name:alice'"
                )
            ).all()
            assert len(alice_rows) == 1
            alice_id = alice_rows[0][0]
            assert conn.execute(text("SELECT author_id FROM novel WHERE id = 220")).scalar_one() == alice_id

        command.upgrade(alembic_cfg, "head")
        with isolated_engine.begin() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == expected_head
            has_col = conn.execute(
                text(
                    """
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = :schema AND table_name = 'failed_novel' AND column_name = 'novel_id'
                    """
                ),
                {"schema": schema},
            ).scalar_one_or_none()
            assert has_col is None
            assert conn.execute(text("SELECT author_id FROM novel WHERE id = 230")).scalar_one() == alice_id
            assert conn.execute(text("SELECT author_id FROM novel WHERE id = 240")).scalar_one() is None
            assert conn.execute(text("SELECT author_id FROM novel WHERE id = 250")).scalar_one() is None

            # series_dead_letter folded and dropped (orphan 999999 ignored without error)
            assert conn.execute(text("SELECT to_regclass('series_dead_letter')")).scalar() is None
            p_ser = conn.execute(
                text("SELECT index_sync_failures, index_sync_retired_at FROM series WHERE series_id = 200")
            ).one()
            assert p_ser == (2, None)
            e_ser = conn.execute(
                text("SELECT index_sync_failures, index_sync_retired_at FROM series WHERE series_id = :s"),
                {"s": ext_old_s},
            ).one()
            assert e_ser == (3, t_ret)

            # NULL create_time backfill & NOT NULL constraints
            assert (
                conn.execute(text("SELECT COUNT(*) FROM novel WHERE create_time IS NULL")).scalar_one() == 0
            )
            # Neighbor midpoint for 150 between 100 (Jan 1) and 200 (Jan 3) -> Jan 2
            ct_150 = conn.execute(text("SELECT create_time FROM novel WHERE id = 150")).scalar_one()
            assert ct_150 == datetime(2024, 1, 2, 0, 0, tzinfo=UTC)
            # Series sibling for 210 (series 200, index 3 -> closest index 2 -> 200's t_new)
            ct_210 = conn.execute(text("SELECT create_time FROM novel WHERE id = 210")).scalar_one()
            assert ct_210 == t_new

            # has_epub 5-state -> boolean (has_epub, file_missing)
            flags = {
                int(nid): (bool(he), bool(fm))
                for nid, he, fm in conn.execute(
                    text("SELECT id, has_epub, file_missing FROM novel WHERE id IN (100, 150, 200, 210, 220)")
                ).all()
            }
            assert flags == {
                100: (False, False),  # 0 -> (False, False)
                150: (False, False),  # 1 -> (False, False)
                200: (True, False),  # 2 -> (True, False)
                210: (False, False),  # 3 -> (False, False)
                220: (False, True),  # 4 -> (False, True)
            }

            # Renamed & dropped columns
            cols = set(
                conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = :s AND table_name = 'novel'"
                    ),
                    {"s": schema},
                )
                .scalars()
                .all()
            )
            assert {"likes", "views", "char_count", "has_epub", "file_missing"} <= cols
            assert {
                "like",
                "view",
                "text",
                "caption",
                "author_name",
                "series_name",
                "ingested_at",
            }.isdisjoint(cols)
            row_100 = conn.execute(text("SELECT likes, views, char_count FROM novel WHERE id = 100")).one()
            assert row_100 == (11, 110, 1100)

            # Obsolete setting deleted, legacy sequences dropped
            settings = dict(conn.execute(text("SELECT key, value FROM setting")).all())
            assert settings == {"keep_me": "yes"}
            for seq in ("novel_local_coord_seq", "author_ext_id_seq", "series_ext_id_seq"):
                assert conn.execute(text(f"SELECT to_regclass('{seq}')")).scalar() is None

            # Metadata parity check
            mc = MigrationContext.configure(
                conn,
                opts={"compare_type": True, "compare_server_default": True},
            )
            assert compare_metadata(mc, Base.metadata) == []

        # Downgrade 0009 -> 0008 and re-upgrade -> 0009
        command.downgrade(alembic_cfg, "0008_scheduled_task_notify")
        with isolated_engine.begin() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0008_scheduled_task_notify"
            )
            assert conn.execute(text("SELECT to_regclass('series_dead_letter')")).scalar() is not None
            assert conn.execute(text("SELECT author_name FROM novel WHERE id = 100")).scalar_one() == (
                "PixivAuth"
            )

        command.upgrade(alembic_cfg, "head")
        with isolated_engine.begin() as conn:
            mc = MigrationContext.configure(
                conn,
                opts={"compare_type": True, "compare_server_default": True},
            )
            assert compare_metadata(mc, Base.metadata) == []
    finally:
        isolated_engine.dispose()
        with pg_test_engine.begin() as admin_conn:
            admin_conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def test_migrate_to_v3_cli_dry_run_apply_hardlink_and_idempotency(pg_test_engine, tmp_path: Path):
    schema = "_test_mig_v3_cli"
    with pg_test_engine.begin() as admin_conn:
        admin_conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin_conn.execute(text(f"CREATE SCHEMA {schema}"))

    isolated_url = _isolated_schema_url(pg_test_engine.url, schema)
    isolated_engine = create_engine(isolated_url)
    alembic_cfg = _alembic_config_for_url(isolated_url)
    old_dl = tmp_path / "old_download"
    data_dir = tmp_path / "runtime"
    (old_dl / "0000").mkdir(parents=True)
    (old_dl / "esj").mkdir(parents=True)

    p_txt_epub = old_dl / "0000" / "BookWithEpub_101.txt"
    p_epub = old_dl / "0000" / "BookWithEpub_101.epub"
    p_txt_only = old_dl / "esj" / "EsjOrphanCt_-1.txt"
    p_txt_epub.write_text("pixiv body", encoding="utf-8")
    p_epub.write_bytes(b"PK\x03\x04dummy-epub")
    p_txt_only.write_text("esj body", encoding="utf-8")
    known_mtime = datetime(2023, 6, 15, 10, 0, tzinfo=UTC)
    os.utime(p_txt_only, (known_mtime.timestamp(), known_mtime.timestamp()))

    migrate_mod = _load_migrate_script()
    try:
        command.upgrade(alembic_cfg, "0008_scheduled_task_notify")
        with isolated_engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO author (author_id, author_name, source, source_key) VALUES
                        (10, 'PixivA', 'pixiv', '10'),
                        (-1, 'EsjA', 'esj', 'u1')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO novel (
                        id, title, author_id, author_name, path, "like", view, text,
                        create_time, has_epub, tags, source, source_key
                    ) VALUES
                        (101, 'BookWithEpub', 10, 'PixivA', :p1, 10, 20, 10, :t1, 2, ARRAY[]::text[], 'pixiv', '101'),
                        (102, 'MissingFile', 10, 'PixivA', :p_miss, 1, 2, 3, :t1, 3, ARRAY[]::text[], 'pixiv', '102'),
                        (-1, 'EsjOrphanCt', -1, 'EsjA', :p2, 5, 6, 8, NULL, 3, ARRAY[]::text[], 'esj', 'e/1')
                    """
                ),
                {
                    "p1": str(p_txt_epub),
                    "p_miss": str(old_dl / "0000" / "MissingFile_102.txt"),
                    "p2": str(p_txt_only),
                    "t1": datetime(2025, 1, 1, 0, 0, tzinfo=UTC),
                },
            )

        # 1) --dry-run (with files enabled!) makes zero DB or filesystem changes
        rc_dry = migrate_mod.main(
            [
                "--database-url",
                isolated_url,
                "--old-download-dir",
                str(old_dl),
                "--data-dir",
                str(data_dir),
                "--dry-run",
            ]
        )
        assert rc_dry == 0
        assert not (data_dir / "download").exists()
        with isolated_engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0008_scheduled_task_notify"
            )

        # 2) --apply --file-mode hardlink migrates DB, refines mtime, relocates files, and verifies
        rc_apply = migrate_mod.main(
            [
                "--database-url",
                isolated_url,
                "--old-download-dir",
                str(old_dl),
                "--data-dir",
                str(data_dir),
                "--apply",
                "--file-mode",
                "hardlink",
                "--verify-rust",
            ]
        )
        assert rc_apply == 0

        expected_head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
        with isolated_engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == expected_head
            r101 = conn.execute(text("SELECT path, has_epub, file_missing FROM novel WHERE id = 101")).one()
            new_p101 = Path(r101[0])
            assert new_p101 == data_dir / "download" / "pixiv" / "0000" / "BookWithEpub_101.txt"
            assert new_p101.is_file()
            assert new_p101.with_suffix(".epub").is_file()
            assert (r101[1], r101[2]) == (True, False)

            r102 = conn.execute(text("SELECT has_epub, file_missing FROM novel WHERE id = 102")).one()
            assert (r102[0], r102[1]) == (False, True)

            resj = conn.execute(
                text("SELECT id, path, has_epub, file_missing, create_time FROM novel WHERE source = 'esj'")
            ).one()
            new_pesj = Path(resj[1])
            assert resj[0] == 103
            assert new_pesj == data_dir / "download" / "esj" / "0000" / "EsjOrphanCt_103.txt"
            assert new_pesj.is_file()
            assert (resj[2], resj[3]) == (False, False)
            assert abs((resj[4] - known_mtime).total_seconds()) < 1.0

        # 3) Re-running --apply on already-migrated DB is idempotent
        rc_again = migrate_mod.main(
            [
                "--database-url",
                isolated_url,
                "--old-download-dir",
                str(old_dl),
                "--data-dir",
                str(data_dir),
                "--apply",
                "--file-mode",
                "hardlink",
            ]
        )
        assert rc_again == 0
    finally:
        isolated_engine.dispose()
        with pg_test_engine.begin() as admin_conn:
            admin_conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
