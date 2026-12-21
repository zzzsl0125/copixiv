"""Schema v3: positive IDENTITY PKs, normalized novel columns, boolean epub flags, series sync columns.

Revision ID: 0009_v3_schema
Revises: 0008_scheduled_task_notify
Create Date: 2026-12-21 00:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009_v3_schema"
down_revision: str | Sequence[str] | None = "0008_scheduled_task_notify"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEGACY_SEQUENCES: tuple[str, ...] = (
    "novel_local_coord_seq",
    "author_ext_id_seq",
    "series_ext_id_seq",
)

_LOCAL_COORD_SEQUENCE_SQL = """
CREATE SEQUENCE IF NOT EXISTS novel_local_coord_seq
    AS bigint
    START WITH 1
    INCREMENT BY 1
    MINVALUE 1
    NO CYCLE
"""

_AUTHOR_EXT_ID_SEQUENCE_SQL = """
CREATE SEQUENCE IF NOT EXISTS author_ext_id_seq
    AS bigint
    START WITH 1
    INCREMENT BY 1
    MINVALUE 1
    NO CYCLE
"""

_SERIES_EXT_ID_SEQUENCE_SQL = """
CREATE SEQUENCE IF NOT EXISTS series_ext_id_seq
    AS bigint
    START WITH 1
    INCREMENT BY 1
    MINVALUE 1
    NO CYCLE
"""


def _remap_search_history_ids(history_type: str, mapping_cte_table: str) -> None:
    """Remap ``search_history.value`` rows referencing old non-positive IDs safely."""
    op.execute(
        f"""
        DELETE FROM search_history sh
        USING {mapping_cte_table} m
        WHERE sh.type = '{history_type}'
          AND sh.value = m.old_id::text
          AND EXISTS (
              SELECT 1 FROM search_history existing
              WHERE existing.type = '{history_type}'
                AND existing.value = m.new_id::text
          )
        """
    )
    op.execute(
        f"""
        UPDATE search_history sh
           SET value = m.new_id::text
          FROM {mapping_cte_table} m
         WHERE sh.type = '{history_type}'
           AND sh.value = m.old_id::text
        """
    )


def upgrade() -> None:
    # (a) Backfill NULL author.author_name / series.series_name from linked novels
    op.execute(
        """
        UPDATE author a
           SET author_name = src.author_name
          FROM (
              SELECT DISTINCT ON (author_id) author_id, btrim(author_name) AS author_name
                FROM novel
               WHERE author_id IS NOT NULL
                 AND author_name IS NOT NULL
                 AND btrim(author_name) <> ''
               ORDER BY author_id, id DESC
          ) src
         WHERE a.author_id = src.author_id
           AND (a.author_name IS NULL OR btrim(a.author_name) = '')
        """
    )
    op.execute(
        """
        UPDATE series s
           SET series_name = src.series_name
          FROM (
              SELECT DISTINCT ON (series_id) series_id, btrim(series_name) AS series_name
                FROM novel
               WHERE series_id IS NOT NULL
                 AND series_name IS NOT NULL
                 AND btrim(series_name) <> ''
               ORDER BY series_id, id DESC
          ) src
         WHERE s.series_id = src.series_id
           AND (s.series_name IS NULL OR btrim(s.series_name) = '')
        """
    )

    # (b) Drop FK constraints before remapping PKs
    op.execute("ALTER TABLE novel DROP CONSTRAINT IF EXISTS novel_author_id_fkey")
    op.execute("ALTER TABLE novel DROP CONSTRAINT IF EXISTS novel_series_id_fkey")
    op.execute("ALTER TABLE series DROP CONSTRAINT IF EXISTS series_author_id_fkey")

    # (c) Remap non-positive author IDs (DESC so -1 oldest .. -N newest stay chronological)
    op.execute(
        """
        CREATE TEMP TABLE _v3_author_id_map ON COMMIT DROP AS
        SELECT
            author_id AS old_id,
            COALESCE((SELECT MAX(author_id) FROM author WHERE author_id > 0), 0)
                + ROW_NUMBER() OVER (ORDER BY author_id DESC) AS new_id
        FROM author
        WHERE author_id <= 0
        """
    )
    op.execute("UPDATE author a SET author_id = m.new_id FROM _v3_author_id_map m WHERE a.author_id = m.old_id")
    op.execute("UPDATE series s SET author_id = m.new_id FROM _v3_author_id_map m WHERE s.author_id = m.old_id")
    op.execute("UPDATE novel n SET author_id = m.new_id FROM _v3_author_id_map m WHERE n.author_id = m.old_id")
    _remap_search_history_ids("author_id", "_v3_author_id_map")

    # (d) Remap non-positive series IDs (DESC so -1 oldest .. -N newest stay chronological)
    op.execute(
        """
        CREATE TEMP TABLE _v3_series_id_map ON COMMIT DROP AS
        SELECT
            series_id AS old_id,
            COALESCE((SELECT MAX(series_id) FROM series WHERE series_id > 0), 0)
                + ROW_NUMBER() OVER (ORDER BY series_id DESC) AS new_id
        FROM series
        WHERE series_id <= 0
        """
    )
    op.execute("UPDATE series s SET series_id = m.new_id FROM _v3_series_id_map m WHERE s.series_id = m.old_id")
    op.execute("UPDATE novel n SET series_id = m.new_id FROM _v3_series_id_map m WHERE n.series_id = m.old_id")
    op.execute(
        """
        UPDATE series_dead_letter sdl
           SET series_id = m.new_id
          FROM _v3_series_id_map m
         WHERE sdl.series_id = m.old_id
        """
    )
    _remap_search_history_ids("series_id", "_v3_series_id_map")

    # (e) Remap non-positive novel IDs (DESC so -1 oldest .. -N newest stay chronological)
    op.execute(
        """
        CREATE TEMP TABLE _v3_novel_id_map ON COMMIT DROP AS
        SELECT
            id AS old_id,
            COALESCE((SELECT MAX(id) FROM novel WHERE id > 0), 0)
                + ROW_NUMBER() OVER (ORDER BY id DESC) AS new_id
        FROM novel
        WHERE id <= 0
        """
    )
    op.execute("UPDATE novel n SET id = m.new_id FROM _v3_novel_id_map m WHERE n.id = m.old_id")
    op.execute(
        """
        UPDATE failed_novel fn
           SET novel_id = m.new_id
          FROM _v3_novel_id_map m
         WHERE fn.novel_id = m.old_id
        """
    )
    _remap_search_history_ids("novel_id", "_v3_novel_id_map")

    # (f) Re-add FKs with ON DELETE SET NULL
    op.execute(
        """
        ALTER TABLE series
            ADD CONSTRAINT series_author_id_fkey
            FOREIGN KEY (author_id) REFERENCES author(author_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE novel
            ADD CONSTRAINT novel_author_id_fkey
            FOREIGN KEY (author_id) REFERENCES author(author_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE novel
            ADD CONSTRAINT novel_series_id_fkey
            FOREIGN KEY (series_id) REFERENCES series(series_id) ON DELETE SET NULL
        """
    )

    # (g) Convert PKs to GENERATED BY DEFAULT AS IDENTITY and advance sequences
    for table, pk_col in (("author", "author_id"), ("series", "series_id"), ("novel", "id")):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {pk_col} ADD GENERATED BY DEFAULT AS IDENTITY")
        op.execute(
            f"""
            SELECT setval(
                pg_get_serial_sequence('{table}', '{pk_col}'),
                GREATEST(COALESCE((SELECT MAX({pk_col}) FROM {table}), 0), 0) + 1,
                false
            )
            """
        )

    # (h) Materialize orphan novel.author_name rows as local authors
    op.execute(
        """
        INSERT INTO author (author_name, source, source_key)
        SELECT DISTINCT ON (lower(btrim(n.author_name)))
            btrim(n.author_name),
            'local',
            'name:' || lower(btrim(n.author_name))
          FROM novel n
         WHERE n.author_id IS NULL
           AND n.author_name IS NOT NULL
           AND btrim(n.author_name) <> ''
           AND btrim(n.author_name) <> '未知作者'
         ORDER BY lower(btrim(n.author_name)), n.id DESC
        ON CONFLICT (source, source_key) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE novel n
           SET author_id = a.author_id
          FROM author a
         WHERE n.author_id IS NULL
           AND n.author_name IS NOT NULL
           AND btrim(n.author_name) <> ''
           AND btrim(n.author_name) <> '未知作者'
           AND a.source = 'local'
           AND a.source_key = 'name:' || lower(btrim(n.author_name))
        """
    )

    # (i) Fold series_dead_letter into series.index_sync_* columns
    op.execute("ALTER TABLE series ADD COLUMN index_sync_failures INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE series ADD COLUMN index_sync_retired_at TIMESTAMPTZ")
    op.execute(
        """
        UPDATE series s
           SET index_sync_failures = sdl.consecutive_failures,
               index_sync_retired_at = sdl.retired_at
          FROM series_dead_letter sdl
         WHERE sdl.series_id = s.series_id
        """
    )
    op.execute(
        """
        CREATE INDEX ix_series_index_sync_retired_at
            ON series (index_sync_retired_at)
            WHERE index_sync_retired_at IS NOT NULL
        """
    )
    op.execute("DROP TABLE series_dead_letter")

    # (j) Backfill NULL create_time: series sibling -> same-source neighbor midpoint -> now()
    op.execute(
        """
        UPDATE novel n
           SET create_time = COALESCE(
               (
                   SELECT s.create_time
                     FROM novel s
                    WHERE s.series_id = n.series_id
                      AND n.series_id IS NOT NULL
                      AND s.create_time IS NOT NULL
                    ORDER BY
                        ABS(COALESCE(s.series_index, 0) - COALESCE(n.series_index, 0)),
                        ABS(s.id - n.id)
                    LIMIT 1
               ),
               (
                   SELECT CASE
                       WHEN p.create_time IS NOT NULL AND nx.create_time IS NOT NULL
                           THEN p.create_time + ((nx.create_time - p.create_time) / 2)
                       ELSE COALESCE(p.create_time, nx.create_time)
                   END
                   FROM (SELECT 1) AS _dummy
                   LEFT JOIN LATERAL (
                       SELECT create_time
                         FROM novel
                        WHERE source = n.source
                          AND create_time IS NOT NULL
                          AND id < n.id
                        ORDER BY id DESC
                        LIMIT 1
                   ) p ON true
                   LEFT JOIN LATERAL (
                       SELECT create_time
                         FROM novel
                        WHERE source = n.source
                          AND create_time IS NOT NULL
                          AND id > n.id
                        ORDER BY id ASC
                        LIMIT 1
                   ) nx ON true
               ),
               now()
           )
         WHERE n.create_time IS NULL
        """
    )
    op.execute("ALTER TABLE novel ALTER COLUMN create_time SET DEFAULT now()")
    op.execute("ALTER TABLE novel ALTER COLUMN create_time SET NOT NULL")
    op.execute("ALTER TABLE novel ADD COLUMN ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()")

    # (k) Rename SQL-keyword-colliding columns
    op.execute('ALTER TABLE novel RENAME COLUMN "like" TO likes')
    op.execute("ALTER TABLE novel RENAME COLUMN view TO views")
    op.execute("ALTER TABLE novel RENAME COLUMN text TO char_count")

    # (l) Replace 5-state integer has_epub with boolean (has_epub, file_missing)
    op.execute("DROP INDEX IF EXISTS ix_novel_missing_source")
    op.execute("ALTER TABLE novel ADD COLUMN file_missing BOOLEAN NOT NULL DEFAULT false")
    op.execute("UPDATE novel SET file_missing = true WHERE has_epub = 4")
    op.execute("ALTER TABLE novel ALTER COLUMN has_epub DROP DEFAULT")
    op.execute("ALTER TABLE novel ALTER COLUMN has_epub TYPE BOOLEAN USING (has_epub = 2)")
    op.execute("ALTER TABLE novel ALTER COLUMN has_epub SET DEFAULT false")
    op.execute("CREATE INDEX ix_novel_file_missing ON novel (id) WHERE file_missing")

    # (m) Drop redundant / dead columns
    op.execute("ALTER TABLE novel DROP COLUMN caption")
    op.execute("ALTER TABLE novel DROP COLUMN author_name")
    op.execute("ALTER TABLE novel DROP COLUMN series_name")

    # (n) Drop legacy negative-ID sequences
    for seq in _LEGACY_SEQUENCES:
        op.execute(f"DROP SEQUENCE IF EXISTS {seq}")

    # (o) Remove obsolete epub_stale_days setting
    op.execute("DELETE FROM setting WHERE key = 'epub_stale_days'")


def downgrade() -> None:
    # Recreate legacy sequences
    op.execute(_LOCAL_COORD_SEQUENCE_SQL)
    op.execute(_AUTHOR_EXT_ID_SEQUENCE_SQL)
    op.execute(_SERIES_EXT_ID_SEQUENCE_SQL)

    # Restore redundant / dead columns and backfill names from parent tables
    op.execute("ALTER TABLE novel ADD COLUMN caption TEXT")
    op.execute("ALTER TABLE novel ADD COLUMN author_name TEXT")
    op.execute("ALTER TABLE novel ADD COLUMN series_name TEXT")
    op.execute(
        """
        UPDATE novel n
           SET author_name = a.author_name
          FROM author a
         WHERE n.author_id = a.author_id
        """
    )
    op.execute(
        """
        UPDATE novel n
           SET series_name = s.series_name
          FROM series s
         WHERE n.series_id = s.series_id
        """
    )

    # Restore integer has_epub and drop file_missing
    op.execute("DROP INDEX IF EXISTS ix_novel_file_missing")
    op.execute("ALTER TABLE novel ALTER COLUMN has_epub DROP DEFAULT")
    op.execute(
        """
        ALTER TABLE novel
            ALTER COLUMN has_epub TYPE INTEGER
            USING (CASE WHEN file_missing THEN 4 WHEN has_epub THEN 2 ELSE 3 END)
        """
    )
    op.execute("ALTER TABLE novel ALTER COLUMN has_epub SET DEFAULT 0")
    op.execute("ALTER TABLE novel DROP COLUMN file_missing")
    op.execute(
        """
        CREATE INDEX ix_novel_missing_source
            ON novel (id)
            WHERE has_epub = 4 AND source = 'pixiv' AND id > 0
        """
    )

    # Restore SQL-keyword column names
    op.execute('ALTER TABLE novel RENAME COLUMN likes TO "like"')
    op.execute("ALTER TABLE novel RENAME COLUMN views TO view")
    op.execute("ALTER TABLE novel RENAME COLUMN char_count TO text")

    # Drop ingested_at and relax create_time
    op.execute("ALTER TABLE novel DROP COLUMN ingested_at")
    op.execute("ALTER TABLE novel ALTER COLUMN create_time DROP NOT NULL")
    op.execute("ALTER TABLE novel ALTER COLUMN create_time DROP DEFAULT")

    # Restore series_dead_letter table (ix_series_dead_letter_retired_at was dropped in 0003)
    op.execute(
        """
        CREATE TABLE series_dead_letter (
            series_id            BIGINT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error           TEXT,
            last_failed_at       TIMESTAMPTZ,
            retired_at           TIMESTAMPTZ
        )
        """
    )
    op.execute(
        """
        INSERT INTO series_dead_letter (series_id, consecutive_failures, retired_at)
        SELECT series_id, index_sync_failures, index_sync_retired_at
          FROM series
         WHERE index_sync_failures > 0 OR index_sync_retired_at IS NOT NULL
        """
    )
    op.execute("DROP INDEX IF EXISTS ix_series_index_sync_retired_at")
    op.execute("ALTER TABLE series DROP COLUMN index_sync_retired_at")
    op.execute("ALTER TABLE series DROP COLUMN index_sync_failures")

    # Drop identity properties
    for table, pk_col in (("novel", "id"), ("series", "series_id"), ("author", "author_id")):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {pk_col} DROP IDENTITY IF EXISTS")

    # Restore novel_author_id_fkey without ON DELETE SET NULL
    op.execute("ALTER TABLE novel DROP CONSTRAINT IF EXISTS novel_author_id_fkey")
    op.execute(
        """
        ALTER TABLE novel
            ADD CONSTRAINT novel_author_id_fkey
            FOREIGN KEY (author_id) REFERENCES author(author_id)
        """
    )
