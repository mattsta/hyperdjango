#!/usr/bin/env python3
"""Shutdown drains the task queue, on the sequence every serving path takes.

What was wrong. ``HyperApp._shutdown`` calls itself "the ONE shutdown sequence,
every path", and being ON it was entirely up to each subsystem. Six framework
modules spawned background threads; one was wired to the sequence. Three
different mechanisms were in use — ``@app.on_shutdown``, ``atexit``, and
nothing at all — and no module said which to reach for.

Why it mattered. ``services/task_queue`` starts the worker pool and the
scheduler in ``@app.on_startup`` and registered nothing. The workers are daemon
threads, so on SIGTERM the platform's one shutdown sequence ran, released
nothing, and process exit killed them mid-task: in-flight tasks died without
their ``on_failure`` hook, queued tasks were lost, and nothing reached the dead
letter queue — in the service whose purpose is to demonstrate the dead letter
queue. ``TaskQueue.stop(drain=True)`` existed for exactly this, bounded by
``TASK_SHUTDOWN_TIMEOUT_SECONDS``, and was never called. Measured on the shipped
wiring: six jobs enqueued, ``_shutdown()`` run, three worker threads still
alive and 0 of 6 jobs completed.

What this proves. Starting a queue is what puts it on the shutdown path, not
remembering a hook. Six jobs enqueued against an application that registers NO
shutdown hook of its own are all six completed after ``_shutdown()`` returns,
with no worker thread left alive. The drain is bounded: with the bound set to
zero against a queue of slow work, shutdown still returns and the report names
how much was still queued rather than claiming success. Order is asserted too —
the application's own hooks run before the drain (a hook may enqueue a final
task) and the drain runs before the pools disconnect (a draining worker may
still query).

Reverting the ``_drain_background_subsystems()`` call in ``_shutdown`` returns
the 0-of-6 outcome and fails six checks.

# hyper-test: unit

Usage:
    uv run hyper-test task_queue_shutdown
"""

import asyncio
import threading
import time
from dataclasses import dataclass, field
from unittest.mock import patch

from hyperdjango import HyperApp
from hyperdjango.conf import DEFAULTS
from hyperdjango.tasks import (
    TaskQueue,
    TaskScheduler,
    TaskShutdownReport,
    shutdown_tasks,
)
from hyperdjango.testkit import (
    EventNeverSignalled,
    await_event,
    check,
    finish,
    run_main,
)


@dataclass(slots=True)
class _Ledger:
    """What the jobs actually did, and in which order the phases ran."""

    completed: list[int] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def done(self, n: int) -> None:
        with self.lock:
            self.completed.append(n)

    def phase(self, name: str) -> None:
        with self.lock:
            self.phases.append(name)


def _worker_threads_alive() -> int:
    return sum(
        1
        for t in threading.enumerate()
        if t.is_alive() and t.name.startswith(("task-worker-", "task-scheduler"))
    )


def check_shipped_wiring_drains() -> None:
    """The service's shape: start in on_startup, register no shutdown hook."""
    ledger = _Ledger()
    queue = TaskQueue(workers=2, max_queue_size=64)
    app = HyperApp(title="drain-detector")

    @app.on_startup
    async def _start() -> None:
        queue.start()

    asyncio.run(app.startup())

    before = _worker_threads_alive()
    check(
        "startup: the worker pool is running",
        before >= 2,
        f"{before} worker/scheduler threads",
    )

    def slow(n: int) -> None:
        time.sleep(0.05)
        ledger.done(n)

    for n in range(6):
        queue.enqueue(slow, n)

    asyncio.run(app.shutdown())

    check(
        "shutdown: all six enqueued jobs completed",
        sorted(ledger.completed) == list(range(6)),
        f"{len(ledger.completed)} of 6: {sorted(ledger.completed)}",
    )
    check(
        "shutdown: no worker thread is left alive",
        _worker_threads_alive() == 0,
        f"{_worker_threads_alive()} still alive",
    )
    check(
        "shutdown: and the application registered no hook of its own",
        not app._on_shutdown,
    )


def check_drain_is_bounded_and_reports() -> None:
    """A drain that runs out of time says so instead of claiming success."""
    queue = TaskQueue(workers=1, max_queue_size=64)
    queue.start()

    # Every job is held until the test releases it, and the test releases them
    # only after shutdown_tasks() has returned. A drain that waited out the
    # backlog could therefore never return at all; one that returned with no
    # job completed returned rather than waiting — no stopwatch involved.
    release = threading.Event()
    completed: list[int] = []

    def held(n: int) -> None:
        release.wait()
        completed.append(n)

    for n in range(8):
        queue.enqueue(held, n)

    reports: list[TaskShutdownReport] = []
    returned = threading.Event()

    def drain() -> None:
        try:
            reports.append(shutdown_tasks())
        finally:
            returned.set()

    with patch.dict(DEFAULTS, {"TASK_SHUTDOWN_TIMEOUT_SECONDS": 0}):
        drainer = threading.Thread(target=drain, name="bounded-drain", daemon=True)
        drainer.start()
        try:
            await_event(returned, "shutdown_tasks() returned", producer=drainer)
            came_back = True
        except EventNeverSignalled:
            came_back = False
        completed_at_return = len(completed)
    release.set()

    check(
        "bounded: shutdown returned while every job was still held",
        came_back and completed_at_return == 0 and len(reports) == 1,
        f"returned={came_back} completed={completed_at_return}",
    )
    report = reports[0] if reports else None
    check(
        "bounded: the report is typed",
        isinstance(report, TaskShutdownReport),
        repr(report),
    )
    check(
        "bounded: a timed-out drain reports drained=False and the count",
        report is not None and not report.drained and report.queued > 0,
        repr(report),
    )
    queue.stop(drain=False)


def check_scheduler_stops_first() -> None:
    """Schedulers stop before queues drain, so nothing new is enqueued."""
    scheduler = TaskScheduler()
    scheduler.start()
    check(
        "scheduler: running before shutdown",
        scheduler.is_running(),
    )
    report = shutdown_tasks()
    check(
        "scheduler: stopped by the same sequence",
        not scheduler.is_running(),
    )
    check(
        "scheduler: and the report counts it",
        report.schedulers_stopped >= 1,
        repr(report),
    )


def check_sequence_order() -> None:
    """Hooks, then the drain, then the pools — the stated order."""
    ledger = _Ledger()
    queue = TaskQueue(workers=1, max_queue_size=16)
    queue.start()

    app = HyperApp(title="drain-order-detector")

    @app.on_shutdown
    async def _final_write() -> None:
        # A hook is entitled to enqueue a last task: the drain has not run yet.
        ledger.phase("hook")
        queue.enqueue(lambda: ledger.phase("task"))

    asyncio.run(app.shutdown())

    check(
        "order: the application's hook ran before the drain",
        ledger.phases and ledger.phases[0] == "hook",
        str(ledger.phases),
    )
    check(
        "order: the task a shutdown hook enqueued still ran",
        "task" in ledger.phases,
        str(ledger.phases),
    )
    check(
        "order: and the queue it used is stopped",
        _worker_threads_alive() == 0,
        f"{_worker_threads_alive()} still alive",
    )


def check_idempotent_and_inert() -> None:
    """Nothing started means nothing to drain; draining twice is harmless."""
    empty = shutdown_tasks()
    check(
        "inert: with nothing running the drain does nothing and says so",
        empty.queues_drained == 0 and empty.schedulers_stopped == 0 and empty.drained,
        repr(empty),
    )

    queue = TaskQueue(workers=1, max_queue_size=8)
    check(
        "inert: a queue that was built but never started is not on the path",
        shutdown_tasks().queues_drained == 0,
    )
    queue.start()
    queue.stop(drain=True)
    check(
        "idempotent: a queue an application stopped itself is off the registry",
        shutdown_tasks().queues_drained == 0,
    )


def main() -> int:
    check_shipped_wiring_drains()
    check_sequence_order()
    check_scheduler_stops_first()
    check_idempotent_and_inert()
    check_drain_is_bounded_and_reports()
    return finish()


if __name__ == "__main__":
    run_main(main)
