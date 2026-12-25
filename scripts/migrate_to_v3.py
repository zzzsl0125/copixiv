#!/usr/bin/env python3
"""Offline Copixiv v2 -> v3 migration and verification tool.

Performs:
  1. Pre-flight checks (PG connectivity, Alembic revision, duplicates, IDs, disk space).
  2. Schema migration via Alembic to ``0009_v3_schema`` (head).
  3. Optional file ``mtime`` refinement for NULL ``create_time`` rows that lacked
     series-sibling or same-source neighbor timestamps.
  4. Optional disk relocation of ``.txt`` and sibling ``.epub`` files into the unified
     v3 sharding layout under ``<data_dir>/download/``.
  5. Post-migration integrity checks (counts, positive PKs, non-null timestamps,
     uniqueness, FKs, identity sequences, Alembic metadata diff, optional Rust load).

Usage:
  .venv/bin/python scripts/migrate_to_v3.py --database-url <url> --dry-run
  .venv/bin/python scripts/migrate_to_v3.py --database-url <url> --apply --skip-files --verify-rust
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import yaml  # noqa: E402
from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from copixiv.core import naming as formats  # noqa: E402
from copixiv.core.settings import (  # noqa: E402
    BATCH_DOWNLOAD_NAMING_SETTING_KEY,
    GLOBAL_PROXY_SETTING_KEY,
    TELEGRAM_CHAT_ID_SETTING_KEY,
    TELEGRAM_ENABLED_SETTING_KEY,
    TELEGRAM_TOKEN_SETTING_KEY,
    validate_batch_naming_template,
    validate_global_proxy_url,
)
from copixiv.db import models  # noqa: E402
from copixiv.db.novel_snapshot import PgSnapshotStore  # noqa: E402

EXPECTED_V2_REV = "0008_scheduled_task_notify"
EXPECTED_V3_REV = "0009_v3_schema"


def _get_alembic_head() -> str:
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    if not head:
        raise RuntimeError("Unable to resolve Alembic head revision")
    return str(head)


@dataclass(frozen=True)
class PreFlightReport:
    revision: str | None
    author_count: int
    series_count: int
    novel_count: int
    neg_author_count: int
    neg_series_count: int
    neg_novel_count: int
    null_create_time_count: int
    orphan_author_name_count: int
    dead_letter_count: int
    dup_novel_keys: int
    dup_author_keys: int
    dup_series_keys: int
    missing_source_flag_count: int


def _resolve_old_path(raw_path: str | None, old_download_dir: Path) -> Path | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if p.is_file():
        return p
    if not p.is_absolute():
        parts = p.parts
        if parts and parts[0] == "download":
            candidate = old_download_dir / Path(*parts[1:])
            if candidate.is_file():
                return candidate
        candidate = old_download_dir / p
        if candidate.is_file():
            return candidate
    return None


def _table_exists(conn: Connection, table_name: str) -> bool:
    return bool(
        conn.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.tables
                     WHERE table_schema = current_schema() AND table_name = :t
                )
                """
            ),
            {"t": table_name},
        ).scalar_one()
    )


def _column_exists(conn: Connection, table_name: str, col_name: str) -> bool:
    return bool(
        conn.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM information_schema.columns
                     WHERE table_schema = current_schema()
                       AND table_name = :t
                       AND column_name = :c
                )
                """
            ),
            {"t": table_name, "c": col_name},
        ).scalar_one()
    )


def _collect_preflight(conn: Connection) -> PreFlightReport:
    rev = None
    if _table_exists(conn, "alembic_version"):
        rev = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar_one_or_none()

    author_count = int(conn.execute(text("SELECT COUNT(*) FROM author")).scalar_one())
    series_count = int(conn.execute(text("SELECT COUNT(*) FROM series")).scalar_one())
    novel_count = int(conn.execute(text("SELECT COUNT(*) FROM novel")).scalar_one())

    neg_author_count = int(
        conn.execute(text("SELECT COUNT(*) FROM author WHERE author_id <= 0")).scalar_one()
    )
    neg_series_count = int(
        conn.execute(text("SELECT COUNT(*) FROM series WHERE series_id <= 0")).scalar_one()
    )
    neg_novel_count = int(conn.execute(text("SELECT COUNT(*) FROM novel WHERE id <= 0")).scalar_one())
    null_create_time_count = int(
        conn.execute(text("SELECT COUNT(*) FROM novel WHERE create_time IS NULL")).scalar_one()
    )

    orphan_author_name_count = 0
    if _column_exists(conn, "novel", "author_name"):
        orphan_author_name_count = int(
            conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM novel
                     WHERE author_id IS NULL
                       AND author_name IS NOT NULL
                       AND btrim(author_name) <> ''
                       AND btrim(author_name) <> '未知作者'
                    """
                )
            ).scalar_one()
        )

    dead_letter_count = (
        int(conn.execute(text("SELECT COUNT(*) FROM series_dead_letter")).scalar_one())
        if _table_exists(conn, "series_dead_letter")
        else 0
    )

    dup_novel_keys = int(
        conn.execute(
            text(
                """
                SELECT COUNT(*) FROM (
                    SELECT source, source_key FROM novel
                     GROUP BY source, source_key HAVING COUNT(*) > 1
                ) d
                """
            )
        ).scalar_one()
    )
    dup_author_keys = int(
        conn.execute(
            text(
                """
                SELECT COUNT(*) FROM (
                    SELECT source, source_key FROM author
                     GROUP BY source, source_key HAVING COUNT(*) > 1
                ) d
                """
            )
        ).scalar_one()
    )
    dup_series_keys = int(
        conn.execute(
            text(
                """
                SELECT COUNT(*) FROM (
                    SELECT source, source_key FROM series
                     GROUP BY source, source_key HAVING COUNT(*) > 1
                ) d
                """
            )
        ).scalar_one()
    )

    if _column_exists(conn, "novel", "file_missing"):
        missing_source_flag_count = int(
            conn.execute(text("SELECT COUNT(*) FROM novel WHERE file_missing")).scalar_one()
        )
    else:
        missing_source_flag_count = int(
            conn.execute(text("SELECT COUNT(*) FROM novel WHERE has_epub = 4")).scalar_one()
        )

    return PreFlightReport(
        revision=str(rev) if rev is not None else None,
        author_count=author_count,
        series_count=series_count,
        novel_count=novel_count,
        neg_author_count=neg_author_count,
        neg_series_count=neg_series_count,
        neg_novel_count=neg_novel_count,
        null_create_time_count=null_create_time_count,
        orphan_author_name_count=orphan_author_name_count,
        dead_letter_count=dead_letter_count,
        dup_novel_keys=dup_novel_keys,
        dup_author_keys=dup_author_keys,
        dup_series_keys=dup_series_keys,
        missing_source_flag_count=missing_source_flag_count,
    )


def _capture_null_ct_mtimes(
    conn: Connection,
    old_download_dir: Path,
) -> dict[tuple[str, str], datetime]:
    """Capture file mtimes for NULL ``create_time`` rows lacking sibling or neighbor times."""
    rows = conn.execute(
        text(
            """
            SELECT n.source, n.source_key, n.path
              FROM novel n
             WHERE n.create_time IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM novel s
                    WHERE s.series_id = n.series_id
                      AND n.series_id IS NOT NULL
                      AND s.create_time IS NOT NULL
               )
               AND NOT EXISTS (
                   SELECT 1 FROM novel nb
                    WHERE nb.source = n.source
                      AND nb.create_time IS NOT NULL
               )
            """
        )
    ).all()
    mtimes: dict[tuple[str, str], datetime] = {}
    for source, source_key, raw_path in rows:
        resolved = _resolve_old_path(raw_path, old_download_dir)
        if resolved is None:
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        mtimes[(str(source), str(source_key))] = datetime.fromtimestamp(st.st_mtime, tz=UTC)
    return mtimes


def _analyze_null_ct_strategies(conn: Connection) -> dict[str, int]:
    rows = conn.execute(
        text(
            """
            SELECT
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM novel s
                         WHERE s.series_id = n.series_id
                           AND n.series_id IS NOT NULL
                           AND s.create_time IS NOT NULL
                    ) THEN 'series_sibling'
                    WHEN EXISTS (
                        SELECT 1 FROM novel nb
                         WHERE nb.source = n.source
                           AND nb.create_time IS NOT NULL
                    ) THEN 'neighbor_midpoint'
                    ELSE 'mtime_or_now'
                END AS strategy,
                COUNT(*) AS cnt
              FROM novel n
             WHERE n.create_time IS NULL
             GROUP BY strategy
            """
        )
    ).all()
    return {str(strategy): int(cnt) for strategy, cnt in rows}


def _check_disk_space(old_download_dir: Path, target_dir: Path, file_mode: str) -> None:
    if file_mode != "copy":
        return
    if not old_download_dir.is_dir():
        return
    target_parent = target_dir if target_dir.exists() else target_dir.parent
    while not target_parent.exists() and target_parent != target_parent.parent:
        target_parent = target_parent.parent
    usage = shutil.disk_usage(target_parent)
    needed = 0
    for root, _dirs, files in os.walk(old_download_dir):
        for fname in files:
            try:
                needed += (Path(root) / fname).stat().st_size
            except OSError:
                continue
    if usage.free < int(needed * 1.05):
        raise RuntimeError(
            f"Insufficient disk space for copy mode: need ~{needed / (1024**3):.2f} GiB, "
            f"free {usage.free / (1024**3):.2f} GiB"
        )


def _transfer_file(src: Path, dst: Path, mode: str) -> None:
    if src.resolve() == dst.resolve():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if src.stat().st_size == dst.stat().st_size:
            return
        raise FileExistsError(f"Refusing to overwrite mismatched target: {dst}")
    if mode == "move":
        shutil.move(str(src), str(dst))
    elif mode == "hardlink":
        os.link(str(src), str(dst))
    elif mode == "copy":
        shutil.copy2(str(src), str(dst))
    else:
        raise ValueError(f"Unsupported file mode: {mode}")


def _migrate_files(
    engine: Engine,
    *,
    old_download_dir: Path,
    new_download_dir: Path,
    file_mode: str,
    dry_run: bool,
    batch_size: int,
) -> dict[str, int]:
    stats = {
        "total": 0,
        "txt_planned_or_moved": 0,
        "epub_planned_or_moved": 0,
        "already_in_place": 0,
        "missing_txt": 0,
        "path_updates": 0,
    }
    if not dry_run:
        new_download_dir.mkdir(parents=True, exist_ok=True)

    with engine.connect() as conn:
        is_v3_schema = _column_exists(conn, "novel", "file_missing")

    last_id: int | None = None
    while True:
        with engine.connect() as conn:
            where_clause = "WHERE n.id > :last_id" if last_id is not None else ""
            params: dict[str, Any] = {"limit": batch_size}
            if last_id is not None:
                params["last_id"] = last_id
            file_missing_expr = "n.file_missing" if is_v3_schema else "(n.has_epub = 4)"
            rows = conn.execute(
                text(
                    f"""
                    SELECT n.id, n.title, n.source, n.series_id, s.series_name, n.series_index,
                           n.path, n.has_epub, {file_missing_expr} AS file_missing
                      FROM novel n
                      LEFT JOIN series s ON s.series_id = n.series_id
                     {where_clause}
                     ORDER BY n.id ASC
                     LIMIT :limit
                    """
                ),
                params,
            ).all()
        if not rows:
            break
        last_id = int(rows[-1][0])

        updates: list[dict[str, Any]] = []
        for (
            nid,
            title,
            source,
            series_id,
            series_name,
            series_index,
            raw_path,
            has_epub,
            file_missing,
        ) in rows:
            stats["total"] += 1
            if not is_v3_schema:
                old_txt = _resolve_old_path(raw_path, old_download_dir)
                if old_txt is None:
                    stats["missing_txt"] += 1
                else:
                    stats["txt_planned_or_moved"] += 1
                    old_epub = formats.sibling_path(old_txt, formats.EPUB)
                    if old_epub.is_file():
                        stats["epub_planned_or_moved"] += 1
                continue

            new_txt_path_str = formats.build_path(
                int(nid),
                str(title or "untitled"),
                str(new_download_dir),
                kind=formats.TEXT,
                source=str(source or "pixiv"),
                series_id=int(series_id) if series_id is not None else None,
                series_name=str(series_name) if series_name is not None else None,
                series_index=int(series_index) if series_index is not None else None,
            )
            new_txt = Path(new_txt_path_str)
            new_epub = formats.sibling_path(new_txt, formats.EPUB)

            old_txt = _resolve_old_path(raw_path, old_download_dir)
            if old_txt is None:
                stats["missing_txt"] += 1
                if not dry_run and (not file_missing or has_epub):
                    updates.append(
                        {
                            "id": int(nid),
                            "path": new_txt_path_str,
                            "has_epub": False,
                            "file_missing": True,
                        }
                    )
                continue

            if old_txt.resolve() == new_txt.resolve():
                stats["already_in_place"] += 1
                new_has_epub = new_epub.is_file()
                if not dry_run and (
                    raw_path != new_txt_path_str or bool(file_missing) or bool(has_epub) != new_has_epub
                ):
                    updates.append(
                        {
                            "id": int(nid),
                            "path": new_txt_path_str,
                            "has_epub": new_has_epub,
                            "file_missing": False,
                        }
                    )
                continue

            stats["txt_planned_or_moved"] += 1
            old_epub = formats.sibling_path(old_txt, formats.EPUB)
            has_old_epub = old_epub.is_file()
            if has_old_epub:
                stats["epub_planned_or_moved"] += 1

            if not dry_run:
                _transfer_file(old_txt, new_txt, file_mode)
                if has_old_epub:
                    _transfer_file(old_epub, new_epub, file_mode)
                updates.append(
                    {
                        "id": int(nid),
                        "path": new_txt_path_str,
                        "has_epub": has_old_epub or new_epub.is_file(),
                        "file_missing": False,
                    }
                )

        if updates and not dry_run:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        UPDATE novel
                           SET path = :path,
                               has_epub = :has_epub,
                               file_missing = :file_missing
                         WHERE id = :id
                        """
                    ),
                    updates,
                )
            stats["path_updates"] += len(updates)

    return stats


def _run_alembic_upgrade(database_url: str) -> None:
    alembic_cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(alembic_cfg, "head")


def _verify_post_migration(
    engine: Engine,
    *,
    expected_novel_count: int,
    verify_rust: bool,
) -> list[str]:
    expected_head = _get_alembic_head()
    errors: list[str] = []
    with engine.connect() as conn:
        rev = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar_one_or_none()
        if rev != expected_head:
            errors.append(f"Expected alembic revision {expected_head}, got {rev!r}")

        novel_count = int(conn.execute(text("SELECT COUNT(*) FROM novel")).scalar_one())
        if novel_count != expected_novel_count:
            errors.append(f"novel count mismatch: expected {expected_novel_count}, got {novel_count}")

        for table, pk in (("author", "author_id"), ("series", "series_id"), ("novel", "id")):
            bad_pks = int(conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE {pk} <= 0")).scalar_one())
            if bad_pks:
                errors.append(f"{table}.{pk} has {bad_pks} non-positive rows")

            seq_name = conn.execute(
                text(f"SELECT pg_get_serial_sequence('{table}', '{pk}')")
            ).scalar_one_or_none()
            if not seq_name:
                errors.append(f"{table}.{pk} is missing IDENTITY sequence")
            else:
                max_pk = int(conn.execute(text(f"SELECT COALESCE(MAX({pk}), 0) FROM {table}")).scalar_one())
                last_val, is_called = conn.execute(
                    text(f"SELECT last_value, is_called FROM {seq_name}")
                ).one()
                next_val = int(last_val) + 1 if is_called else int(last_val)
                if next_val <= max_pk:
                    errors.append(f"{table}.{pk} sequence nextval {next_val} <= MAX({pk}) {max_pk}")

        null_ct = int(conn.execute(text("SELECT COUNT(*) FROM novel WHERE create_time IS NULL")).scalar_one())
        if null_ct:
            errors.append(f"novel.create_time has {null_ct} NULL rows")

        for table in ("author", "series", "novel"):
            dups = int(
                conn.execute(
                    text(
                        f"""
                        SELECT COUNT(*) FROM (
                            SELECT source, source_key FROM {table}
                             GROUP BY source, source_key HAVING COUNT(*) > 1
                        ) d
                        """
                    )
                ).scalar_one()
            )
            if dups:
                errors.append(f"{table} has {dups} duplicate (source, source_key) groups")

        dangling_author = int(
            conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM novel n
                     WHERE n.author_id IS NOT NULL
                       AND NOT EXISTS (SELECT 1 FROM author a WHERE a.author_id = n.author_id)
                    """
                )
            ).scalar_one()
        )
        if dangling_author:
            errors.append(f"novel has {dangling_author} dangling author_id references")

        dangling_series = int(
            conn.execute(
                text(
                    """
                    SELECT COUNT(*) FROM novel n
                     WHERE n.series_id IS NOT NULL
                       AND NOT EXISTS (SELECT 1 FROM series s WHERE s.series_id = n.series_id)
                    """
                )
            ).scalar_one()
        )
        if dangling_series:
            errors.append(f"novel has {dangling_series} dangling series_id references")

        mc = MigrationContext.configure(
            conn,
            opts={"compare_type": True, "compare_server_default": True},
        )
        diff = compare_metadata(mc, models.Base.metadata)
        if diff:
            errors.append(f"Alembic metadata diff not empty: {diff!r}")

    if verify_rust:
        from copixiv.query_engine.port import EngineQuery
        from copixiv.query_engine.sync import build_engine_from_store

        sf = sessionmaker(bind=engine)
        store = PgSnapshotStore(sf)
        rs_engine = build_engine_from_store(store)
        expected_docs = int(rs_engine.stats()[0])
        rs_count = rs_engine.count_novels(EngineQuery(exclude_blocked_tags=False), cap=1_000_000).count
        print(f"Rust verify: expected_docs={expected_docs}, rust_docs={rs_count}")
        if rs_count != expected_docs:
            errors.append(f"Rust doc count mismatch: expected {expected_docs}, got {rs_count}")
        page = rs_engine.query_novel_rows(
            EngineQuery(exclude_blocked_tags=False),
            order_by="id",
            descending=True,
            limit=5,
            cursor=None,
        )
        if expected_novel_count > 0 and not page.rows:
            errors.append("Rust sample query returned 0 rows for non-empty DB")

    return errors


def _extract_legacy_settings(config_path: Path) -> dict[str, str]:
    """Extract mutable runtime settings from a legacy v2 ``config.yaml``."""
    raw_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw_data, dict):
        return {}

    extracted: dict[str, str] = {}

    proxy_cfg = raw_data.get("proxy")
    if isinstance(proxy_cfg, dict):
        proxy_url = validate_global_proxy_url(proxy_cfg.get("url"))
        if proxy_url:
            extracted[GLOBAL_PROXY_SETTING_KEY] = proxy_url

    batch_cfg = raw_data.get("batch_download")
    if isinstance(batch_cfg, dict) and isinstance(batch_cfg.get("naming"), str):
        naming = batch_cfg["naming"].strip()
        if naming:
            extracted[BATCH_DOWNLOAD_NAMING_SETTING_KEY] = validate_batch_naming_template(naming)

    notifications = raw_data.get("notifications")
    if isinstance(notifications, list):
        for entry in notifications:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type", "")).strip().lower() != "telegram":
                continue
            token = str(entry.get("token") or "").strip()
            chat_id = str(entry.get("chat_id") or "").strip()
            if token and chat_id:
                extracted[TELEGRAM_ENABLED_SETTING_KEY] = "true"
                extracted[TELEGRAM_TOKEN_SETTING_KEY] = token
                extracted[TELEGRAM_CHAT_ID_SETTING_KEY] = chat_id
                break

    return extracted


def _import_legacy_settings(
    engine: Engine,
    settings_map: dict[str, str],
    *,
    dry_run: bool,
) -> list[str]:
    """Insert missing runtime settings into PostgreSQL ``setting`` without overwriting existing rows."""
    if not settings_map:
        return []

    keys = sorted(settings_map)
    with engine.connect() as conn:
        if not _table_exists(conn, "setting"):
            return []
        existing = {
            str(row[0])
            for row in conn.execute(
                text("SELECT key FROM setting WHERE key = ANY(:keys)"),
                {"keys": keys},
            ).all()
        }

    to_insert = [k for k in keys if k not in existing]
    if to_insert and not dry_run:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO setting (key, value)
                    VALUES (:key, :value)
                    ON CONFLICT (key) DO NOTHING
                    """
                ),
                [{"key": k, "value": settings_map[k]} for k in to_insert],
            )
    return to_insert


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Migrate Copixiv database & files from v2 to v3.")
    parser.add_argument("--database-url", required=True, help="Target PostgreSQL SQLAlchemy URL")
    parser.add_argument(
        "--old-download-dir",
        default="./download",
        help="Legacy v2 download directory (default: ./download)",
    )
    parser.add_argument(
        "--data-dir",
        default="./runtime",
        help="v3 runtime data directory (default: ./runtime)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect and print plan only (default)")
    mode.add_argument("--apply", action="store_true", help="Execute DB migration and file relocation")
    parser.add_argument("--skip-files", action="store_true", help="Skip filesystem relocation")
    parser.add_argument(
        "--file-mode",
        choices=("move", "hardlink", "copy"),
        default="move",
        help="Transfer mode for relocating files (default: move)",
    )
    parser.add_argument("--batch-size", type=int, default=5000, help="Batch size for file migration")
    parser.add_argument(
        "--verify-rust",
        action="store_true",
        help="Build Rust query engine snapshot after migration and verify doc counts",
    )
    parser.add_argument(
        "--import-legacy-config",
        default=None,
        help="Optional legacy v2 config.yaml path to seed missing runtime settings into DB",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    dry_run = not args.apply
    old_download_dir = Path(args.old_download_dir)
    data_dir = Path(args.data_dir)
    new_download_dir = data_dir / "download"

    engine = create_engine(args.database_url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            report = _collect_preflight(conn)
            ct_strategies = _analyze_null_ct_strategies(conn) if report.null_create_time_count else {}

        print("=== Copixiv v3 Migration Pre-flight ===")
        print(f"Mode: {'DRY-RUN' if dry_run else 'APPLY'}")
        print(f"Current Alembic revision: {report.revision}")
        print(
            f"Counts: authors={report.author_count}, series={report.series_count}, novels={report.novel_count}"
        )
        print(
            f"Non-positive PKs to remap: authors={report.neg_author_count}, "
            f"series={report.neg_series_count}, novels={report.neg_novel_count}"
        )
        print(f"Orphan author_name to materialize: {report.orphan_author_name_count}")
        print(f"series_dead_letter rows to fold: {report.dead_letter_count}")
        print(f"NULL create_time rows: {report.null_create_time_count} (strategies={ct_strategies})")
        print(f"Missing-source rows: {report.missing_source_flag_count}")

        head_rev = _get_alembic_head()
        allowed_revs = {EXPECTED_V2_REV, EXPECTED_V3_REV, head_rev}
        if report.revision not in allowed_revs:
            print(
                f"ERROR: Unsupported Alembic revision {report.revision!r} "
                f"(expected one of {sorted(allowed_revs)!r})",
                file=sys.stderr,
            )
            return 2

        if report.dup_novel_keys or report.dup_author_keys or report.dup_series_keys:
            print(
                f"ERROR: Duplicate (source, source_key) detected: "
                f"novel={report.dup_novel_keys}, author={report.dup_author_keys}, "
                f"series={report.dup_series_keys}",
                file=sys.stderr,
            )
            return 2

        if not args.skip_files and not dry_run:
            _check_disk_space(old_download_dir, new_download_dir, args.file_mode)

        legacy_settings: dict[str, str] = {}
        if args.import_legacy_config:
            legacy_cfg_path = Path(args.import_legacy_config)
            if not legacy_cfg_path.is_file():
                print(f"ERROR: Legacy config file not found: {legacy_cfg_path}", file=sys.stderr)
                return 2
            legacy_settings = _extract_legacy_settings(legacy_cfg_path)
            planned_keys = _import_legacy_settings(engine, legacy_settings, dry_run=True)
            print(f"Legacy config settings to seed (keys only): {planned_keys}")

        if dry_run:
            if not args.skip_files and old_download_dir.is_dir():
                fstats = _migrate_files(
                    engine,
                    old_download_dir=old_download_dir,
                    new_download_dir=new_download_dir,
                    file_mode=args.file_mode,
                    dry_run=True,
                    batch_size=args.batch_size,
                )
                print(f"File relocation plan (dry-run): {fstats}")
            elif args.skip_files:
                print("File relocation: skipped (--skip-files)")
            else:
                print(f"File relocation: old dir {old_download_dir} not found")
            print("DRY-RUN complete. No database or filesystem changes made.")
            return 0

        captured_mtimes: dict[tuple[str, str], datetime] = {}
        if report.revision == EXPECTED_V2_REV:
            if not args.skip_files and old_download_dir.is_dir():
                with engine.connect() as conn:
                    captured_mtimes = _capture_null_ct_mtimes(conn, old_download_dir)
                if captured_mtimes:
                    print(f"Captured {len(captured_mtimes)} file mtime fallbacks before upgrade.")
            print(f"Running Alembic upgrade head ({head_rev})...")
            _run_alembic_upgrade(args.database_url)
            if captured_mtimes:
                with engine.begin() as conn:
                    for (src, skey), mtime in captured_mtimes.items():
                        conn.execute(
                            text(
                                """
                                UPDATE novel
                                   SET create_time = :mtime
                                 WHERE source = :source AND source_key = :source_key
                                """
                            ),
                            {"mtime": mtime, "source": src, "source_key": skey},
                        )
                print(f"Applied {len(captured_mtimes)} file mtime create_time refinements.")
        elif report.revision != head_rev:
            print(f"Upgrading Alembic from {report.revision} to head ({head_rev})...")
            _run_alembic_upgrade(args.database_url)
        else:
            print(f"Database already at {head_rev}; skipping schema upgrade.")

        if legacy_settings:
            imported_keys = _import_legacy_settings(engine, legacy_settings, dry_run=False)
            print(f"Imported legacy config settings (keys only): {imported_keys}")

        if not args.skip_files:
            fstats = _migrate_files(
                engine,
                old_download_dir=old_download_dir,
                new_download_dir=new_download_dir,
                file_mode=args.file_mode,
                dry_run=False,
                batch_size=args.batch_size,
            )
            print(f"File relocation completed: {fstats}")

        errors = _verify_post_migration(
            engine,
            expected_novel_count=report.novel_count,
            verify_rust=args.verify_rust,
        )
        if errors:
            print("POST-MIGRATION VERIFICATION FAILED:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1

        print("POST-MIGRATION VERIFICATION PASSED.")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
