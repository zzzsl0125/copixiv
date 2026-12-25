"""Layer 2 DB tests: TaskManagerSystem queue lanes, stale recovery, invalid args, and shutdown."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import BackgroundTasks
from pydantic import BaseModel
from sqlalchemy import select

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import TaskResult
from copixiv.db import models
from copixiv.db.uow import SqlUnitOfWork
from copixiv.storage.file_storage import FileStorage
from copixiv.tasks import api as task_api
from copixiv.tasks import registry
from copixiv.tasks.batch import BatchExportArgs, batch_export
from copixiv.tasks.cron import CRON_TIMEZONE
from copixiv.tasks.executor import TaskContext
from copixiv.tasks.history_repo import SQLAlchemyTaskRepository
from copixiv.tasks.manager import TaskManagerSystem
from copixiv.tasks.schemas import ScheduledTaskCreate, ScheduledTaskUpdate


class _EchoArgs(BaseModel):
    value: str = "hi"


@pytest.mark.asyncio
async def test_task_manager_recovers_stale_runs_both_lanes_and_records_invalid_rows(
    committed_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    executed: list[tuple[str, str]] = []
    done_event = asyncio.Event()

    @registry.register("_test_fetch_lane", args=_EchoArgs, lane="fetch")
    async def _fetch_task(args: _EchoArgs, ctx: TaskContext):
        del ctx
        executed.append(("fetch", args.value))
        if len(executed) >= 2:
            done_event.set()
        return TaskResult(summary=f"fetch:{args.value}")

    @registry.register("_test_general_lane", args=_EchoArgs, lane="general")
    async def _general_task(args: _EchoArgs, ctx: TaskContext):
        del ctx
        executed.append(("general", args.value))
        if len(executed) >= 2:
            done_event.set()
        return TaskResult(summary=f"general:{args.value}")

    monkeypatch.setitem(registry._registry, "_test_fetch_lane", registry._registry["_test_fetch_lane"])
    monkeypatch.setitem(registry._registry, "_test_general_lane", registry._registry["_test_general_lane"])

    # Seed two stale rows (should become interrupted on start)
    now = datetime.now(UTC)
    with committed_session_factory() as session:
        stale_pending = models.TaskHistory(
            name="stale_p",
            task_func="_test_general_lane",
            arguments={},
            status="pending",
            start_time=now,
        )
        stale_running = models.TaskHistory(
            name="stale_r",
            task_func="_test_fetch_lane",
            arguments={},
            status="running",
            start_time=now,
        )
        session.add_all([stale_pending, stale_running])
        session.commit()
        stale_ids = [stale_pending.id, stale_running.id]

    mgr = TaskManagerSystem(committed_session_factory)
    await mgr.start()
    try:
        with committed_session_factory() as session:
            for sid in stale_ids:
                row = session.get(models.TaskHistory, sid)
                assert row is not None
                assert row.status == "interrupted"

        # Insert a non-dict arguments row and an unknown func row after start, then enqueue valid tasks
        with committed_session_factory() as session:
            bad_args = models.TaskHistory(
                name="bad_args",
                task_func="_test_general_lane",
                arguments=["not-a-dict"],  # type: ignore[arg-type]
                status="pending",
                start_time=now,
            )
            unknown_fn = models.TaskHistory(
                name="unknown_fn",
                task_func="no_such_task_xyz",
                arguments={},
                status="pending",
                start_time=now,
            )
            session.add_all([bad_args, unknown_fn])
            session.commit()
            bad_args_id, unknown_id = bad_args.id, unknown_fn.id

        fetch_id = mgr.run_task("_test_fetch_lane", {"value": "A"})
        general_id = mgr.run_task("_test_general_lane", {"value": "B"})

        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        # Wait briefly until both rows persist terminal status
        for _ in range(50):
            with committed_session_factory() as session:
                statuses = [
                    session.get(models.TaskHistory, tid).status
                    for tid in (bad_args_id, unknown_id, fetch_id, general_id)
                ]
                if all(s in ("success", "failed") for s in statuses):
                    break
            await asyncio.sleep(0.05)

        with committed_session_factory() as session:
            assert session.get(models.TaskHistory, bad_args_id).status == "failed"
            assert session.get(models.TaskHistory, unknown_id).status == "failed"
            r_fetch = session.get(models.TaskHistory, fetch_id)
            r_general = session.get(models.TaskHistory, general_id)
            assert r_fetch.status == "success"
            assert r_fetch.result["summary"] == "fetch:A"
            assert r_general.status == "success"
            assert r_general.result["summary"] == "general:B"
    finally:
        await mgr.stop()
        assert mgr._started is False


@pytest.mark.asyncio
async def test_batch_export_progress(
    committed_session_factory,
    tmp_path: Path,
):
    now = datetime.now(UTC)

    storage = FileStorage(str(tmp_path / "download"))
    exports_dir = tmp_path / "exports"
    p_ok = tmp_path / "download" / "0000" / "OK4_4.txt"
    p_ok.parent.mkdir(parents=True, exist_ok=True)
    p_ok.write_text("hello export", encoding="utf-8")
    with committed_session_factory() as session:
        session.add(
            models.Novel(
                id=4,
                title="OK4",
                path=str(p_ok),
                has_epub=False,
                file_missing=False,
                source="pixiv",
                source_key="4",
                create_time=now,
            )
        )
        th_export = models.TaskHistory(name="exp", task_func="batch_export", status="running", start_time=now)
        session.add(th_export)
        session.commit()
        exp_id = th_export.id

    ctx_exp = TaskContext(
        uow=SqlUnitOfWork(committed_session_factory),
        session_factory=committed_session_factory,
        file_storage=storage,
        exports_dir=str(exports_dir),
        task_id=exp_id,
    )
    res_exp = await batch_export(BatchExportArgs(novel_ids=[4], zip_name="top.zip"), ctx_exp)
    assert "批量导出完成" in res_exp.summary
    assert (exports_dir / f"batch_export_{exp_id}.zip").is_file()
    with committed_session_factory() as session:
        assert session.get(models.TaskHistory, exp_id).progress is not None

    # 3. batch_export raises NotFoundError and leaves no 0-byte zip when all files are missing
    from copixiv.core.exceptions import NotFoundError

    p_ok.unlink()
    with committed_session_factory() as session:
        th_empty = models.TaskHistory(
            name="exp_empty", task_func="batch_export", status="running", start_time=now
        )
        session.add(th_empty)
        session.commit()
        empty_id = th_empty.id

    ctx_empty = TaskContext(
        uow=SqlUnitOfWork(committed_session_factory),
        session_factory=committed_session_factory,
        file_storage=storage,
        exports_dir=str(exports_dir),
        task_id=empty_id,
    )
    with pytest.raises(NotFoundError, match="未找到可下载的有效文件"):
        await batch_export(BatchExportArgs(novel_ids=[4], zip_name="empty.zip"), ctx_empty)
    assert not (exports_dir / f"batch_export_{empty_id}.zip").exists()


@pytest.mark.asyncio
async def test_task_manager_cancel_pending_running_and_get_export_info(
    committed_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    started = asyncio.Event()
    follow_done = asyncio.Event()

    @registry.register("_test_cancel_slow", lane="general", notify=False)
    async def _slow(ctx: TaskContext):
        del ctx
        started.set()
        await asyncio.sleep(30)
        return TaskResult(summary="never")

    @registry.register("_test_cancel_followup", lane="general", notify=False)
    async def _followup(ctx: TaskContext):
        del ctx
        follow_done.set()
        return TaskResult(summary="followup-ok")

    monkeypatch.setitem(registry._registry, "_test_cancel_slow", registry._registry["_test_cancel_slow"])
    monkeypatch.setitem(
        registry._registry, "_test_cancel_followup", registry._registry["_test_cancel_followup"]
    )

    now = datetime.now(UTC)
    with committed_session_factory() as session:
        exp_row = models.TaskHistory(
            name="exp",
            task_func="batch_export",
            arguments={"zip_name": "top.zip"},
            status="success",
            start_time=now,
        )
        pending_row = models.TaskHistory(
            name="pending_cancel",
            task_func="_test_cancel_followup",
            arguments={},
            status="pending",
            start_time=now,
        )
        session.add_all([exp_row, pending_row])
        session.commit()
        exp_id = exp_row.id
        pending_id = pending_row.id

    mgr = TaskManagerSystem(committed_session_factory)

    # 1. get_export_info parses zip_name & returns None for unknown ID
    info = mgr.get_export_info(exp_id)
    assert info is not None
    assert info.zip_name == "top.zip"
    assert mgr.get_export_info(999_999_999) is None

    # 2. cancel_task cancels a pending DB row before worker picks it up
    assert mgr.cancel_task(pending_id) == "cancelled"
    with committed_session_factory() as session:
        assert session.get(models.TaskHistory, pending_id).status == "cancelled"

    # 3. cancel_task interrupts a live running task without breaking the lane worker loop
    await mgr.start()
    try:
        slow_id = mgr.run_task("_test_cancel_slow")
        await asyncio.wait_for(started.wait(), timeout=5.0)
        assert mgr.cancel_task(slow_id) == "cancelling"

        followup_id = mgr.run_task("_test_cancel_followup")
        await asyncio.wait_for(follow_done.wait(), timeout=5.0)

        for _ in range(50):
            with committed_session_factory() as session:
                s_slow = session.get(models.TaskHistory, slow_id).status
                s_next = session.get(models.TaskHistory, followup_id).status
                if s_slow == "cancelled" and s_next == "success":
                    break
            await asyncio.sleep(0.05)

        with committed_session_factory() as session:
            r_slow = session.get(models.TaskHistory, slow_id)
            r_next = session.get(models.TaskHistory, followup_id)
            assert r_slow.status == "cancelled"
            assert r_slow.result["summary"] == "任务已手动取消"
            assert r_next.status == "success"
            assert r_next.result["summary"] == "followup-ok"
    finally:
        await mgr.stop()


class _FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def send_task_result(
        self,
        task_name: str,
        status: str,
        duration: float | None = None,
        error: str | None = None,
        result: TaskResult | None = None,
    ) -> None:
        self.calls.append(
            {
                "task_name": task_name,
                "status": status,
                "duration": duration,
                "error": error,
                "result": result,
            }
        )


@pytest.mark.asyncio
async def test_scheduled_notify_override_propagates_through_run_task_now_and_cron_ticker(
    committed_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    async def _quiet_default_true(ctx: TaskContext) -> TaskResult:
        del ctx
        return TaskResult(summary="default-true-ok")

    async def _loud_default_false(ctx: TaskContext) -> TaskResult:
        del ctx
        return TaskResult(summary="default-false-ok")

    monkeypatch.setitem(
        registry._registry,
        "_test_notify_default_true",
        registry.TaskSpec(
            name="_test_notify_default_true",
            description="",
            func=_quiet_default_true,
            lane="general",
            notify=True,
        ),
    )
    monkeypatch.setitem(
        registry._registry,
        "_test_notify_default_false",
        registry.TaskSpec(
            name="_test_notify_default_false",
            description="",
            func=_loud_default_false,
            lane="general",
            notify=False,
        ),
    )

    with committed_session_factory() as session:
        sched_suppress = models.ScheduledTask(
            name="Quiet Default-True",
            task="_test_notify_default_true",
            cron="0 3 1 1 *",
            is_enabled=True,
            notify=False,
            sort_index=0,
        )
        sched_force = models.ScheduledTask(
            name="Loud Default-False",
            task="_test_notify_default_false",
            cron="0 3 1 1 *",
            is_enabled=True,
            notify=True,
            sort_index=1,
        )
        session.add_all([sched_suppress, sched_force])
        session.commit()
        sched_suppress_id = sched_suppress.id
        sched_force_id = sched_force.id

    async def _wait_for_history_count(expected_count: int) -> list[models.TaskHistory]:
        for _ in range(100):
            with committed_session_factory() as session:
                rows = list(
                    session.execute(select(models.TaskHistory).order_by(models.TaskHistory.id)).scalars()
                )
                if (
                    len(rows) >= expected_count
                    and all(r.status == "success" for r in rows)
                    and not mgr._active_tasks
                ):
                    return rows
            await asyncio.sleep(0.05)
        raise AssertionError(f"Timed out waiting for {expected_count} completed task_history rows")

    notifier = _FakeNotifier()
    mgr = TaskManagerSystem(committed_session_factory, notifier=notifier)
    await mgr.start()
    try:
        # 1. TaskManagerSystem.run_task_now propagates ScheduledTask.notify
        mgr.run_task_now(sched_suppress_id)
        mgr.run_task_now(sched_force_id)
        rows = await _wait_for_history_count(2)

        by_func = {r.task_func: r for r in rows}
        assert by_func["_test_notify_default_true"].notify is False
        assert by_func["_test_notify_default_false"].notify is True
        assert [c["task_name"] for c in notifier.calls] == ["Loud Default-False"]

        # 2. CronTicker propagates ScheduledTask.notify and display name when firing due jobs
        notifier.calls.clear()
        assert mgr._ticker._entries[sched_suppress_id].notify is False
        assert mgr._ticker._entries[sched_force_id].notify is True

        fire_now = datetime.now(CRON_TIMEZONE)
        with mgr._ticker._lock:
            mgr._ticker._entries[sched_suppress_id].next_run = fire_now - timedelta(seconds=1)
            mgr._ticker._entries[sched_force_id].next_run = fire_now - timedelta(seconds=1)
        mgr._ticker._fire_due(fire_now)

        all_rows = await _wait_for_history_count(4)
        cron_by_func = {r.task_func: r for r in all_rows[2:]}
        assert cron_by_func["_test_notify_default_true"].notify is False
        assert cron_by_func["_test_notify_default_false"].notify is True
        assert [c["task_name"] for c in notifier.calls] == ["Loud Default-False"]

        # 3. Direct run_task falls back to spec.name in notifications
        notifier.calls.clear()
        mgr.run_task("_test_notify_default_true")
        await _wait_for_history_count(5)
        assert [c["task_name"] for c in notifier.calls] == ["_test_notify_default_true"]
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_four_lane_routing_including_null_and_unknown_task_func(
    committed_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    executed: list[tuple[str, str]] = []
    done_event = asyncio.Event()

    for lane in registry.ALL_LANES:
        fn_name = f"_test_4lane_{lane}"

        def _make_fn(label: str):
            async def _fn(args: _EchoArgs, ctx: TaskContext):
                del ctx
                executed.append((label, args.value))
                if len(executed) >= 4:
                    done_event.set()
                return TaskResult(summary=f"{label}:{args.value}")

            return _fn

        registry.register(fn_name, args=_EchoArgs, lane=lane)(_make_fn(lane))
        monkeypatch.setitem(registry._registry, fn_name, registry._registry[fn_name])

    now = datetime.now(UTC)
    mgr = TaskManagerSystem(committed_session_factory)

    # Verify strict per-lane claim isolation before starting worker loops
    with committed_session_factory() as session:
        rows = [
            models.TaskHistory(
                name="r_pixiv", task_func="_test_4lane_pixiv", arguments={}, status="pending", start_time=now
            ),
            models.TaskHistory(
                name="r_esj", task_func="_test_4lane_esj", arguments={}, status="pending", start_time=now
            ),
            models.TaskHistory(
                name="r_fetch", task_func="_test_4lane_fetch", arguments={}, status="pending", start_time=now
            ),
            models.TaskHistory(name="r_null", task_func=None, arguments={}, status="pending", start_time=now),
            models.TaskHistory(
                name="r_unknown",
                task_func="no_such_func_4lane",
                arguments={},
                status="pending",
                start_time=now,
            ),
        ]
        session.add_all(rows)
        session.commit()
        pixiv_id, esj_id, fetch_id, null_id, unknown_id = [r.id for r in rows]

    c_pixiv = mgr._claim_next_pending("pixiv")
    c_esj = mgr._claim_next_pending("esj")
    c_fetch = mgr._claim_next_pending("fetch")
    c_general_1 = mgr._claim_next_pending("general")
    c_general_2 = mgr._claim_next_pending("general")
    c_general_3 = mgr._claim_next_pending("general")

    assert c_pixiv is not None
    assert c_pixiv.task_id == pixiv_id
    assert c_esj is not None
    assert c_esj.task_id == esj_id
    assert c_fetch is not None
    assert c_fetch.task_id == fetch_id
    assert c_general_1 is not None
    assert c_general_1.task_id == null_id
    assert c_general_2 is not None
    assert c_general_2.task_id == unknown_id
    assert c_general_3 is None

    # Now start manager (cleans those running rows to interrupted) and verify live 4-lane execution + null failure
    await mgr.start()
    try:
        with committed_session_factory() as session:
            live_null = models.TaskHistory(
                name="live_null",
                task_func=None,
                arguments={},
                status="pending",
                start_time=now,
            )
            session.add(live_null)
            session.commit()
            live_null_id = live_null.id

        ids = {
            lane: mgr.run_task(f"_test_4lane_{lane}", {"value": lane.upper()}) for lane in registry.ALL_LANES
        }
        await asyncio.wait_for(done_event.wait(), timeout=5.0)

        for _ in range(50):
            with committed_session_factory() as session:
                check_ids = [*ids.values(), live_null_id]
                statuses = [session.get(models.TaskHistory, tid).status for tid in check_ids]
                if all(s in ("success", "failed") for s in statuses):
                    break
            await asyncio.sleep(0.05)

        with committed_session_factory() as session:
            for lane, tid in ids.items():
                row = session.get(models.TaskHistory, tid)
                assert row.status == "success"
                assert row.result["summary"] == f"{lane}:{lane.upper()}"
            null_row = session.get(models.TaskHistory, live_null_id)
            assert null_row.status == "failed"
            assert "(空)" in null_row.result["summary"]
    finally:
        await mgr.stop()


def test_api_rejects_non_schedulable_task_create_and_update(
    committed_session_factory,
):
    mgr = TaskManagerSystem(committed_session_factory)
    uow = SqlUnitOfWork(committed_session_factory)

    # 1. Create with non-schedulable task is rejected
    with pytest.raises(ValidationError, match="任务 batch_export 不支持配置为计划任务"):
        task_api.create_scheduled_task(
            BackgroundTasks(),
            ScheduledTaskCreate(name="Bad Export", task="batch_export", cron="0 3 * * *"),
            mgr,
            uow,
        )

    # 2. Updating a normal scheduled task to batch_export is rejected
    created = task_api.create_scheduled_task(
        BackgroundTasks(),
        ScheduledTaskCreate(name="Good", task="check_epub", cron="0 3 * * *"),
        mgr,
        uow,
    )
    with pytest.raises(ValidationError, match="任务 batch_export 不支持配置为计划任务"):
        task_api.update_scheduled_task(
            BackgroundTasks(),
            created.id,
            ScheduledTaskUpdate(task="batch_export"),
            mgr,
            uow,
        )

    # 3. Editing metadata of a legacy batch_export row without changing task is allowed
    with committed_session_factory() as session:
        legacy = models.ScheduledTask(
            name="Legacy Export",
            task="batch_export",
            cron="0 3 * * *",
            is_enabled=True,
            notify=False,
            sort_index=10,
        )
        session.add(legacy)
        session.commit()
        legacy_id = legacy.id

    updated = task_api.update_scheduled_task(
        BackgroundTasks(),
        legacy_id,
        ScheduledTaskUpdate(task="batch_export", name="Legacy Export Disabled", is_enabled=False),
        mgr,
        uow,
    )
    assert updated.name == "Legacy Export Disabled"
    assert updated.is_enabled is False


def test_cron_and_manual_dedup(
    committed_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    @registry.register("_test_dedup_task", lane="general", notify=False)
    async def _dedup_fn(ctx: TaskContext):
        del ctx
        return TaskResult(summary="ok")

    monkeypatch.setitem(registry._registry, "_test_dedup_task", registry._registry["_test_dedup_task"])

    with committed_session_factory() as session:
        sched = models.ScheduledTask(
            name="Dedup Job",
            task="_test_dedup_task",
            cron="0 3 * * *",
            is_enabled=True,
            notify=False,
            sort_index=0,
        )
        session.add(sched)
        session.commit()
        sched_id = sched.id

    mgr = TaskManagerSystem(committed_session_factory)

    # 1. Cron enqueues first run, then skips duplicates while pending
    id1 = mgr._run_cron("Dedup Job", "_test_dedup_task", {})
    assert mgr._run_cron("Dedup Job", "_test_dedup_task", {}) == id1

    # 2. Manual run_task_now skips duplicate while pending
    assert mgr.run_task_now(sched_id) == id1

    # 3. Once row becomes running: cron still skips, manual allows ONE follow-up pending run
    with committed_session_factory() as session:
        row = session.get(models.TaskHistory, id1)
        row.status = "running"
        session.commit()

    assert mgr._run_cron("Dedup Job", "_test_dedup_task", {}) == id1
    id2 = mgr.run_task_now(sched_id)
    assert id2 != id1
    # Second manual click coalesces onto the already-pending follow-up run
    assert mgr.run_task_now(sched_id) == id2

    # 4. After both are terminal, cron enqueues a fresh row
    with committed_session_factory() as session:
        for tid in (id1, id2):
            session.get(models.TaskHistory, tid).status = "success"
        session.commit()

    id3 = mgr._run_cron("Dedup Job", "_test_dedup_task", {})
    assert id3 not in (id1, id2)


def test_prune_history_strips_logs_and_deletes_old_terminal_rows(committed_session_factory):
    now = datetime.now(UTC)
    with committed_session_factory() as session:
        old_success_1 = models.TaskHistory(
            name="old_1",
            task_func="check_epub",
            status="success",
            start_time=now - timedelta(days=120),
            end_time=now - timedelta(days=120),
            result={"summary": "s1", "log": "L1"},
        )
        old_failed_2 = models.TaskHistory(
            name="old_2",
            task_func="check_epub",
            status="failed",
            start_time=now - timedelta(days=100),
            end_time=now - timedelta(days=100),
            result={"summary": "s2", "log": "L2"},
        )
        mid_success_3 = models.TaskHistory(
            name="mid_3",
            task_func="check_epub",
            status="success",
            start_time=now - timedelta(days=45),
            end_time=now - timedelta(days=45),
            result={"summary": "s3", "log": "L3"},
        )
        old_running_4 = models.TaskHistory(
            name="old_running_4",
            task_func="check_epub",
            status="running",
            start_time=now - timedelta(days=120),
            result={"summary": "s4", "log": "L4"},
        )
        recent_success_5 = models.TaskHistory(
            name="recent_5",
            task_func="check_epub",
            status="success",
            start_time=now - timedelta(days=5),
            end_time=now - timedelta(days=5),
            result={"summary": "s5", "log": "L5"},
        )
        session.add_all([old_success_1, old_failed_2, mid_success_3, old_running_4, recent_success_5])
        session.commit()
        ids = [old_success_1.id, old_failed_2.id, mid_success_3.id, old_running_4.id, recent_success_5.id]

    # First run with keep_min_rows=5: strips logs on 3 aged terminal rows, deletes 0 rows
    with committed_session_factory() as session:
        logs_stripped, rows_deleted = SQLAlchemyTaskRepository(session).prune_history(
            log_retention_days=30,
            row_retention_days=90,
            keep_min_rows=5,
        )
        session.commit()

    assert logs_stripped == 3
    assert rows_deleted == 0

    with committed_session_factory() as session:
        assert "log" not in session.get(models.TaskHistory, ids[0]).result
        assert "log" not in session.get(models.TaskHistory, ids[1]).result
        assert "log" not in session.get(models.TaskHistory, ids[2]).result
        assert session.get(models.TaskHistory, ids[2]).result["summary"] == "s3"
        assert session.get(models.TaskHistory, ids[3]).result["log"] == "L4"
        assert session.get(models.TaskHistory, ids[4]).result["log"] == "L5"

    # Second run with keep_min_rows=3: deletes the 2 oldest terminal rows (>90d), keeps newest 3 (including old_running_4)
    with committed_session_factory() as session:
        logs_stripped_2, rows_deleted_2 = SQLAlchemyTaskRepository(session).prune_history(
            log_retention_days=30,
            row_retention_days=90,
            keep_min_rows=3,
        )
        session.commit()

    assert logs_stripped_2 == 0
    assert rows_deleted_2 == 2

    with committed_session_factory() as session:
        assert session.get(models.TaskHistory, ids[0]) is None
        assert session.get(models.TaskHistory, ids[1]) is None
        assert session.get(models.TaskHistory, ids[2]) is not None
        assert session.get(models.TaskHistory, ids[3]) is not None
        assert session.get(models.TaskHistory, ids[4]) is not None
