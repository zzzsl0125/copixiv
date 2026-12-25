"""Task manager facade and 4-lane queue worker."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.features.system.service import resolve_export_retention_hours
from copixiv.log import logger
from copixiv.storage.orphan_cleanup import EXPORT_FILE_PREFIX
from copixiv.tasks.history_repo import SQLAlchemyTaskRepository

from .cron import CronTicker, call_on_loop
from .executor import TaskExecutor, TaskHistoryRecorder
from .registry import ALL_LANES, TaskLane, TaskSpec, discover_tasks, get_spec, task_names_for_lane

_EXPORTS_SWEEP_INTERVAL_SECONDS = 3600.0


def _sweep_expired_exports_sync(exports_dir: Path, max_age_seconds: int) -> int:
    """Remove expired ``batch_export_*.zip`` files older than *max_age_seconds*."""
    if not exports_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for entry in exports_dir.glob(f"{EXPORT_FILE_PREFIX}*.zip"):
        try:
            if entry.is_file() and (now - entry.stat().st_mtime) > max_age_seconds:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            logger.exception("定期清理过期导出文件失败: {}", entry)
    return removed


@dataclass
class _PendingTask:
    """Snapshot of one claimed task row (atomically transitioned to ``running``)."""

    task_id: int
    name: str
    task_func: str | None
    arguments: dict[str, Any] | None
    notify: bool | None = None


@dataclass(frozen=True)
class ExportTaskInfo:
    """Export task metadata looked up via :meth:`TaskManagerSystem.get_export_info`."""

    task_id: int
    status: str
    task_func: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)

    @property
    def zip_name(self) -> str | None:
        raw = self.arguments.get("zip_name")
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped:
                return stripped
        return None


class TaskManagerSystem:
    """Manages background tasks and scheduled cron jobs."""

    def __init__(
        self,
        session_factory,
        file_storage=None,
        image_downloader=None,
        config=None,
        notifier=None,
        source_registry=None,
        source_service=None,
        http_manager=None,
    ):
        discover_tasks()

        self._session_factory = session_factory
        self._notifier = notifier
        self._exports_dir = Path(config.exports_dir if config is not None else "./runtime/exports")

        self._recorder = TaskHistoryRecorder(session_factory)
        self._executor = TaskExecutor(
            session_factory,
            deps={
                "file_storage": file_storage,
                "image_downloader": image_downloader,
                "backup_dir": (config.backup_dir if config is not None else "./runtime/backups"),
                "exports_dir": str(self._exports_dir),
                "source_registry": source_registry,
                "source_service": source_service,
                "http_manager": http_manager,
            },
        )
        self._ticker = CronTicker(session_factory)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: dict[TaskLane, asyncio.Event] = {}
        self._worker_tasks: list[asyncio.Task] = []
        self._exports_sweep_task: asyncio.Task | None = None
        self._state_lock = threading.Lock()
        self._active_tasks: dict[int, asyncio.Task[Any]] = {}
        self._cancel_events: dict[int, threading.Event] = {}
        self._cancelled_ids: set[int] = set()
        self._stopping = False
        self._started = False

    async def start(self) -> None:
        """Recover stale rows off-loop, start 4-lane workers, cron ticker, and maintenance sweep."""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._wake = {lane: asyncio.Event() for lane in ALL_LANES}
        with self._state_lock:
            self._active_tasks.clear()
            self._cancel_events.clear()
            self._cancelled_ids.clear()
        self._stopping = False

        await asyncio.to_thread(self._recorder.recover_stale)
        # Signal all lanes once at boot to drain any rows enqueued before start().
        for ev in self._wake.values():
            ev.set()
        self._worker_tasks = [asyncio.create_task(self._worker_loop(lane)) for lane in ALL_LANES]
        self._exports_sweep_task = asyncio.create_task(self._exports_cleanup_loop())
        await self._ticker.start(self._run_cron)
        self._started = True
        logger.info(
            "TaskManagerSystem started — {} queue lanes ({}) running, cron jobs loaded.",
            len(ALL_LANES),
            "/".join(ALL_LANES),
        )

    async def stop(self) -> None:
        """Stop the cron ticker, cancel active tasks/threads, workers, and export sweep."""
        self._stopping = True
        self._loop = None
        await self._ticker.stop()

        with self._state_lock:
            active = list(self._active_tasks.values())
            for cancel_ev in self._cancel_events.values():
                cancel_ev.set()

        workers, self._worker_tasks = self._worker_tasks, []
        sweep_task, self._exports_sweep_task = self._exports_sweep_task, None

        for ev in self._wake.values():
            ev.set()
        for task in active:
            task.cancel()
        for worker in workers:
            worker.cancel()
        if sweep_task is not None:
            sweep_task.cancel()

        for task in active:
            with suppress(asyncio.CancelledError):
                await task
        for worker in workers:
            with suppress(asyncio.CancelledError):
                await worker
        if sweep_task is not None:
            with suppress(asyncio.CancelledError):
                await sweep_task

        with self._state_lock:
            self._active_tasks.clear()
            self._cancel_events.clear()
            self._cancelled_ids.clear()
        self._started = False
        logger.info("TaskManagerSystem stopped.")

    def _sweep_exports_once(self) -> int:
        with self._session_factory() as session:
            retention_hours = resolve_export_retention_hours(session)
        return _sweep_expired_exports_sync(self._exports_dir, retention_hours * 3600)

    def _prune_history_once(self) -> tuple[int, int]:
        with self._session_factory() as session:
            logs_stripped, rows_deleted = SQLAlchemyTaskRepository(session).prune_history()
            if logs_stripped or rows_deleted:
                session.commit()
            return logs_stripped, rows_deleted

    async def _exports_cleanup_loop(self) -> None:
        """Periodically sweep expired export archives and prune aged task history."""
        while not self._stopping:
            try:
                removed = await asyncio.to_thread(self._sweep_exports_once)
                if removed:
                    logger.info("定期清理过期导出包: 删除 {} 个文件", removed)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("定期清理过期导出包失败")
            try:
                logs_stripped, rows_deleted = await asyncio.to_thread(self._prune_history_once)
                if logs_stripped or rows_deleted:
                    logger.info(
                        "定期清理任务历史: 移除日志 {} 条，删除记录 {} 条",
                        logs_stripped,
                        rows_deleted,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("定期清理任务历史失败")
            await asyncio.sleep(_EXPORTS_SWEEP_INTERVAL_SECONDS)

    async def _worker_loop(self, lane: TaskLane) -> None:
        """Pure event-driven worker draining pending rows for one queue lane."""
        event = self._wake[lane]
        while not self._stopping:
            await event.wait()
            event.clear()
            if self._stopping:
                break
            try:
                while not self._stopping:
                    pending = await asyncio.to_thread(
                        self._claim_next_pending,
                        lane,
                    )
                    if pending is None:
                        break
                    await self._run_pending(pending)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Task worker iteration failed (%s lane) — waiting for next wakeup.",
                    lane,
                )

    def _claim_next_pending(self, lane: TaskLane) -> _PendingTask | None:
        """Atomically claim the oldest pending row (``pending -> running``) for *lane*."""
        with self._session_factory() as session:
            repo = SQLAlchemyTaskRepository(session)
            if lane != "general":
                lane_names = list(task_names_for_lane(lane))
                if not lane_names:
                    return None
                claimed = repo.claim_next_pending(task_funcs=lane_names)
            else:
                dedicated_names: list[str] = []
                for other_lane in ALL_LANES:
                    if other_lane != "general":
                        dedicated_names.extend(task_names_for_lane(other_lane))
                claimed = repo.claim_next_pending(exclude_funcs=dedicated_names)
            if claimed is None:
                return None
            session.commit()
            task_id, name, task_func, arguments, notify = claimed
            return _PendingTask(
                task_id=task_id,
                name=name,
                task_func=task_func,
                arguments=arguments,
                notify=notify,
            )

    async def _run_pending(self, pending: _PendingTask) -> None:
        """Resolve, parse and execute one claimed history row."""
        spec = get_spec(pending.task_func) if pending.task_func else None
        if spec is None:
            summary = f"未知任务函数：{pending.task_func or '(空)'}"
            logger.error(
                "Task '{}' (id={}) cannot run: {}",
                pending.name,
                pending.task_id,
                summary,
            )
            with self._state_lock:
                self._cancelled_ids.discard(pending.task_id)
            await self._recorder.update(
                pending.task_id,
                "failed",
                result={"summary": summary},
            )
            return

        params = {} if pending.arguments is None else pending.arguments
        if not isinstance(params, dict):
            summary = "任务参数格式无效：arguments 必须是 JSON 对象"
            logger.error(
                "Task '{}' (id={}) cannot run: {}",
                pending.name,
                pending.task_id,
                summary,
            )
            with self._state_lock:
                self._cancelled_ids.discard(pending.task_id)
            await self._recorder.update(
                pending.task_id,
                "failed",
                result={"summary": summary},
            )
            return

        cancel_event = threading.Event()
        task = asyncio.create_task(
            self._executor.run_and_record(
                spec,
                params,
                pending.task_id,
                recorder=self._recorder,
                notifier=self._notifier,
                notify=pending.notify,
                is_user_cancelled=self._is_user_cancelled,
                cancel_event=cancel_event,
                already_running=True,
                display_name=pending.name,
            )
        )
        with self._state_lock:
            self._active_tasks[pending.task_id] = task
            self._cancel_events[pending.task_id] = cancel_event
            pre_cancelled = pending.task_id in self._cancelled_ids
        if pre_cancelled:
            cancel_event.set()
            task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            if self._stopping:
                raise
            logger.info(
                "Task '{}' (id={}) cancelled by user.",
                pending.name,
                pending.task_id,
            )
        finally:
            cancel_event.set()
            with self._state_lock:
                self._active_tasks.pop(pending.task_id, None)
                self._cancel_events.pop(pending.task_id, None)
                self._cancelled_ids.discard(pending.task_id)

    def _is_user_cancelled(self, task_id: int) -> bool:
        with self._state_lock:
            return task_id in self._cancelled_ids

    def _wake_worker(self, lane: TaskLane) -> None:
        """Wake the worker for *lane* from sync code (loop thread or threadpool)."""
        event = self._wake.get(lane)
        if event is not None:
            call_on_loop(self._loop, event.set)

    def reload_cron_jobs(self) -> None:
        """Reload cron entries from the database (no ticker restart)."""
        self._ticker.reload_cron_jobs(self._run_cron)

    def _run_cron(
        self,
        display_name: str,
        func_name: str,
        params: dict | None = None,
        *,
        notify: bool | None = None,
    ) -> int:
        """Enqueue a cron-triggered run unless an identical run is already active."""
        with self._session_factory() as session:
            active_id = SQLAlchemyTaskRepository(session).find_active_task_id(
                name=display_name,
                task_func=func_name,
                statuses=("pending", "running"),
            )
        if active_id is not None:
            logger.warning(
                "Cron task '{}' skipped — previous run (id={}) still active.",
                display_name,
                active_id,
            )
            return active_id
        return self.run_scheduled(display_name, func_name, params, notify=notify)

    def run_task(
        self,
        name: str,
        params: dict | None = None,
        *,
        notify: bool | None = None,
    ) -> int:
        """Enqueue a registered task for background execution."""
        spec = get_spec(name)
        if spec is None:
            raise ValidationError(f"Unknown task function: {name}")
        return self._enqueue(name, spec, params, notify=notify)

    def _enqueue(
        self,
        name: str,
        spec: TaskSpec,
        params: dict | None,
        *,
        notify: bool | None = None,
    ) -> int:
        """Insert the history row and wake the target lane worker."""
        task_id = self._recorder.enqueue(name, params or {}, spec.name, notify=notify)
        self._wake_worker(spec.lane)
        return task_id

    def run_scheduled(
        self,
        display_name: str,
        func_name: str,
        params: dict | None = None,
        *,
        notify: bool | None = None,
    ) -> int:
        """Enqueue a scheduled-task run by display name + function name."""
        spec = get_spec(func_name)
        if spec is None:
            raise ValidationError(f"Unknown task function: {func_name}")
        return self._enqueue(display_name, spec, params, notify=notify)

    def run_task_now(self, task_id: int) -> int:
        """Look up a scheduled task by DB id and run it immediately."""
        with self._session_factory() as session:
            repo = SQLAlchemyTaskRepository(session)
            task = repo.get_scheduled_task(task_id)
            if task is None:
                raise NotFoundError(f"Scheduled task id={task_id} not found.")
            display_name = task.name
            func_name = task.task
            params = task.params or {}
            notify = bool(task.notify)
            pending_id = repo.find_active_task_id(
                name=display_name,
                task_func=func_name,
                statuses=("pending",),
            )
        if pending_id is not None:
            logger.info(
                "Scheduled task '{}' already pending (id={}) — skipping duplicate enqueue.",
                display_name,
                pending_id,
            )
            return pending_id
        return self.run_scheduled(display_name, func_name, params, notify=notify)

    def cancel_task(self, task_id: int) -> str:
        """Atomically cancel a pending or running background task by *task_id*."""
        with self._state_lock:
            active = self._active_tasks.get(task_id)
            cancel_ev = self._cancel_events.get(task_id)
            if active is not None and not active.done():
                self._cancelled_ids.add(task_id)
                if cancel_ev is not None:
                    cancel_ev.set()
                call_on_loop(self._loop, active.cancel)
                return "cancelling"

        with self._session_factory() as session:
            repo = SQLAlchemyTaskRepository(session)
            if repo.cancel_pending(task_id):
                session.commit()
                return "cancelled"
            status_row = repo.get_task_status(task_id)
        if status_row is None:
            raise NotFoundError(f"Task {task_id} not found")

        status = status_row[0]
        if status == "running":
            with self._state_lock:
                self._cancelled_ids.add(task_id)
                active = self._active_tasks.get(task_id)
                cancel_ev = self._cancel_events.get(task_id)
                if cancel_ev is not None:
                    cancel_ev.set()
                if active is not None and not active.done():
                    call_on_loop(self._loop, active.cancel)
            return "cancelling"
        return status

    def get_export_info(self, task_id: int) -> ExportTaskInfo | None:
        """Return metadata for an export task row (used by routes/batch)."""
        with self._session_factory() as session:
            status_row = SQLAlchemyTaskRepository(session).get_task_status(task_id)
        if status_row is None:
            return None
        status, task_func, raw_args = status_row
        parsed_args = raw_args if isinstance(raw_args, dict) else {}
        return ExportTaskInfo(
            task_id=task_id,
            status=status,
            task_func=task_func,
            arguments=parsed_args,
        )
