"""Task repository — history and scheduled tasks."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.orm import Session

from copixiv.db import models
from copixiv.db.base import delete_by_id, reorder_rows, update_attrs

_TERMINAL_STATUSES: tuple[str, ...] = ("success", "failed", "interrupted", "cancelled")


class SQLAlchemyTaskRepository:
    """Repository for task history and scheduled tasks."""

    def __init__(self, session: Session):
        self.session = session

    # -- task history ------------------------------------------------------

    def add_task(
        self,
        name: str,
        arguments: dict,
        task_func: str,
        *,
        notify: bool | None = None,
    ) -> int:
        """Insert a pending history row under *name* (display) + *task_func*.

        *task_func* is the registered function name, kept for history/audit.
        There is no dedup index: repeated enqueues insert separate pending
        rows (the queue ordering is the worker's job).
        """
        task = models.TaskHistory(
            name=name,
            task_func=task_func,
            arguments=arguments,
            notify=notify,
            status="pending",
            # timestamptz — store an aware UTC datetime (not an ISO string).
            start_time=datetime.now(UTC),
        )
        self.session.add(task)
        self.session.flush()
        return task.id

    def update_task(
        self,
        task_id: int,
        status: str | None,
        result: dict[str, Any] | None = None,
        duration: float | None = None,
        progress: Any | None = None,
    ) -> None:
        """Update one history row; ``status=None`` means "progress only"."""
        task = self.session.get(models.TaskHistory, task_id)
        if task is not None:
            if status is not None:
                task.status = status
            if status in ("success", "failed", "interrupted", "cancelled"):
                task.end_time = datetime.now(UTC)
            if result is not None:
                task.result = result
            if progress is not None:
                task.progress = progress
            if duration is not None:
                task.duration = duration

    def cancel_pending(self, task_id: int) -> bool:
        """Atomically transition a pending task row to ``cancelled``."""
        now = datetime.now(UTC)
        cancelled_id = self.session.execute(
            update(models.TaskHistory)
            .where(
                models.TaskHistory.id == task_id,
                models.TaskHistory.status == "pending",
            )
            .values(
                status="cancelled",
                end_time=now,
                result={"summary": "任务已手动取消"},
            )
            .returning(models.TaskHistory.id)
        ).scalar_one_or_none()
        return cancelled_id is not None

    def get_task_status(
        self,
        task_id: int,
    ) -> tuple[str, str | None, Any] | None:
        """Return ``(status, task_func, arguments)`` for *task_id*, or ``None``."""
        row = self.session.get(models.TaskHistory, task_id)
        if row is None:
            return None
        return row.status, row.task_func, row.arguments

    def claim_next_pending(
        self,
        task_funcs: Sequence[str] | None = None,
        exclude_funcs: Sequence[str] | None = None,
    ) -> tuple[int, str, str | None, dict[str, Any] | None, bool | None] | None:
        """Atomically claim the oldest pending row (``pending -> running``) for one lane.

        Uses ``FOR UPDATE SKIP LOCKED`` + ``WHERE status = 'pending'`` CAS so concurrent
        ``cancel_pending`` can never race with worker pickup.
        """
        subq = (
            select(models.TaskHistory.id)
            .where(models.TaskHistory.status == "pending")
            .order_by(models.TaskHistory.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if task_funcs is not None:
            subq = subq.where(models.TaskHistory.task_func.in_(task_funcs))
        if exclude_funcs:
            subq = subq.where(
                models.TaskHistory.task_func.is_(None) | models.TaskHistory.task_func.not_in(exclude_funcs)
            )

        row = self.session.execute(
            update(models.TaskHistory)
            .where(
                models.TaskHistory.id == subq.scalar_subquery(),
                models.TaskHistory.status == "pending",
            )
            .values(status="running")
            .returning(
                models.TaskHistory.id,
                models.TaskHistory.name,
                models.TaskHistory.task_func,
                models.TaskHistory.arguments,
                models.TaskHistory.notify,
            )
        ).one_or_none()
        if row is None:
            return None
        return (int(row[0]), str(row[1]), row[2], row[3], row[4])

    def get_history_rows(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """History rows **without** the log payload, plus a ``has_log`` flag."""
        result_obj = models.TaskHistory.result
        stmt = (
            select(
                models.TaskHistory.id,
                models.TaskHistory.name,
                models.TaskHistory.task_func,
                models.TaskHistory.arguments,
                models.TaskHistory.status,
                models.TaskHistory.start_time,
                models.TaskHistory.end_time,
                models.TaskHistory.duration,
                result_obj.op("-")("log").label("result"),
                func.coalesce(result_obj.has_key("log"), False).label("has_log"),
                models.TaskHistory.progress,
            )
            .order_by(models.TaskHistory.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = self.session.execute(stmt).all()
        return [dict(row._mapping) for row in rows]

    def get_task_log(self, task_id: int) -> str | None:
        """Return just the stored log text for one row (``None`` if none)."""
        log = self.session.execute(
            select(models.TaskHistory.result["log"]).where(models.TaskHistory.id == task_id)
        ).scalar()
        return log if isinstance(log, str) else None

    def find_active_task_id(
        self,
        *,
        name: str,
        task_func: str,
        statuses: Sequence[str] = ("pending", "running"),
    ) -> int | None:
        """Return the oldest active task history id matching *(name, task_func)*, or ``None``."""
        found = self.session.execute(
            select(models.TaskHistory.id)
            .where(
                models.TaskHistory.name == name,
                models.TaskHistory.task_func == task_func,
                models.TaskHistory.status.in_(tuple(statuses)),
            )
            .order_by(models.TaskHistory.id)
            .limit(1)
        ).scalar_one_or_none()
        return int(found) if found is not None else None

    def prune_history(
        self,
        *,
        log_retention_days: int = 30,
        row_retention_days: int = 90,
        keep_min_rows: int = 500,
    ) -> tuple[int, int]:
        """Strip aged logs and delete expired terminal history rows.

        Returns ``(logs_stripped, rows_deleted)``. Only terminal rows are modified,
        and the newest *keep_min_rows* rows (by ``id``) are never deleted.
        """
        now = datetime.now(UTC)
        log_cutoff = now - timedelta(days=log_retention_days)
        row_cutoff = now - timedelta(days=row_retention_days)
        effective_ts = func.coalesce(models.TaskHistory.end_time, models.TaskHistory.start_time)

        result_obj = models.TaskHistory.result
        strip_res = self.session.execute(
            update(models.TaskHistory)
            .where(
                models.TaskHistory.status.in_(_TERMINAL_STATUSES),
                effective_ts < log_cutoff,
                result_obj.is_not(None),
                result_obj.has_key("log"),
            )
            .values(result=result_obj.op("-")("log"))
        )
        logs_stripped = int(cast(CursorResult[Any], strip_res).rowcount or 0)

        cutoff_id: int | None = None
        if keep_min_rows > 0:
            cutoff_id = self.session.execute(
                select(models.TaskHistory.id)
                .order_by(models.TaskHistory.id.desc())
                .offset(keep_min_rows)
                .limit(1)
            ).scalar_one_or_none()
            if cutoff_id is None:
                return logs_stripped, 0

        del_stmt = delete(models.TaskHistory).where(
            models.TaskHistory.status.in_(_TERMINAL_STATUSES),
            effective_ts < row_cutoff,
        )
        if cutoff_id is not None:
            del_stmt = del_stmt.where(models.TaskHistory.id <= cutoff_id)
        del_res = self.session.execute(del_stmt)
        rows_deleted = int(cast(CursorResult[Any], del_res).rowcount or 0)
        return logs_stripped, rows_deleted

    def count_history(self) -> int:
        return int(self.session.execute(select(func.count()).select_from(models.TaskHistory)).scalar_one())

    # -- scheduled tasks ----------------------------------------------------

    def get_scheduled_tasks(self) -> Sequence[models.ScheduledTask]:
        stmt = select(models.ScheduledTask).order_by(models.ScheduledTask.sort_index)
        return list(self.session.execute(stmt).scalars().all())

    def get_scheduled_task(self, task_id: int) -> models.ScheduledTask | None:
        return self.session.get(models.ScheduledTask, task_id)

    def create_scheduled(self, task_data: dict) -> models.ScheduledTask:
        task = models.ScheduledTask(**task_data)
        self.session.add(task)
        self.session.flush()
        return task

    def update_scheduled(self, task_id: int, task_data: dict) -> models.ScheduledTask | None:
        return update_attrs(
            self.session,
            models.ScheduledTask,
            task_id,
            task_data,
            allow_none_fields=("params",),
        )

    def delete_scheduled(self, task_id: int) -> bool:
        return delete_by_id(self.session, models.ScheduledTask, task_id)

    def reorder_scheduled(self, ids: list[int]) -> int:
        return reorder_rows(self.session, models.ScheduledTask, "sort_index", ids)
