"""Startup snapshot builder, serialized delta sync, and background StagingEngine rebuilder."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from copixiv.log import logger
from copixiv.query_engine.adapter import RustNovelQueryEngine


def build_engine_from_store(
    store: Any,
    *,
    engine: RustNovelQueryEngine | None = None,
) -> RustNovelQueryEngine:
    """Populate *engine* (or a new one) from *store* via a staged atomic swap."""
    t0 = time.perf_counter()
    target = engine or RustNovelQueryEngine()
    staging_holder: list[Any] = []
    loaded = 0

    def _on_total(total: int) -> None:
        staging_holder.append(target.create_staging(capacity=total))

    def _on_batch(batch) -> None:
        nonlocal loaded
        staging_holder[0].push_batch(batch)
        loaded += len(batch)

    blocked_tags, exclude_default = store.stream_snapshot(
        _on_total,
        _on_batch,
        batch_size=2_000,
    )
    target.swap_from_staging(
        staging_holder.pop(),
        blocked_tags,
        exclude_default,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1_000
    logger.info(
        "Rust query engine ready: docs={} blocked_tags={} exclude_default={} ({:.1f} ms)",
        loaded,
        target.stats()[2],
        exclude_default,
        elapsed_ms,
    )
    return target


class BackgroundRebuilder:
    """Single-flight background ``StagingEngine`` builder so HTTP ``commit()`` never blocks."""

    _BASE_BACKOFF_SEC = 0.5
    _MAX_BACKOFF_SEC = 30.0

    def __init__(self, store: Any, engine: RustNovelQueryEngine) -> None:
        self._store = store
        self._engine = engine
        self._cond = threading.Condition()
        self._requested_gen = 0
        self._completed_gen = 0
        self._in_flight = False
        self._dirty_during_build = False
        self._stopped = False
        self._thread: threading.Thread | None = None
        self._last_error: BaseException | None = None
        self._consecutive_failures = 0
        self._next_retry_at = 0.0

    @property
    def last_error(self) -> BaseException | None:
        """Most recent background rebuild exception, cleared on success."""
        with self._cond:
            return self._last_error

    def schedule(self, *, force: bool = False) -> None:
        """Request a background snapshot rebuild + atomic swap without blocking the caller."""
        with self._cond:
            if self._stopped:
                return
            self._engine.mark_needs_rebuild()
            if not force and not self._in_flight and time.monotonic() < self._next_retry_at:
                return
            self._requested_gen += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run,
                    name="copixiv-engine-rebuild",
                    daemon=True,
                )
                self._thread.start()
            self._cond.notify_all()

    def notify_delta_applied(self) -> None:
        """Record that an incremental delta committed while a background build may be reading PG."""
        with self._cond:
            if self._in_flight:
                self._dirty_during_build = True

    def is_busy(self) -> bool:
        with self._cond:
            return not self._stopped and (self._in_flight or self._requested_gen > self._completed_gen)

    def wait(self, timeout: float = 60.0) -> bool:
        """Wait until all currently requested rebuild generations finish."""
        deadline = time.monotonic() + timeout
        with self._cond:
            target = self._requested_gen
            while not self._stopped and (self._completed_gen < target or self._in_flight):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def close(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._engine.attach_rebuilder(None)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stopped and self._requested_gen <= self._completed_gen:
                    self._cond.wait()
                if self._stopped:
                    return
                target_gen = self._requested_gen
                self._in_flight = True
                self._dirty_during_build = False

            try:
                build_engine_from_store(self._store, engine=self._engine)
            except Exception as exc:
                self._engine.mark_needs_rebuild()
                with self._cond:
                    self._consecutive_failures += 1
                    delay = min(
                        self._BASE_BACKOFF_SEC * (2 ** (self._consecutive_failures - 1)),
                        self._MAX_BACKOFF_SEC,
                    )
                    self._last_error = exc
                    self._next_retry_at = time.monotonic() + delay
                    self._in_flight = False
                    self._completed_gen = target_gen
                    self._dirty_during_build = False
                    self._cond.notify_all()
                logger.exception(
                    "Background Rust engine rebuild failed (attempt {}); backing off {:.1f}s",
                    self._consecutive_failures,
                    delay,
                )
                continue

            with self._cond:
                self._last_error = None
                self._consecutive_failures = 0
                self._next_retry_at = 0.0
                self._in_flight = False
                if self._dirty_during_build and not self._stopped:
                    # A concurrent delta committed while the snapshot was streaming;
                    # schedule one immediate follow-up pass so no committed write is lost.
                    self._dirty_during_build = False
                    self._requested_gen += 1
                else:
                    self._completed_gen = target_gen
                self._cond.notify_all()


def make_post_commit_hook(
    store: Any,
    engine: RustNovelQueryEngine,
    sync_lock: threading.Lock | None = None,
    rebuilder: BackgroundRebuilder | None = None,
) -> Callable[[Any], None]:
    """Return a thread-safe post-commit hook reading latest committed rows."""
    lock = sync_lock or threading.Lock()
    worker = rebuilder or BackgroundRebuilder(store, engine)
    engine.attach_rebuilder(worker)

    def _on_commit(delta: Any) -> None:
        with lock:
            if delta.is_empty() and not engine.needs_rebuild():
                return
            if engine.needs_rebuild() or getattr(delta, "rebuild_required", False):
                worker.schedule()
                return
            try:
                payload = store.fetch_delta_payload(delta)
                delete_series_ids = getattr(payload, "delete_series_ids", ())
                has_changes = bool(
                    payload.delete_ids
                    or delete_series_ids
                    or payload.upsert_rows
                    or payload.blocked_tags is not None
                    or payload.exclude_blocked_default is not None
                    or payload.special_follow_changes
                )
                if has_changes:
                    engine.apply_delta(
                        delete_ids=payload.delete_ids,
                        delete_series_ids=delete_series_ids,
                        upsert_rows=payload.upsert_rows,
                        blocked_tags=payload.blocked_tags,
                        exclude_blocked_default=payload.exclude_blocked_default,
                        special_follow_changes=payload.special_follow_changes,
                    )
                    worker.notify_delta_applied()
                    if engine.needs_interner_compaction():
                        worker.schedule()
            except Exception:
                logger.exception("Post-commit delta sync failed; scheduling background engine rebuild")
                worker.schedule()

    return _on_commit


def attach_and_start_engine(
    store: Any,
    *,
    build_initial: bool = True,
) -> RustNovelQueryEngine:
    """Create, optionally build, and attach a query engine + hook onto *store*."""
    sync_lock = threading.Lock()
    engine = RustNovelQueryEngine()
    if build_initial:
        build_engine_from_store(store, engine=engine)
    rebuilder = BackgroundRebuilder(store, engine)
    hook = make_post_commit_hook(store, engine, sync_lock=sync_lock, rebuilder=rebuilder)
    store.attach_runtime(engine, hook, on_detach=rebuilder.close)
    return engine
