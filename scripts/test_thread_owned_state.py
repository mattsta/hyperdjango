"""Where each hot path keeps its per-thread state, and what that state must do.

``threading.local`` is banned in this codebase because of its WRITE: on the
free-threaded build a local attribute write serializes process-wide, measured
at 0.18M ops/s across 64 threads against 158M/s for a plain attribute on a
thread-owned object. Six framework paths predated the rule — the middleware
timeline mirror, a ``Database``'s transaction depth, the profile mirror the
query path checks, the native worker's event loop, the tracer's trace-id
source, and a log handler's emit re-entrancy guard — and every one of them is
read at least once per request, several once per query or once per span.

Four moved to a ``get_ident()``-keyed table, or — where the state belongs to a
REQUEST rather than a thread — to the ``ContextVar`` that was already its
authority. The trace-id source has since moved further, out of Python
altogether: a shared table is still a shared read, so it is a native
``threadlocal`` generator now and this file holds it to the same property it
held the table to. The last two — the timeline mirror and the log handler's
emit guard, both read through an object every thread shares, where the
prescribed table measured slower in every round — kept their local until a
native thread slot and a native thread flag gave them somewhere to go, and the
gate's exemption list is empty now. ``scripts/test_timeline_slot.py`` and
``scripts/test_emit_guard_native.py`` carry what those two moves had to prove;
what stays here is the behaviour every one of the six has to keep.

``tests/test_no_threading_local.py`` is the detector for the primitive: it
fails the moment any of them reintroduces it. This file is the detector
for the BEHAVIOUR each shape has to keep, whichever side of that line it fell,
and for the two defects the move fixes outright:

* A profile belongs to a REQUEST. The mirror was per OS thread, so two requests
  multiplexed on one thread attributed each other's SQL: request B's
  ``start_profile`` overwrote A's mirror, every query A issued after that
  landed in B's ``sql_queries``, and B's ``end_profile`` cleared the mirror so
  A's remaining queries landed nowhere. ``X-Profile`` and the flame graph —
  the platform's own profiling surface, and what the mandatory
  profile-driven-optimization process reads — then point at the wrong request.
* The worker-loop registry was an append-only list beside the local, so a dead
  thread's event loop stayed OPEN forever: selector plus self-pipe, three file
  descriptors per thread lifetime, reaching EMFILE at roughly ``ulimit -n / 3``
  lifetimes. Keying the registry by ``get_ident()`` makes a recycled ident
  re-enter the same entry instead of stranding a new loop.

Everything else here asserts the property the tables must not lose: two
threads never share one of these objects, two ``Database`` instances never
share a transaction depth, and a timeline written on one thread is still the
one that thread reads after its request has finished.

Peak RSS: 84 MB (from the run JSON ``peak_rss_mb``).

# hyper-test: unit
"""

import asyncio
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.database import Database, _record_query_stats, _should_track_query
from hyperdjango.logging._handler import Handler
from hyperdjango.logging._record import RecordLevel
from hyperdjango.native._coro import (
    _thread_loops,
    close_all_thread_loops,
    get_thread_event_loop,
)
from hyperdjango.profiling import (
    end_profile,
    get_current_profile,
    start_profile,
)
from hyperdjango.request import Request
from hyperdjango.standalone_middleware import (
    MiddlewareStack,
    get_current_timeline,
)
from hyperdjango.telemetry.tracing import _new_trace_id
from hyperdjango.testkit import (
    EventNeverSignalled,
    await_event,
    check,
    finish,
    run_main,
)

THREADS = 8
TAKES_PER_THREAD = 2000
THREAD_LIFETIMES = 64


def _record(message: str = "x") -> dict[str, object]:
    return {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": message,
        "_raw": True,
    }


# ── profiling: a profile belongs to a request, not to a thread ───────────────


def _finished(profile: object) -> list[str]:
    """The SQL a closed profile carries, or one line saying it closed nothing.

    ``end_profile`` returning None is itself a symptom worth REPORTING rather
    than crashing on: it is what the second of two requests sharing a thread
    saw when the first had already cleared the state they shared.
    """
    if profile is None:
        return ["<end_profile closed nothing>"]
    return [q.sql for q in profile.sql_queries]


def test_two_requests_on_one_thread_keep_their_own_sql() -> None:
    """Two Tasks, one OS thread, interleaved profiles — no cross-attribution.

    The two gates make the interleaving a stated fact rather than a property of
    how ``gather`` happens to schedule the pair: B's profile is demonstrably
    open while A is still issuing queries.

    The queries go through ``_record_query_stats`` — the path every
    real query takes and the one that used to read a per-thread mirror of the
    profile — not through ``record_sql``, which always read the ContextVar.
    """

    async def drive() -> tuple[list[str], list[str]]:
        seen_a: list[str] = []
        seen_b: list[str] = []
        gate_a = asyncio.Event()
        gate_b = asyncio.Event()

        async def request_a() -> None:
            start_profile(method="GET", path="/a")
            _record_query_stats("SELECT 'a1'", time.monotonic_ns())
            gate_a.set()
            await gate_b.wait()  # B's profile is now open on this same thread
            _record_query_stats("SELECT 'a2'", time.monotonic_ns())
            done = end_profile()
            seen_a.extend(_finished(done))

        async def request_b() -> None:
            await gate_a.wait()  # A's profile is open
            start_profile(method="GET", path="/b")
            _record_query_stats("SELECT 'b1'", time.monotonic_ns())
            gate_b.set()
            await asyncio.sleep(0)
            _record_query_stats("SELECT 'b2'", time.monotonic_ns())
            done = end_profile()
            seen_b.extend(_finished(done))

        await asyncio.gather(request_a(), request_b())
        return seen_a, seen_b

    seen_a, seen_b = asyncio.run(drive())
    check(
        "request A's profile holds only A's queries",
        seen_a == ["SELECT 'a1'", "SELECT 'a2'"],
        f"got {seen_a} — a query A issued was attributed elsewhere",
    )
    check(
        "request B's profile holds only B's queries",
        seen_b == ["SELECT 'b1'", "SELECT 'b2'"],
        f"got {seen_b} — a query B issued was attributed elsewhere",
    )
    check("no profile is left current afterwards", get_current_profile() is None)


def test_the_query_path_reads_the_request_that_issued_it() -> None:
    """``_should_track_query`` and the per-query append read one authority.

    ``database`` reaches into ``profiling`` by module attribute on every query,
    so this asserts the two modules still agree on what "the current profile"
    means — the gate and the append cannot be allowed to answer differently.
    """
    check("no profile → the query path takes its fast path", not _should_track_query())
    profile = start_profile(method="GET", path="/x")
    check("a profile open → the query path tracks", _should_track_query())
    _record_query_stats("SELECT 1", time.monotonic_ns())
    check(
        "the query landed in the open profile",
        [q.sql for q in profile.sql_queries] == ["SELECT 1"],
        f"got {[q.sql for q in profile.sql_queries]}",
    )
    end_profile()
    check("profile closed → fast path again", not _should_track_query())


# ── middleware: the timeline stays readable, and stays this thread's ─────────


@dataclass(slots=True)
class _TimelineProbe:
    """What one thread observed about its own middleware timeline."""

    during: str = ""
    after: str = ""
    spans: int = 0


def _timeline_stack(name: str) -> object:
    stack = MiddlewareStack(instrument=True)

    async def tag(request, call_next):
        return await call_next(request)

    tag.__qualname__ = f"tag_{name}"
    stack.add(tag)
    return stack


def test_each_thread_reads_its_own_timeline() -> None:
    """Concurrent instrumented requests do not merge into one timeline, and a
    timeline is still readable on its thread after the request has finished —
    which is the whole reason the mirror exists beside the ContextVar."""
    probes: dict[int, _TimelineProbe] = {}
    lock = threading.Lock()
    inside = threading.Barrier(THREADS)

    def run(index: int) -> None:
        probe = _TimelineProbe()

        async def handler(request):
            timeline = get_current_timeline()
            probe.during = str(id(timeline))
            inside.wait()  # every thread is inside its own request at once
            return "ok"

        entry = _timeline_stack(str(index)).wrap(handler)
        asyncio.run(entry(Request()))
        after = get_current_timeline()
        probe.after = str(id(after))
        probe.spans = len(after.spans) if after is not None else -1
        with lock:
            probes[index] = probe

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check(
        f"{THREADS} concurrent requests produced {THREADS} distinct timelines",
        len({p.during for p in probes.values()}) == THREADS,
        f"{len({p.during for p in probes.values()})} distinct of {THREADS}",
    )
    check(
        "each thread reads back the same timeline after its request",
        all(p.after == p.during for p in probes.values()),
        f"{[(p.during, p.after) for p in probes.values()]}",
    )
    check(
        "and that timeline carries the request's spans",
        all(p.spans >= 2 for p in probes.values()),
        f"span counts {[p.spans for p in probes.values()]}",
    )
    check(
        "a thread that served no request has no timeline",
        get_current_timeline() is None,
        "the main thread inherited another thread's timeline",
    )


# ── database: transaction depth is per thread AND per instance ───────────────


def test_transaction_depths_do_not_cross_threads() -> None:
    """Also the first-touch race: the instance has no table until a thread
    builds one, and every thread here reaches that line at the same instant. A
    thread that ends up reading a table nobody writes sees depth 0 forever —
    a query that believes it is outside the transaction it is inside.
    """
    db = Database.__new__(Database)
    depths: dict[int, int] = {}
    first_touch = threading.Barrier(THREADS)
    ready = threading.Barrier(THREADS)
    errors: list[str] = []
    lock = threading.Lock()

    def run(index: int) -> None:
        first_touch.wait()  # nobody has built this instance's table yet
        db._tx_depth.depth = index + 1
        ready.wait()  # every thread has written before any thread reads
        mine = db._tx_depth.depth
        with lock:
            depths[index] = mine
            if mine != index + 1:
                errors.append(f"thread {index} saw depth {mine}, wrote {index + 1}")

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"{THREADS} threads each keep their own transaction depth",
        not errors and depths == {i: i + 1 for i in range(THREADS)},
        f"{errors or depths}",
    )
    check(
        "the calling thread, which opened none, still reads 0",
        db._tx_depth.depth == 0,
        f"got {db._tx_depth.depth}",
    )


def test_two_databases_do_not_share_a_depth() -> None:
    first = Database.__new__(Database)
    second = Database.__new__(Database)
    first._tx_depth.depth = 3
    first._tx_depth.callbacks = ["first"]
    check(
        "a second Database sees no transaction on this thread",
        second._tx_depth.depth == 0 and second._tx_depth.callbacks is None,
        f"depth={second._tx_depth.depth} callbacks={second._tx_depth.callbacks}",
    )
    second._tx_depth.depth = 9
    check(
        "and writing the second leaves the first alone",
        first._tx_depth.depth == 3 and first._tx_depth.callbacks == ["first"],
        f"depth={first._tx_depth.depth} callbacks={first._tx_depth.callbacks}",
    )
    first._tx_depth.depth = 0
    second._tx_depth.depth = 0


def test_in_transaction_answers_from_the_calling_thread() -> None:
    db = Database.__new__(Database)
    db._tx_depth.depth = 1
    seen: list[bool] = []

    def run() -> None:
        seen.append(db.in_transaction())

    other = threading.Thread(target=run)
    other.start()
    other.join()
    check("the thread that opened it is in a transaction", db.in_transaction())
    check(
        "another thread is not",
        seen == [False],
        f"got {seen} — one thread's BEGIN was visible to another",
    )
    db._tx_depth.depth = 0


# ── native/_coro: one loop per thread, and a registry that does not grow ─────


def _open_fds() -> int:
    """Descriptors this process holds. ``/dev/fd`` exists on macOS and Linux."""
    return len(list(Path("/dev/fd").iterdir()))


def test_each_thread_gets_one_loop_of_its_own() -> None:
    close_all_thread_loops()
    loops: dict[int, int] = {}
    lock = threading.Lock()
    inside = threading.Barrier(THREADS)

    def run(index: int) -> None:
        first = get_thread_event_loop()
        inside.wait()  # every thread holds its loop at the same moment
        second = get_thread_event_loop()
        with lock:
            loops[index] = id(first) if first is second else -1

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        "a thread asking twice gets the same loop",
        -1 not in loops.values(),
        f"{loops}",
    )
    check(
        f"{THREADS} live threads got {THREADS} distinct loops",
        len(set(loops.values())) == THREADS,
        f"{len(set(loops.values()))} distinct of {THREADS}",
    )
    close_all_thread_loops()


def test_dead_threads_do_not_strand_open_loops() -> None:
    """The registry is keyed by ident, so a recycled ident re-enters its entry."""
    close_all_thread_loops()
    before_fds = _open_fds()

    for _ in range(THREAD_LIFETIMES):
        worker = threading.Thread(target=get_thread_event_loop)
        worker.start()
        worker.join()

    registered = len(_thread_loops)
    after_fds = _open_fds()
    check(
        f"{THREAD_LIFETIMES} thread lifetimes registered {registered} loops, "
        f"not {THREAD_LIFETIMES}",
        registered < THREAD_LIFETIMES,
        f"{registered} loops retained — an open selector + self-pipe each",
    )
    check(
        "and the process did not take three descriptors per dead thread",
        after_fds - before_fds < THREAD_LIFETIMES,
        f"fds {before_fds} → {after_fds} over {THREAD_LIFETIMES} thread lifetimes",
    )
    close_all_thread_loops()
    check(
        "shutdown empties the registry",
        len(_thread_loops) == 0,
        f"{len(_thread_loops)} left",
    )


# ── telemetry: two threads must never mint the same trace id ────────────────


def test_trace_ids_stay_unique_across_threads() -> None:
    seen: list[set[tuple[int, int]]] = []
    lock = threading.Lock()

    def run() -> None:
        mine = {_new_trace_id() for _ in range(TAKES_PER_THREAD)}
        with lock:
            seen.append(mine)

    threads = [threading.Thread(target=run) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = sum(len(s) for s in seen)
    union = set().union(*seen)
    expected = THREADS * TAKES_PER_THREAD
    check(
        f"{expected} trace ids across {THREADS} threads are all distinct",
        total == expected and len(union) == expected,
        f"{len(union)} distinct of {total} — two threads shared a generator",
    )


# ── logging: the emit guard still guards, per handler and per thread ─────────


@dataclass(slots=True)
class _ReentrantSink:
    """A sink that logs from inside its own write — the shape the guard exists
    for, and unbounded recursion into the handler's own lock without it."""

    handler: Handler | None = None
    depth: int = 0
    reentered: bool = False

    def write(self, message: str, record: object) -> None:
        self.depth += 1
        if self.depth > 1:
            self.reentered = True
        if self.handler is not None and self.depth < 3:
            self.handler.emit(_record("nested"))

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _ParkingSink:
    """Holds the handler's lock until released, so a second thread's record
    has to arrive through a handler that is already mid-write."""

    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    written: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1
        if message.startswith("park"):
            self.entered.set()
            self.release.wait(5.0)

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _CrossSink:
    """Emits through a DIFFERENT handler from inside this one's write."""

    other: Handler | None = None
    written: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1
        if self.other is not None:
            self.other.emit(_record("from-first"))

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _CountingSink:
    written: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1

    def stop(self) -> None:
        return


def test_the_reentrancy_guard_still_guards() -> None:
    sink = _ReentrantSink()
    handler = Handler(sink=sink, level_no=0)
    sink.handler = handler
    handler.emit(_record("outer"))
    check(
        "a sink that logs from inside its own write does not recurse",
        sink.depth == 1 and not sink.reentered,
        f"write ran {sink.depth} times",
    )
    sink.handler = None
    handler.emit(_record("after"))
    check(
        "and the guard is clear again afterwards",
        sink.depth == 2,
        "a handler that never clears its guard emits nothing ever again",
    )


def test_one_threads_guard_does_not_block_another() -> None:
    """Thread A parked inside a write must not suppress thread B's record.

    The ordering is stated, not timed. ``emit`` checks the re-entrancy flag
    BEFORE it calls ``filter_fn``, so a filter that signals is the exact
    evidence that B got past A's flag; B then blocks on the handler's lock,
    which is correct and is what releasing A lets it through.
    """
    sink = _ParkingSink()
    passed_guard = threading.Event()

    def note(record: object) -> bool:
        if record["message"] == "other":
            passed_guard.set()
        return True

    handler = Handler(sink=sink, level_no=0, filter_fn=note)

    parker = threading.Thread(target=handler.emit, args=(_record("park"),))
    parker.start()
    await_event(sink.entered, "the parking record reaches the sink", producer=parker)

    second = threading.Thread(target=handler.emit, args=(_record("other"),))
    second.start()
    try:
        # Converges either way: B sets this from inside the filter once it is
        # past the guard, and if the guard turned it away instead B exits
        # without ever reaching the filter — which is the definitive NO.
        await_event(
            passed_guard,
            "the second thread's record gets past the first thread's guard",
            producer=second,
        )
        got_past = True
    except EventNeverSignalled:
        got_past = False
    sink.release.set()
    second.join()
    parker.join()
    check(
        "a second thread reaches the sink while the first is inside its write",
        got_past,
        "B was skipped by A's re-entrancy flag — the guard is not per-thread",
    )
    check(
        "and its record is written, not swallowed",
        sink.written == 2,
        f"the sink saw {sink.written} records",
    )


def test_two_handlers_keep_separate_guards() -> None:
    second_sink = _CountingSink()
    second = Handler(sink=second_sink, level_no=0)
    cross = _CrossSink(other=second)
    first = Handler(sink=cross, level_no=0)

    first.emit(_record("outer"))
    check(
        "a handler emitting from inside another handler's write is not blocked",
        cross.written == 1 and second_sink.written == 1,
        f"cross={cross.written} second={second_sink.written}",
    )


def main() -> bool:
    print("\n── profiling: request-scoped, not thread-scoped ──")
    test_two_requests_on_one_thread_keep_their_own_sql()
    test_the_query_path_reads_the_request_that_issued_it()

    print("\n── middleware: the timeline ──")
    test_each_thread_reads_its_own_timeline()

    print("\n── database: transaction depth ──")
    test_transaction_depths_do_not_cross_threads()
    test_two_databases_do_not_share_a_depth()
    test_in_transaction_answers_from_the_calling_thread()

    print("\n── native/_coro: worker loops ──")
    test_each_thread_gets_one_loop_of_its_own()
    test_dead_threads_do_not_strand_open_loops()

    print("\n── telemetry: trace-id pools ──")
    test_trace_ids_stay_unique_across_threads()

    print("\n── logging: emit guards ──")
    test_the_reentrancy_guard_still_guards()
    test_one_threads_guard_does_not_block_another()
    test_two_handlers_keep_separate_guards()
    return finish()


if __name__ == "__main__":
    run_main(main)
