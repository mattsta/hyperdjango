"""A platform thread started during a request does not keep that request's context.

# hyper-test: unit

Run: uv run hyper-test thread_context_isolation

What was wrong
--------------
On the free-threaded build ``sys.flags.thread_inherit_context`` is 1: a
``threading.Thread`` started without ``context=`` begins in a copy of the
context of whoever called ``start()``. The platform starts most of its worker
threads lazily, and first use is normally a request: the shared WebSocket loop
pool on the first connection, the meter flusher on the first buffered event,
the log writer on the first queued sink, the telemetry drain, the pool
heartbeat and slow-query writer. That request's ContextVars — its tenant, its
span, anything — became the thread's baseline for good, so the thread's own
work ran "as" the first request: the WebSocket loop's exception handler logged
inside its trace, a meter flush ran inside its tenant.

Executors had the same defect one level down. ``ThreadPoolExecutor`` spawns its
workers inside ``submit`` with no context and runs every item directly in the
worker's context, so an item saw the context of whichever submit had spawned
its thread — another request, another tenant — and a ContextVar an item set
stayed set for the next item. That held for the WebSocket recv fallback pool,
the DB offload pool, the TestClient offload pool, and the DEFAULT executor of
every loop the platform keeps for a thread's life (a native worker's request
loop, a shared WebSocket loop, a task worker's loop): an application's
``run_in_executor(None, fn)`` ran ``fn`` as an earlier request, and on a task
worker as an earlier task's tenant.

What this proves
----------------
For each thread, the code path that starts it runs inside a "first request"
context carrying a probe ContextVar and a tenant; the thread's later work —
observed through that work itself (an exception handler, a flush, a sink, a
beat, a write) — sees neither. For each executor, a first item submitted from
that context spawns the worker and writes a ContextVar of its own; a later
item submitted from a clean context, observed on THE SAME worker thread, sees
none of it — and the first item did see its submitter's values, which is the
per-item contract (an item runs as the code that submitted it).

Peak RSS: 79 MB measured — a handful of threads and tiny items.
"""

from __future__ import annotations

import asyncio
import contextvars
import queue
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.database import _db_offloader
from hyperdjango.logging import Logger
from hyperdjango.logging._core import Core
from hyperdjango.logging._record import LogRecord
from hyperdjango.metering import _MeterFlusher
from hyperdjango.native._coro import get_thread_event_loop, run_coro_on_loop
from hyperdjango.pool import PoolHeartbeat
from hyperdjango.slow_queries import SlowQueryLog
from hyperdjango.tasks import TaskQueue
from hyperdjango.telemetry.metrics import register_sampler
from hyperdjango.telemetry.middleware import _DrainWorker
from hyperdjango.tenancy import get_tenant, set_tenant
from hyperdjango.testing import _offload_pool
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstart import (
    ContextIsolatingExecutor,
    platform_thread,
    set_on_loop,
)
from hyperdjango.websocket import _ws_recv_executor, _WsLoopPool

#: A request-scoped variable, standing for the tenant, span, log context and
#: every other ContextVar a request sets.
_PROBE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "thread_context_probe", default=None
)
FIRST_REQUEST = "first-request"
FIRST_TENANT = 4242
#: What an item leaves behind in its own context.
LEAKED = "left-by-an-item"
#: How long any one observation may take before it counts as never arriving.
WAIT = 10.0
#: Clean submissions tried before the first item's worker thread is reused.
REUSE_ATTEMPTS = 500


@dataclass(frozen=True, slots=True)
class Seen:
    """What one piece of work saw of the request-scoped state."""

    probe: str | None
    tenant_id: int | None
    thread: int


def _seen() -> Seen:
    tenant = get_tenant()
    return Seen(
        _PROBE.get(),
        None if tenant is None else tenant.tenant_id,
        threading.get_ident(),
    )


def _first_request() -> contextvars.Context:
    """A context like the one a request's handler runs in."""
    ctx = contextvars.Context()
    ctx.run(_PROBE.set, FIRST_REQUEST)
    ctx.run(set_tenant, FIRST_TENANT)
    return ctx


def _clean(fn: Callable[[], Seen]) -> Seen:
    return contextvars.Context().run(fn)


def _dirty_item() -> Seen:
    """The first item: records what it sees, then leaves a write behind."""
    seen = _seen()
    _PROBE.set(LEAKED)
    set_tenant(FIRST_TENANT + 1)
    return seen


def _check_clean(label: str, seen: Seen) -> None:
    check(
        f"{label}: sees no request's probe variable",
        seen.probe is None,
        f"saw {seen.probe!r}",
    )
    check(
        f"{label}: sees no request's tenant",
        seen.tenant_id is None,
        f"saw tenant {seen.tenant_id}",
    )


def _check_pool(
    label: str,
    dirty: Callable[[], Seen],
    clean: Callable[[], Seen],
    first_probe: str | None = FIRST_REQUEST,
) -> None:
    """``dirty`` runs the first item from the first request's context; ``clean``
    runs one item from a clean context. Clean items are submitted until one
    lands on the thread the first item ran on, which is where an inherited
    or leaked context would show. ``first_probe`` is what the first item's
    submitter holds of the probe variable: a task carries its enqueuer's
    tenant and trace, not every variable the enqueuer had set."""
    first = dirty()
    check(
        f"{label}: an item runs as its submitter",
        first.probe == first_probe and first.tenant_id == FIRST_TENANT,
        f"saw {first}",
    )
    for _ in range(REUSE_ATTEMPTS):
        later = clean()
        if later.thread == first.thread:
            _check_clean(f"{label}, a later item on the same worker", later)
            return
    check(f"{label}: the first item's worker ran a later item", False)


# ── Threads ────────────────────────────────────────────────────────────────


def test_ws_loop_pool_thread() -> None:
    """The shared loop's own work — here its exception handler, which runs
    outside every handle's context — runs in no request's context."""
    pool = _first_request().run(_WsLoopPool, 1)
    loop = pool._loops[0]
    seen: queue.SimpleQueue[Seen] = queue.SimpleQueue()

    def handler(_loop: asyncio.AbstractEventLoop, _info: dict[str, str]) -> None:
        seen.put(_seen())

    def boom() -> None:
        raise RuntimeError("probe callback failure")

    empty = contextvars.Context()
    loop.call_soon_threadsafe(loop.set_exception_handler, handler, context=empty)
    loop.call_soon_threadsafe(boom, context=contextvars.Context())
    _check_clean("WebSocket loop thread", seen.get(timeout=WAIT))

    # And its default executor: a connection's run_in_executor(None, ...).
    async def offload(fn: Callable[[], Seen]) -> Seen:
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def on_loop(ctx: contextvars.Context, fn: Callable[[], Seen]) -> Seen:
        future = ctx.run(asyncio.run_coroutine_threadsafe, offload(fn), loop)
        return future.result(timeout=WAIT)

    _check_pool(
        "WebSocket loop default executor",
        lambda: on_loop(_first_request(), _dirty_item),
        lambda: on_loop(contextvars.Context(), _seen),
    )
    loop.call_soon_threadsafe(loop.stop)


@dataclass(slots=True)
class _FlushProbe:
    """Stands in for the MeterEngine: a flush records what it sees."""

    seen: queue.SimpleQueue[Seen] = field(default_factory=queue.SimpleQueue)

    async def flush_buffer(self, *, wait: bool = True, complete: bool = True) -> int:
        self.seen.put(_seen())
        return 0


def test_meter_flusher_thread() -> None:
    probe = _FlushProbe()
    flusher = _first_request().run(_MeterFlusher, probe, 0.01)
    _first_request().run(flusher.start)
    first = probe.seen.get(timeout=WAIT)
    flusher.stop(WAIT)
    _check_clean("meter flusher", first)


def test_log_writer_thread() -> None:
    core = Core()
    log = Logger(_core=core)
    seen: queue.SimpleQueue[Seen] = queue.SimpleQueue()

    def sink(_record: LogRecord, _message: str) -> None:
        seen.put(_seen())

    # The sink added during a request is what starts the writer.
    _first_request().run(log.add, sink, format="{message}", enqueue=True)
    contextvars.Context().run(log.info, "written by the writer thread")
    log.complete()
    _check_clean("log writer", seen.get(timeout=WAIT))
    core.stop_writer()


def test_telemetry_drain_thread() -> None:
    seen: queue.SimpleQueue[Seen] = queue.SimpleQueue()
    armed = threading.Event()

    def sampler() -> None:
        if armed.is_set():
            seen.put(_seen())

    register_sampler(sampler)
    worker = _DrainWorker(sinks=[], interval=0.01)
    _first_request().run(worker.start)
    armed.set()
    first = seen.get(timeout=WAIT)
    armed.clear()
    worker.stop(WAIT)
    _check_clean("telemetry drain", first)


@dataclass(slots=True)
class _DbProbe:
    """Stands in for the Database: each round-trip records what it sees."""

    seen: queue.SimpleQueue[Seen] = field(default_factory=queue.SimpleQueue)

    async def query_val(self, _sql: str) -> int:
        self.seen.put(_seen())
        return 1

    async def execute(self, _sql: str, *_params: str | float | None) -> str:
        self.seen.put(_seen())
        return "INSERT 0 1"


def test_pool_heartbeat_thread() -> None:
    db = _DbProbe()
    heartbeat = PoolHeartbeat(db, interval_seconds=0.01)
    _first_request().run(heartbeat.start_in_thread)
    first = db.seen.get(timeout=WAIT)
    heartbeat.stop(WAIT)
    _check_clean("pool heartbeat", first)


def test_slow_query_writer_thread() -> None:
    db = _DbProbe()
    slow = SlowQueryLog(db, threshold_ms=1.0)
    _first_request().run(slow.start_writer)
    contextvars.Context().run(slow.record_sync, "SELECT 1", 50.0)
    first = db.seen.get(timeout=WAIT)
    slow.stop_writer(WAIT)
    _check_clean("slow-query writer", first)


# ── Executors ──────────────────────────────────────────────────────────────


def _submitting(label: str, executor: Callable[[], ContextIsolatingExecutor]) -> None:
    """A platform pool, built and first used from the first request."""
    pool = _first_request().run(executor)
    _check_pool(
        label,
        lambda: _first_request().run(pool.submit, _dirty_item).result(timeout=WAIT),
        lambda: _clean(lambda: pool.submit(_seen).result(timeout=WAIT)),
    )


def test_ws_recv_executor() -> None:
    _submitting("WebSocket recv fallback pool", _ws_recv_executor)


def test_db_offloader() -> None:
    """The shared DB offloader, built and first used from the first request:
    an op runs as the query that submitted it, and a later op on the same
    thread sees nothing the first left behind."""
    offloader = _first_request().run(_db_offloader)
    loop = asyncio.new_event_loop()

    def via(ctx: contextvars.Context, fn: Callable[[], Seen]) -> Seen:
        return ctx.run(loop.run_until_complete, offloader.run(fn))

    try:
        _check_pool(
            "DB offloader",
            lambda: via(_first_request(), _dirty_item),
            lambda: via(contextvars.Context(), _seen),
        )
    finally:
        loop.close()


def test_testclient_offload_executor() -> None:
    _submitting("TestClient offload pool", _offload_pool)


def test_request_loop_default_executor() -> None:
    """A native worker's request loop: its default executor serves every
    request the thread takes."""
    results: queue.SimpleQueue[Seen | Exception] = queue.SimpleQueue()
    jobs: queue.SimpleQueue[tuple[contextvars.Context, Callable[[], Seen]] | None] = (
        queue.SimpleQueue()
    )

    async def offload(fn: Callable[[], Seen]) -> Seen:
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def worker() -> None:
        # Stands for a native worker thread: one loop, many requests.
        loop = get_thread_event_loop()
        while (job := jobs.get()) is not None:
            ctx, fn = job
            try:
                results.put(ctx.run(run_coro_on_loop, loop, offload(fn)))
            # blind-except: the failure is handed to the checking thread, which reports it
            except Exception as exc:
                results.put(exc)

    thread = threading.Thread(target=worker, daemon=True, context=contextvars.Context())
    thread.start()

    def request(ctx: contextvars.Context, fn: Callable[[], Seen]) -> Seen:
        jobs.put((ctx, fn))
        out = results.get(timeout=WAIT)
        if isinstance(out, Exception):
            raise out
        return out

    _check_pool(
        "request loop default executor",
        lambda: request(_first_request(), _dirty_item),
        lambda: request(contextvars.Context(), _seen),
    )
    jobs.put(None)
    thread.join(WAIT)


def test_task_worker_loop_default_executor() -> None:
    """A task worker's loop: an async task's run_in_executor(None, ...) runs
    in that task's tenant, never an earlier task's."""
    tasks = TaskQueue(workers=1)
    _first_request().run(tasks.start)

    def offloading(fn: Callable[[], Seen]) -> Callable[[], Awaitable[Seen]]:
        async def task() -> Seen:
            return await asyncio.get_running_loop().run_in_executor(None, fn)

        return task

    def run(ctx: contextvars.Context, fn: Callable[[], Seen]) -> Seen:
        # The default tenant= inherits the enqueuer's, as a request's .delay() does.
        handle = ctx.run(tasks.enqueue, offloading(fn))
        result = handle.result(timeout=WAIT)
        if not isinstance(result, Seen):
            raise TypeError(f"task returned {result!r}")
        return result

    _check_pool(
        "task worker loop default executor",
        lambda: run(_first_request(), _dirty_item),
        lambda: run(contextvars.Context(), _seen),
        first_probe=None,
    )
    tasks.stop(drain=True)


def test_isolating_executor_contract() -> None:
    """The primitive on its own, with one worker so reuse is certain."""
    pool = _first_request().run(ContextIsolatingExecutor, max_workers=1)
    first = _first_request().run(pool.submit, _dirty_item).result(timeout=WAIT)
    check(
        "isolating executor: an item runs as its submitter",
        first.probe == FIRST_REQUEST and first.tenant_id == FIRST_TENANT,
        f"saw {first}",
    )
    later = contextvars.Context().run(pool.submit, _seen).result(timeout=WAIT)
    check("isolating executor: one worker ran both", later.thread == first.thread)
    _check_clean("isolating executor, the next item", later)
    kwargs_seen = pool.submit(lambda *, value: value, value="kw").result(timeout=WAIT)
    check("isolating executor: keyword arguments reach the item", kwargs_seen == "kw")
    pool.shutdown(wait=True)


def test_set_on_loop_wakes_a_waiter_on_another_threads_loop() -> None:
    """A stop asked for on one thread wakes an asyncio.Event waiter on a
    loop another thread runs, and answers False once that loop has closed."""
    ready = threading.Event()
    box: dict[str, object] = {}

    def run() -> None:
        loop = asyncio.new_event_loop()
        event = asyncio.Event()
        box["loop"], box["event"] = loop, event

        async def wait() -> bool:
            ready.set()
            await event.wait()
            return True

        try:
            box["woken"] = loop.run_until_complete(wait())
        finally:
            loop.close()

    thread = platform_thread(run, name="set-on-loop-waiter")
    thread.start()
    ready.wait(timeout=WAIT)
    loop, event = box["loop"], box["event"]
    assert isinstance(loop, asyncio.AbstractEventLoop)
    assert isinstance(event, asyncio.Event)
    check("set_on_loop: scheduled on a running loop", set_on_loop(loop, event))
    thread.join(timeout=WAIT)
    check("set_on_loop: the waiter woke", box.get("woken") is True)
    check("set_on_loop: a closed loop answers False", not set_on_loop(loop, event))


def main() -> bool:
    test_isolating_executor_contract()
    test_ws_loop_pool_thread()
    test_meter_flusher_thread()
    test_log_writer_thread()
    test_telemetry_drain_thread()
    test_pool_heartbeat_thread()
    test_slow_query_writer_thread()
    test_ws_recv_executor()
    test_db_offloader()
    test_testclient_offload_executor()
    test_request_loop_default_executor()
    test_task_worker_loop_default_executor()
    test_set_on_loop_wakes_a_waiter_on_another_threads_loop()
    return finish()


if __name__ == "__main__":
    run_main(main)
