"""Unit tests: task registry, CronTicker scheduling, TaskExecutor lifecycle, and backup helpers."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, Field

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import TaskResult
from copixiv.core.sources import SourceRuntimeConfig
from copixiv.db.backup import _connection_args, _pg_bin, backup_database, cleanup_old_backups
from copixiv.features.library.ingest import parse_filename
from copixiv.storage.encoding import decode_text_bytes
from copixiv.tasks import api as task_api
from copixiv.tasks import registry
from copixiv.tasks.cron import CRON_TIMEZONE, CronTicker, next_occurrence
from copixiv.tasks.executor import TaskContext, TaskExecutor
from copixiv.tasks.maintenance.series import FixSeriesIndexArgs
from copixiv.tasks.novels import FailedRetryArgs
from copixiv.tasks.schemas import ScheduledTaskResponse, TaskMethod
from copixiv.tasks.sources import EsjBookUpdateArgs, EsjRankingArgs


class _SampleArgs(BaseModel):
    count: int = 1


class _RichArgs(BaseModel):
    count: int = 1
    flag: bool = False
    limit: int | None = Field(default=None, description="可选上限")
    ids: list[int]


class _FakeRecorder:
    def __init__(self) -> None:
        self.updates: list[tuple[int, str | None, dict | str | None]] = []

    async def update(
        self, tid: int, status: str | None, result: str | None = None, duration=None, progress=None
    ) -> None:
        self.updates.append((tid, status, json.loads(result) if isinstance(result, str) else result))


class _FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def send_task_result(
        self, task_name: str, status: str, duration=None, error=None, result=None
    ) -> None:
        self.calls.append({"task_name": task_name, "status": status, "error": error, "result": result})


def test_registry_schema_and_describe_tasks(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(TypeError, match="async def"):

        @registry.register("bad_sync")
        def _sync():
            return None

    @registry.register("unit_sample", description="Sample", args=_RichArgs)
    async def _fn(args: _RichArgs, ctx: TaskContext):
        return TaskResult(summary=f"ok:{args.count}")

    monkeypatch.setitem(registry._registry, "unit_sample", registry._registry["unit_sample"])
    assert registry.get_task("unit_sample") is _fn
    described = {m["name"]: m for m in registry.describe_tasks()}
    args = {a["name"]: a for a in described["unit_sample"]["arguments"]}
    assert args["limit"] == {
        "name": "limit",
        "type": "integer",
        "required": False,
        "nullable": True,
        "default": None,
        "description": "可选上限",
    }
    assert args["ids"]["required"] is True
    assert args["ids"]["type"] == "array"

    assert registry.ALL_LANES == ("pixiv", "esj", "fetch", "general")
    assert "novel_fetch" not in described
    assert "refetch_missing_source" not in described
    assert described["esj_ranking"]["source"] == "esj"
    assert described["novel_follow"]["source"] == "pixiv"
    assert described["novel_follow"]["schedulable"] is True
    assert described["batch_export"]["schedulable"] is False
    assert described["unit_sample"]["schedulable"] is True
    assert TaskMethod.model_validate(described["batch_export"]).schedulable is False
    assert TaskMethod.model_validate(described["novel_follow"]).schedulable is True
    with pytest.raises(ValidationError, match="任务 batch_export 不支持配置为计划任务"):
        task_api._validate_task_function("batch_export")
    assert described["fix_series_index"]["default_notify"] is False
    assert described["novel_follow"]["default_notify"] is True
    assert FailedRetryArgs(source="  ", limit="").source is None
    assert FailedRetryArgs(source=" esj ", limit="5").model_dump(include={"source", "limit"}) == {
        "source": "esj",
        "limit": 5,
    }
    assert EsjBookUpdateArgs(limit=" ").limit is None
    assert EsjRankingArgs(pages=" ").pages is None
    assert EsjRankingArgs(pages="15").pages == 15
    assert EsjRankingArgs().skip_existing is True
    assert FixSeriesIndexArgs(max_series="").max_series is None


def test_cron_next_occurrence_fire_due_and_locking(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ValueError, match="5 whitespace-separated"):
        next_occurrence("* * *", datetime.now(UTC))
    base = datetime(2026, 6, 1, 10, 0, tzinfo=CRON_TIMEZONE)
    assert next_occurrence("15 10 * * *", base) == datetime(2026, 6, 1, 10, 15, tzinfo=CRON_TIMEZONE)

    rows = [
        SimpleNamespace(
            id=1,
            name="due",
            task="unit_cron",
            cron="0 * * * *",
            params={"x": 1},
            is_enabled=True,
            notify=True,
        ),
        SimpleNamespace(
            id=2, name="late", task="unit_cron", cron="0 * * * *", params={}, is_enabled=True, notify=True
        ),
        SimpleNamespace(
            id=3, name="off", task="unit_cron", cron="0 * * * *", params={}, is_enabled=False, notify=True
        ),
        SimpleNamespace(
            id=4, name="missing", task="no_such", cron="0 * * * *", params={}, is_enabled=True, notify=True
        ),
        SimpleNamespace(
            id=5, name="bad", task="unit_cron", cron="bad", params={}, is_enabled=True, notify=True
        ),
    ]

    class _FakeSess:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _FakeRepo:
        def __init__(self, _s):
            pass

        def get_scheduled_tasks(self):
            return rows

    @registry.register("unit_cron")
    async def _c(ctx: TaskContext):
        pass

    monkeypatch.setitem(registry._registry, "unit_cron", registry._registry["unit_cron"])
    monkeypatch.setattr("copixiv.tasks.cron.SQLAlchemyTaskRepository", _FakeRepo)
    fired: list[tuple[str, str, dict | None]] = []

    def _enqueue(n, f, params=None, *, notify=None):
        fired.append((n, f, params))

    ticker = CronTicker(_FakeSess)
    ticker.load_cron_jobs(_enqueue, now=base - timedelta(minutes=5))
    assert set(ticker._entries) == {1, 2}
    prev_1 = ticker._entries[1].next_run
    ticker.load_cron_jobs(_enqueue, now=base)
    assert ticker._entries[1].next_run == prev_1
    ticker._entries[2].next_run = base - timedelta(minutes=5)
    ticker._fire_due(base)
    assert fired == [("due", "unit_cron", {"x": 1})]

    # Concurrent reload + _fire_due must not raise
    errors: list[Exception] = []
    stop = threading.Event()

    def _reloader():
        try:
            for _ in range(25):
                ticker.load_cron_jobs(lambda *_a, **_kw: None)
        except Exception as exc:
            errors.append(exc)
        finally:
            stop.set()

    t = threading.Thread(target=_reloader)
    t.start()
    while not stop.is_set():
        ticker._fire_due(datetime.now(CRON_TIMEZONE))
    t.join()
    assert errors == []


def test_task_context_guards_and_backup_decode_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ctx = TaskContext()
    for method, msg in (
        ("child_uow", "session_factory"),
        ("require_uow", "uow"),
        ("require_file_storage", "file_storage"),
    ):
        with pytest.raises(RuntimeError, match=msg):
            getattr(ctx, method)()
    assert ctx.get_source_registry() is None
    sent = object()
    assert ctx.with_uow(sent).require_uow() is sent
    assert ctx.uow is None
    assert ScheduledTaskResponse.model_validate(
        {
            "id": 1,
            "name": "l",
            "task": "check_epub",
            "cron": "bad",
            "params": {"a": 1},
            "is_enabled": False,
            "sort_index": 0,
        }
    ).params == {"a": 1}

    secret_url = "postgresql+psycopg2://u:SUPER_SECRET_PW@127.0.0.1:5433/db"
    monkeypatch.setattr(
        "copixiv.db.backup.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, ["pg_dump"], stderr="refused")
        ),
    )
    with pytest.raises(RuntimeError, match="refused") as ei:
        backup_database(secret_url, backup_dir=str(tmp_path))
    assert "SUPER_SECRET_PW" not in str(ei.value)
    assert list(tmp_path.glob("*.tmp")) == []

    monkeypatch.setattr(
        "copixiv.db.backup.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["pg_dump"], 5)),
    )
    with pytest.raises(RuntimeError, match="timed out") as ti:
        backup_database(secret_url, backup_dir=str(tmp_path), timeout=5)
    assert "SUPER_SECRET_PW" not in str(ti.value)

    args, _env = _connection_args("postgresql+psycopg2://postgres@/copixiv?host=/tmp/sock&port=5433")
    assert args[args.index("--host") + 1] == "/tmp/sock"
    assert args[args.index("--port") + 1] == "5433"

    fake_pkg = tmp_path / "fake_pgserver"
    fake_bin = fake_pkg / "pginstall" / "bin" / "pg_dump"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "copixiv.db.backup.importlib.util.find_spec",
        lambda n: SimpleNamespace(origin=str(fake_pkg / "__init__.py")) if n == "pgserver" else None,
    )
    monkeypatch.setattr("copixiv.db.backup.shutil.which", lambda n: f"/usr/bin/{n}")
    monkeypatch.delenv("COPIXIV_USE_PGSERVER", raising=False)
    assert _pg_bin("pg_dump") == "/usr/bin/pg_dump"
    monkeypatch.setenv("COPIXIV_USE_PGSERVER", "1")
    assert _pg_bin("pg_dump") == str(fake_bin.resolve())

    with pytest.raises(ValueError, match="keep_count"):
        cleanup_old_backups(keep_count=0, backup_dir=str(tmp_path))
    for w in ("2026-W01.dump", "2026-W02.dump", "2026-W03.dump"):
        (tmp_path / w).write_bytes(b"1")
    assert cleanup_old_backups(keep_count=2, backup_dir=str(tmp_path)) == [str(tmp_path / "2026-W01.dump")]

    assert decode_text_bytes("這是繁體中文測試".encode("big5"), strict=True) == "這是繁體中文測試"
    assert parse_filename(".txt") == ("未命名", "未知作者")


@pytest.mark.asyncio
async def test_task_executor_lifecycle_timeouts_and_notify_override(monkeypatch: pytest.MonkeyPatch):
    timeouts = {"pixiv": 0.01, "esj": 0.02}

    class _FakeSrcSvc:
        def get_runtime_config(self, src: str):
            return SourceRuntimeConfig.from_values(src, True, {"task_timeout_sec": timeouts[src]})

    ex = TaskExecutor(session_factory=None, deps={"source_service": _FakeSrcSvc()})
    rec, ntf = _FakeRecorder(), _FakeNotifier()

    async def _ok(args: _SampleArgs, ctx: TaskContext):
        return TaskResult(summary=f"done:{args.count}", new_novel_titles=["N1"])

    async def _fail(ctx: TaskContext):
        raise RuntimeError("boom!")

    async def _sleep(ctx: TaskContext):
        await asyncio.sleep(0.05)
        return TaskResult(summary="ok")

    async def _long(ctx: TaskContext):
        await asyncio.sleep(5)

    await ex.run_and_record(
        registry.TaskSpec(name="ok", description="", func=_ok, args_model=_SampleArgs),
        {"count": 3},
        1,
        recorder=rec,
        notifier=ntf,
    )  # type: ignore[arg-type]
    assert [s for _, s, _ in rec.updates] == ["running", "success"]
    assert rec.updates[-1][2]["summary"] == "done:3"

    rec.updates.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="fail", description="", func=_fail), {}, 2, recorder=rec, notifier=ntf
    )  # type: ignore[arg-type]
    assert [s for _, s, _ in rec.updates] == ["running", "failed"]
    assert ntf.calls[-1]["status"] == "failed"

    # Cancellation records interrupted and re-raises
    rec.updates.clear()
    started = asyncio.Event()

    async def _cancel(ctx: TaskContext):
        started.set()
        await asyncio.sleep(5)

    t = asyncio.create_task(
        ex.run_and_record(
            registry.TaskSpec(name="c", description="", func=_cancel), {}, 3, recorder=rec, notifier=ntf
        )
    )  # type: ignore[arg-type]
    await started.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert [s for _, s, _ in rec.updates] == ["running", "interrupted"]

    # Per-source timeout, 0=unlimited override, multi-source max, and explicit spec.timeout precedence
    rec.updates.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="e", description="", func=_long, source="esj"),
        {},
        4,
        recorder=rec,
        notifier=ntf,
    )  # type: ignore[arg-type]
    assert ntf.calls[-1]["error"] == "Task timed out after 0.02s"
    monkeypatch.setattr(ex, "TIMEOUT_SECONDS", 0.01)
    timeouts["esj"] = 0
    rec.updates.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="u", description="", func=_sleep, source="esj"),
        {},
        5,
        recorder=rec,
        notifier=ntf,
    )  # type: ignore[arg-type]
    assert rec.updates[-1][1] == "success"
    timeouts["esj"] = 10.0
    rec.updates.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="x", description="", func=_long, source="esj", timeout=0.02),
        {},
        6,
        recorder=rec,
        notifier=ntf,
    )  # type: ignore[arg-type]
    assert ntf.calls[-1]["error"] == "Task timed out after 0.02s"

    # Notify overrides
    async def _ok0(ctx: TaskContext):
        return TaskResult(summary="ok")

    for spec_notify, override, expect in (
        (True, None, True),
        (True, False, False),
        (False, None, False),
        (False, True, True),
    ):
        ntf.calls.clear()
        await ex.run_and_record(
            registry.TaskSpec(name="n", description="", func=_ok0, notify=spec_notify),
            {},
            7,
            recorder=rec,
            notifier=ntf,
            notify=override,
        )  # type: ignore[arg-type]
        assert bool(ntf.calls) is expect

    # display_name overrides notification task_name; None falls back to spec.name
    ntf.calls.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="spec_fn_name", description="", func=_ok0, notify=True),
        {},
        8,
        recorder=rec,
        notifier=ntf,
        display_name="Friendly Schedule Name",
    )  # type: ignore[arg-type]
    assert ntf.calls[-1]["task_name"] == "Friendly Schedule Name"

    ntf.calls.clear()
    await ex.run_and_record(
        registry.TaskSpec(name="spec_fn_name", description="", func=_ok0, notify=True),
        {},
        9,
        recorder=rec,
        notifier=ntf,
        display_name=None,
    )  # type: ignore[arg-type]
    assert ntf.calls[-1]["task_name"] == "spec_fn_name"


@pytest.mark.asyncio
async def test_task_executor_timeout_sets_cancel_event_for_threaded_task():
    ex = TaskExecutor(session_factory=None, deps={})
    rec, ntf = _FakeRecorder(), _FakeNotifier()
    observed_cancel = threading.Event()

    def _blocking_worker(cancel_event: threading.Event) -> None:
        if cancel_event.wait(timeout=2.0):
            observed_cancel.set()

    async def _threaded_task(ctx: TaskContext):
        await asyncio.to_thread(_blocking_worker, ctx.cancel_event)
        return TaskResult(summary="finished")

    await ex.run_and_record(
        registry.TaskSpec(name="threaded_timeout", description="", func=_threaded_task, timeout=0.05),
        {},
        99,
        recorder=rec,
        notifier=ntf,
    )  # type: ignore[arg-type]
    assert observed_cancel.wait(timeout=1.0)
    assert rec.updates[-1][1] == "failed"
    assert ntf.calls[-1]["error"] == "Task timed out after 0.05s"


def test_discover_tasks_reraises_import_error(monkeypatch: pytest.MonkeyPatch):
    def _boom(_name: str):
        raise RuntimeError("import boom")

    monkeypatch.setattr(registry.importlib, "import_module", _boom)
    with pytest.raises(RuntimeError, match="import boom"):
        registry.discover_tasks()
