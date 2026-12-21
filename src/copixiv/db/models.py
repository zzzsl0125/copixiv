"""SQLAlchemy ORM models for the copixiv database.

- ``novel.tags TEXT[]`` stores tags directly; full-text/substring and tag
  similarity search run exclusively in the in-process Rust engine
  (``copixiv_rs``), so PG keeps only constraint / maintenance indexes.
- ID columns are ``BIGINT``; timestamp columns are ``timestamptz``;
  ``task_history.arguments`` / ``result`` / ``progress`` and
  ``scheduled_task.params`` use native PostgreSQL ``JSONB``.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Enums (kept for repository-layer backward compatibility; columns store the
# plain string values, matching the design's TEXT + CHECK constraint).
# ---------------------------------------------------------------------------


class TagPreferenceORM(enum.StrEnum):
    favourite = "favourite"
    blocked = "blocked"


# ---------------------------------------------------------------------------
# ORM Models
# ---------------------------------------------------------------------------


class Author(Base):
    __tablename__ = "author"

    author_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    author_name: Mapped[str | None] = mapped_column(Text)
    last_update: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_special_follow: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("false"), nullable=False
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pixiv",
        server_default=sa_text("'pixiv'::text"),
    )
    source_key: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        Index(
            "ix_author_special_follow",
            "author_id",
            postgresql_where=sa_text("is_special_follow"),
        ),
        Index("ux_author_source_key", "source", "source_key", unique=True),
        Index("ix_author_source", "source"),
    )

    def __repr__(self) -> str:
        return f"<Author(id={self.author_id}, name='{self.author_name}')>"


class Series(Base):
    __tablename__ = "series"

    series_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    series_name: Mapped[str | None] = mapped_column(Text)
    author_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("author.author_id", ondelete="SET NULL")
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pixiv",
        server_default=sa_text("'pixiv'::text"),
    )
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    index_sync_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=sa_text("0"), nullable=False
    )
    index_sync_retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_series_author_id", "author_id"),
        Index("ux_series_source_key", "source", "source_key", unique=True),
        Index("ix_series_source", "source"),
        Index(
            "ix_series_index_sync_retired_at",
            "index_sync_retired_at",
            postgresql_where=sa_text("index_sync_retired_at IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<Series(id={self.series_id}, name='{self.series_name}')>"


class Novel(Base):
    __tablename__ = "novel"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("author.author_id", ondelete="SET NULL")
    )
    path: Mapped[str | None] = mapped_column(Text, unique=True)
    likes: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)
    views: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)
    char_count: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)
    series_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("series.series_id", ondelete="SET NULL"),
        nullable=True,
    )
    series_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    create_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    has_epub: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("false"), nullable=False
    )
    file_missing: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("false"), nullable=False
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=sa_text("'{}'::text[]")
    )
    is_favourite: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("false"), nullable=False
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pixiv",
        server_default=sa_text("'pixiv'::text"),
    )
    source_key: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        Index("ix_novel_author_id", "author_id", "id"),
        Index("ix_novel_series_id", "series_id", "id"),
        Index("ux_novel_source_key", "source", "source_key", unique=True),
        Index(
            "ix_novel_file_missing",
            "id",
            postgresql_where=sa_text("file_missing"),
        ),
        Index(
            "ix_novel_series_missing_index",
            "series_id",
            postgresql_where=sa_text("series_id IS NOT NULL AND series_index IS NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<Novel(id={self.id}, title='{self.title}')>"


class TagPreference(Base):
    __tablename__ = "tag_preference"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tag: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    preference: Mapped[str] = mapped_column(Text, nullable=False)
    sort_index: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "preference IN ('favourite', 'blocked')",
            name="ck_tag_preference_value",
        ),
    )


class Setting(Base):
    """Runtime settings key-value store (UI-changeable, survives restarts)."""

    __tablename__ = "setting"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)

    def __repr__(self) -> str:
        return f"<Setting(key={self.key!r}, value={self.value!r})>"


class TagAlias(Base):
    __tablename__ = "tag_alias"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("source", name="tag_alias_source_key"),
        CheckConstraint("source <> target", name="ck_tag_alias_distinct"),
        Index("ix_tag_alias_target", "target"),
    )

    def __repr__(self) -> str:
        return f"<TagAlias(source={self.source!r}, target={self.target!r})>"


class ScheduledTask(Base):
    __tablename__ = "scheduled_task"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    cron: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_text("false"), nullable=False
    )
    notify: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_text("true"), nullable=False
    )
    sort_index: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)


class TaskHistory(Base):
    __tablename__ = "task_history"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    task_func: Mapped[str | None] = mapped_column(Text, nullable=True)
    arguments: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    notify: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration: Mapped[float | None] = mapped_column(Float)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    progress: Mapped[Any | None] = mapped_column(JSONB)
    # No dedup index: repeated enqueues for the same ``task_func`` insert
    # separate pending rows and queue up (task ordering is the worker's job).

    __table_args__ = (
        Index(
            "ix_task_history_pending",
            "id",
            postgresql_where=sa_text("status = 'pending'"),
        ),
    )


class SourceConfig(Base):
    __tablename__ = "source_config"

    source: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=sa_text("true"), nullable=False
    )
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=sa_text("'{}'::jsonb"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sa_text("now()"), nullable=False
    )


class SourceCredential(Base):
    __tablename__ = "source_credential"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    secret: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    valid: Mapped[bool] = mapped_column(Boolean, default=True, server_default=sa_text("true"), nullable=False)
    sort_index: Mapped[int] = mapped_column(Integer, default=0, server_default=sa_text("0"), nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=sa_text("'{}'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sa_text("now()"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sa_text("now()"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("source", "name", name="uq_source_credential_source_name"),
        Index("ix_source_credential_source_sort", "source", "sort_index"),
        Index(
            "ux_source_credential_pixiv_follow",
            "source",
            unique=True,
            postgresql_where=sa_text("source = 'pixiv' AND ((meta ->> 'is_follow')::boolean IS TRUE)"),
        ),
    )


class FailedNovel(Base):
    __tablename__ = "failed_novel"
    # NOTE: deliberately NO ForeignKey.  The ingest pipeline downloads
    # BEFORE persisting (plan → download → persist), so a download failure
    # can occur for a novel that has never been written to ``novel`` —
    # such records must still be captured in the failure ledger.  Deleting
    # a novel cleans its ledger rows explicitly in the repository layer
    # (``SQLAlchemyNovelWriteRepository.delete`` / ``delete_many``).
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pixiv",
        server_default=sa_text("'pixiv'::text"),
    )
    source_key: Mapped[str] = mapped_column(Text, nullable=False)
    novel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text)
    failed_times: Mapped[int] = mapped_column(Integer, default=1, server_default=sa_text("1"), nullable=False)
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    extra: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ux_failed_novel_source_key", "source", "source_key", unique=True),
        Index(
            "ix_failed_novel_novel_id",
            "novel_id",
            postgresql_where=sa_text("novel_id IS NOT NULL"),
        ),
    )


class SearchHistory(Base):
    __tablename__ = "search_history"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    display_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (UniqueConstraint("type", "value", name="uq_search_history_type_value"),)
