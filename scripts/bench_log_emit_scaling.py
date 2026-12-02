"""Thread scaling of log emission, taken apart into what each record touches.

The scaling ledger reads three logging rows far below the machine's control:
``Handler.emit`` through a console sink on one descriptor, ``Handler.emit``
through a sink that keeps the handler's lock, and ``AccessLogMiddleware``
around a ready response. A row names a path; it does not name the object on
that path every thread contends for. This program does: each subject below is
ONE of the reads or writes those paths make, measured on its own at 1 and N
threads beside the machine's no-shared-state control, so a mechanism stated
about a row is a number from this machine rather than a recollection.

It is a direction-finding tool, not the ledger. The ledger's numbers come from
``benchmarks.scaling`` on a quiet host; these come from whatever host this is
run on, once, before and after a change::

    HYPERDJANGO_LOG_AUTOINIT=0 uv run python scripts/bench_log_emit_scaling.py --label before
    HYPERDJANGO_LOG_AUTOINIT=0 uv run python scripts/bench_log_emit_scaling.py --label after

``HYPERDJANGO_LOG_AUTOINIT=0`` keeps the import from installing the stderr
console handler, so the global logger's handler set is exactly what each
subject installs. The report is written to ``logs/bench_log_emit_<label>.json``
and its path printed.
"""

import argparse
import collections
import gc
import json
import multiprocessing
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_bytes,
    own_str,
)
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.logging import logger  # noqa: E402
from hyperdjango.logging._core import (  # noqa: E402
    START_TIME,
    Core,
    get_core,
    log_context,
)
from hyperdjango.logging._handler import Handler  # noqa: E402
from hyperdjango.logging._logger import Logger  # noqa: E402
from hyperdjango.logging._native_compat import utc_now  # noqa: E402
from hyperdjango.logging._record import RecordFile, RecordLevel  # noqa: E402
from hyperdjango.logging._sinks import ConsoleSink  # noqa: E402
from hyperdjango.logging.access import AccessLogMiddleware  # noqa: E402
from hyperdjango.response import Response  # noqa: E402

REPO = HERE.parent
Work = Callable[[int], None]
MakeWork = Callable[[int], Work]


@dataclass(slots=True)
class _NullSink:
    """A sink that is entered and does nothing, declaring what it is told to."""

    serializes: bool = False

    def write(self, message: str, record: object) -> None:
        return

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _User:
    id: int
    pk: int


@dataclass(slots=True)
class _Request:
    request_id: str
    path: str
    method: str
    client_ip: str
    user: _User


def _own_request() -> _Request:
    return _Request(
        request_id=own_str("0123456789abcdef"),
        path=own_str("/api/books/42"),
        method=own_str("GET"),
        client_ip=own_str("203.0.113.7"),
        user=_User(id=42, pk=42),
    )


def _own_record() -> dict[str, RecordLevel | str | bool]:
    return {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": own_str("served a request"),
        "_raw": True,
    }


_DEVNULL = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115 — process-lifetime fixture handle
_DEVNULL_FD = os.open(os.devnull, os.O_WRONLY)
_CONSOLE_HANDLER = Handler(
    sink=ConsoleSink(stream=_DEVNULL, colorize=False), level_no=0
)
_LOCKED_HANDLER = Handler(sink=_NullSink(), level_no=0)
_QUIET_LOGGER = Logger(_core=Core())


# ── AccessLogMiddleware and its parts ───────────────────────────────────────


def make_access_mw(_index: int) -> Work:
    middleware = AccessLogMiddleware(logger_instance=_QUIET_LOGGER)
    request = _own_request()
    response = Response(body=own_bytes(b'{"ok":true}'), status=200)
    drive = drive_ready_coroutine

    async def call_next(_request: _Request) -> Response:
        return response

    def work(_i: int) -> None:
        drive(middleware(request, call_next))

    return work


def make_access_mw_global_logger(_index: int) -> Work:
    """The production shape: no logger passed, the module-level one is read,
    and the record is dispatched to a handler (the null one, no writer)."""
    middleware = AccessLogMiddleware()
    request = _own_request()
    response = Response(body=own_bytes(b'{"ok":true}'), status=200)
    drive = drive_ready_coroutine

    async def call_next(_request: _Request) -> Response:
        return response

    def work(_i: int) -> None:
        drive(middleware(request, call_next))

    return work


def make_ctxvar_set_reset(_index: int) -> Work:
    ctx = {"request_id": own_str("abc")}
    var = log_context

    def work(_i: int) -> None:
        token = var.set(ctx)
        var.reset(token)

    return work


def make_isinstance_mapping(_index: int) -> Work:
    user = _User(id=1, pk=1)

    def work(_i: int) -> None:
        isinstance(user, Mapping)

    return work


def make_perf_counter_module(_index: int) -> Work:
    def work(_i: int) -> None:
        time.perf_counter()

    return work


def make_quiet_info(_index: int) -> Work:
    method = own_str("GET")
    path = own_str("/api/books/42")

    def work(_i: int) -> None:
        _QUIET_LOGGER.info(
            "{} {} {} {:.1f}ms", method, path, 200, 1.5, status=200, duration_ms=1.5
        )

    return work


def make_coroutine_drive(_index: int) -> Work:
    """The floor under the middleware row: driving an async def that returns."""
    drive = drive_ready_coroutine

    async def body() -> int:
        return 1

    def work(_i: int) -> None:
        drive(body())

    return work


# ── Handler.emit and what is under it ───────────────────────────────────────


def make_emit_console_fd(_index: int) -> Work:
    record = _own_record()
    emit = _CONSOLE_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


def make_emit_locked(_index: int) -> Work:
    record = _own_record()
    emit = _LOCKED_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


def make_stream_write_flush(_index: int) -> Work:
    line = own_str("served a request\n")
    stream = _DEVNULL

    def work(_i: int) -> None:
        stream.write(line)
        stream.flush()

    return work


def make_stream_write(_index: int) -> Work:
    line = own_str("served a request\n")
    stream = _DEVNULL

    def work(_i: int) -> None:
        stream.write(line)

    return work


def make_console_sink_write(_index: int) -> Work:
    """ConsoleSink.write alone, the handler around it taken away."""
    line = own_str("served a request\n")
    record = _own_record()
    write = _CONSOLE_HANDLER.sink.write

    def work(_i: int) -> None:
        write(line, record)

    return work


def make_os_write_fd(_index: int) -> Work:
    line = own_bytes(b"served a request\n")
    fd = _DEVNULL_FD
    write = os.write

    def work(_i: int) -> None:
        write(fd, line)

    return work


_WRITER_RECORDS = 256


def make_writer_one_by_one(_index: int) -> Work:
    """What the background writer paid for a drained burst before batching:
    one ``emit`` — one write and one flush — per record. One op is a burst of
    ``_WRITER_RECORDS``; read the 1-thread column, the writer is one thread."""
    records = [_own_record() for _ in range(_WRITER_RECORDS)]
    emit = _CONSOLE_HANDLER.emit

    def work(_i: int) -> None:
        for record in records:
            emit(record)

    return work


def make_writer_batched(_index: int) -> Work:
    """The same burst through ``emit_many``: one joined write and one flush."""
    records = [_own_record() for _ in range(_WRITER_RECORDS)]
    emit_many = _CONSOLE_HANDLER.emit_many

    def work(_i: int) -> None:
        emit_many(records)

    return work


def make_lock_acquire_release(_index: int) -> Work:
    lock = _LOCKED_HANDLER._lock

    def work(_i: int) -> None:
        with lock:
            pass

    return work


# ── Logger._log, direct and enqueued ────────────────────────────────────────


def make_log_direct(_index: int) -> Work:
    """logger.info through the pinned core to one serializing null handler,
    no writer thread: the whole record build plus a direct emit."""
    message = own_str("served a request")

    def work(_i: int) -> None:
        logger.info(message)

    return work


def make_log_enqueued(_index: int) -> Work:
    """The same through the writer thread: record build plus the enqueue."""
    message = own_str("served a request")

    def work(_i: int) -> None:
        logger.info(message)

    return work


_SHARED_QUEUE: queue.SimpleQueue[tuple[int, int]] = queue.SimpleQueue()


def make_shared_queue_put_get(_index: int) -> Work:
    """One put and one get on the ONE queue every producer shares — the
    shape of the enqueue step, paired so the queue does not grow."""
    item = (_index, _index + 1000)
    shared = _SHARED_QUEUE

    def work(_i: int) -> None:
        shared.put(item)
        shared.get_nowait()

    return work


def make_owned_deque_append_popleft(_index: int) -> Work:
    """The same pair on a deque this thread alone holds: what an enqueue
    step costs when nothing about it is shared."""
    item = (_index, _index + 1000)
    owned: collections.deque[tuple[int, int]] = collections.deque()

    def work(_i: int) -> None:
        owned.append(item)
        owned.popleft()

    return work


#: One record's worth of hand-off: the stamp, a fresh dict, a handler tuple.
_HANDOFF_HANDLERS = immortal((object(),))
_HANDOFF_CLOCK = immortal(time.monotonic_ns)


@dataclass(slots=True)
class _Drainer:
    """A stand-in for the writer that only takes: every few milliseconds it
    pops everything each producer appended, rendering and writing nothing.
    What it costs the producers is the hand-off itself — the buffer shared
    with one other thread, and objects allocated on one thread and freed on
    another."""

    buffers: list[collections.deque[tuple[int, dict[str, str], tuple[object]]]] = field(
        default_factory=list
    )
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: bool = False

    def register(self) -> collections.deque[tuple[int, dict[str, str], tuple[object]]]:
        buffer: collections.deque[tuple[int, dict[str, str], tuple[object]]] = (
            collections.deque()
        )
        with self.lock:
            self.buffers.append(buffer)
            if not self.started:
                self.started = True
                threading.Thread(target=self.run, daemon=True).start()
        return buffer

    def run(self) -> None:
        pause = threading.Event()
        while True:
            for buffer in self.buffers:
                take = buffer.popleft
                for _ in range(len(buffer)):
                    take()
            pause.wait(0.005)


_DRAINER = _Drainer()


def make_buffer_handoff_drained(_index: int) -> Work:
    """A record-shaped append to this thread's own deque, taken by another
    thread: the enqueue step with everything but the hand-off removed."""
    message = own_str("served a request")
    buffer = _DRAINER.register()
    clock = _HANDOFF_CLOCK
    handlers = _HANDOFF_HANDLERS

    def work(_i: int) -> None:
        buffer.append((clock(), {"message": message}, handlers))

    return work


def make_buffer_handoff_drained_pinned_item(_index: int) -> Work:
    """The hand-off with nothing allocated: one pinned item appended and taken
    by the drainer. What is left is the deque the two threads share, and it
    scales. The difference from ``buffer_handoff_drained`` is what allocated
    items cost once eight producers outrun one consumer: the backlog of live
    containers triggers the cyclic collector, whose every pass stops all
    threads. Run with ``--no-gc`` and the two read the same."""
    buffer = _DRAINER.register()
    item = immortal((0, immortal({"message": "served a request"}), _HANDOFF_HANDLERS))

    def work(_i: int) -> None:
        buffer.append(item)

    return work


def make_buffer_self_drained(_index: int) -> Work:
    """The same append, emptied by the thread that appended — no other
    thread ever touches the deque or the objects in it."""
    message = own_str("served a request")
    buffer: collections.deque[tuple[int, dict[str, str], tuple[object]]] = (
        collections.deque()
    )
    clock = _HANDOFF_CLOCK
    handlers = _HANDOFF_HANDLERS

    def work(_i: int) -> None:
        buffer.append((clock(), {"message": message}, handlers))
        if len(buffer) >= 256:
            buffer.clear()

    return work


def make_current_thread(_index: int) -> Work:
    current = threading.current_thread

    def work(_i: int) -> None:
        ct = current()
        ct.ident  # noqa: B018 — the read is the subject
        ct.name  # noqa: B018

    return work


def make_own_thread_name(_index: int) -> Work:
    """This thread's own Thread object, found once: ``.name`` and ``.ident``
    through the class's properties."""
    ct = threading.current_thread()

    def work(_i: int) -> None:
        ct.name  # noqa: B018 — the read is the subject
        ct.ident  # noqa: B018

    return work


_PINNED_PROCESS = immortal(multiprocessing.current_process())
_PINNED_GETPID = immortal(os.getpid)


def make_pinned_process(_index: int) -> Work:
    """The process object pinned: ``.name`` and ``.pid`` read through it."""
    cp = _PINNED_PROCESS

    def work(_i: int) -> None:
        cp.name  # noqa: B018 — the read is the subject
        cp.pid  # noqa: B018

    return work


def make_getpid(_index: int) -> Work:
    getpid = _PINNED_GETPID

    def work(_i: int) -> None:
        getpid()

    return work


def make_current_process(_index: int) -> Work:
    current = multiprocessing.current_process

    def work(_i: int) -> None:
        cp = current()
        cp.pid  # noqa: B018 — the read is the subject
        cp.name  # noqa: B018

    return work


def make_handlers_copy(_index: int) -> Work:
    core = get_core()

    def work(_i: int) -> None:
        list(core.handlers.values())

    return work


def make_writer_alive(_index: int) -> Work:
    core = get_core()

    def work(_i: int) -> None:
        core.writer_started and core.writer_thread and core.writer_thread.is_alive()  # noqa: B015

    return work


def make_elapsed(_index: int) -> Work:
    now = utc_now

    def work(_i: int) -> None:
        now() - START_TIME

    return work


def make_record_objects(_index: int) -> Work:
    name = own_str("app.py")

    def work(_i: int) -> None:
        RecordLevel("INFO", 20, "")
        RecordFile(name, name)

    return work


def make_module_enabled(_index: int) -> Work:
    core = get_core()
    name = __name__

    def work(_i: int) -> None:
        core.is_module_enabled(name)

    return work


# ── Runner ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Subject:
    name: str
    make_work: MakeWork
    #: What the global logger's handler set must be while this runs.
    setup: str = "none"


SUBJECTS: tuple[Subject, ...] = (
    Subject("access_mw_quiet_logger", make_access_mw),
    Subject(
        "access_mw_global_logger_null_direct", make_access_mw_global_logger, "direct"
    ),
    Subject("ctxvar_set_reset", make_ctxvar_set_reset),
    Subject("isinstance_mapping_abc", make_isinstance_mapping),
    Subject("perf_counter_via_module", make_perf_counter_module),
    Subject("quiet_logger_info", make_quiet_info),
    Subject("coroutine_drive_floor", make_coroutine_drive),
    Subject("emit_console_fd", make_emit_console_fd),
    Subject("emit_locked_null", make_emit_locked),
    Subject("lock_acquire_release", make_lock_acquire_release),
    Subject("writer_burst_one_by_one", make_writer_one_by_one),
    Subject("writer_burst_batched", make_writer_batched),
    Subject("stream_write_flush", make_stream_write_flush),
    Subject("stream_write_only", make_stream_write),
    Subject("console_sink_write", make_console_sink_write),
    Subject("os_write_fd", make_os_write_fd),
    Subject("log_direct_null", make_log_direct, "direct"),
    Subject("log_enqueued_null", make_log_enqueued, "enqueued"),
    Subject("shared_queue_put_get", make_shared_queue_put_get),
    Subject("owned_deque_append_popleft", make_owned_deque_append_popleft),
    Subject("buffer_handoff_drained", make_buffer_handoff_drained),
    Subject(
        "buffer_handoff_drained_pinned_item", make_buffer_handoff_drained_pinned_item
    ),
    Subject("buffer_self_drained", make_buffer_self_drained),
    Subject("current_thread", make_current_thread),
    Subject("current_process", make_current_process),
    Subject("own_thread_name_ident", make_own_thread_name),
    Subject("pinned_process_name_pid", make_pinned_process),
    Subject("getpid_pinned", make_getpid),
    Subject("handlers_list_copy", make_handlers_copy, "direct"),
    Subject("writer_is_alive", make_writer_alive, "enqueued"),
    Subject("elapsed_since_start", make_elapsed),
    Subject("record_objects", make_record_objects),
    Subject("module_enabled", make_module_enabled),
)


def _install(setup: str) -> None:
    logger.remove()
    core = get_core()
    if setup == "direct":
        core.stop_writer()
        logger.add(
            _NullSink(serializes=True), level="DEBUG", format="{message}", enqueue=False
        )
    elif setup == "enqueued":
        logger.add(
            _NullSink(serializes=True), level="DEBUG", format="{message}", enqueue=True
        )


@dataclass(frozen=True, slots=True)
class Row:
    subject: str
    one: float
    wide: float
    speedup: float
    of_control: float
    #: Cyclic collections during the wide point's window. Each one stops every
    #: thread on the free-threaded build, so a subject that keeps many
    #: containers alive across a hand-off pays for them here.
    gc_wide: int


def _row(name: str, result: ScalingResult, control: ScalingResult, wide: int) -> Row:
    speedup = result.speedup_at(wide)
    return Row(
        subject=name,
        one=result.points[0].ops_per_sec,
        wide=result.points[-1].ops_per_sec,
        speedup=speedup,
        of_control=speedup / control.speedup_at(wide),
        gc_wide=result.points[-1].collections,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--seconds", type=float, default=0.2)
    parser.add_argument("--only", nargs="*", default=None)
    parser.add_argument(
        "--no-gc",
        action="store_true",
        help="disable the cyclic collector, to tell its stop-the-world pauses "
        "apart from contention",
    )
    args = parser.parse_args()
    if args.no_gc:
        gc.disable()
    threads = (1, args.threads)

    control = measure_control(threads, args.seconds)
    rows: list[Row] = []
    for subject in SUBJECTS:
        if args.only and subject.name not in args.only:
            continue
        _install(subject.setup)
        result = measure_scaling(
            subject.make_work, threads, args.seconds, label=subject.name, repeats=3
        )
        if subject.setup == "enqueued":
            logger.complete()
        rows.append(_row(subject.name, result, control, args.threads))
    logger.remove()
    get_core().stop_writer()

    lines = [
        f"log emission scaling — {args.label}, 1 vs {args.threads} threads, "
        f"control {control.speedup_at(args.threads):.2f}x",
        f"{'subject':40} {'1 thread':>14} {'wide':>14} {'speedup':>8} {'of ctl':>7} {'gc':>5}",
    ]
    for row in rows:
        lines.append(
            f"{row.subject:40} {row.one:14,.0f} {row.wide:14,.0f} "
            f"{row.speedup:7.2f}x {row.of_control:6.0%} {row.gc_wide:5d}"
        )
    text = "\n".join(lines)
    print(text)
    out = REPO / "logs" / f"bench_log_emit_{args.label}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "label": args.label,
                "threads": args.threads,
                "control_speedup": control.speedup_at(args.threads),
                "rows": [asdict(r) for r in rows],
            },
            indent=2,
        )
    )
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
