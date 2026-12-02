"""Log emission: one record through one handler every thread shares.

``AccessLogMiddleware`` emits one record per request, so ``Handler.emit`` is a
per-request path whether or not an application logs anything else, and a
configured application has ONE handler per destination that every serving
thread reaches. That shape is what is registered here: a module-level handler
and a per-thread record.

What a destination serializes on is the ceiling of any emission through it —
one file cannot be written by twenty-four threads at once — and an application
shares its destination on purpose. What was never inherent is a SECOND
serialized section in front of that one, which is what the handler's lock was
until a sink could declare that it serializes itself.

So three rows, each with one meaning. ``logger_emit`` is emission through a
sink that declares itself and does nothing else: the handler's own cost, with
no destination inside it. ``logger_emit_locked_sink`` is the same record
through the same do-nothing sink with no declaration, so the handler takes its
lock — the pair isolates that lock and nothing else. ``logger_emit_console_fd``
is a real ``ConsoleSink`` onto one file descriptor, which is what an
application configured for stderr has, and is the ceiling the other two are
read against. The lock row and the descriptor row are reference rows: each is
a floor an emission shape inherits (a lone lock acquire and release, one text
stream's write and flush), not a path to fix. ``logger_emit_shared`` is the
first harness's shape, kept under its name as a reference too.

What an application runs is ``logger.info``, so two platform rows drive that
through the public API: ``logger_info_in_place`` with the handler on the
calling thread (``enqueue=False``) and ``logger_info_enqueued`` through the
core's background writer (``enqueue=True``, the default). Everything a record
costs BEFORE a handler sees it — the part the emit rows skip by handing the
handler a record already built — is on those two curves.

The sink used to count what it received, which was fine while the handler's
lock was in front of it and became the ceiling itself once the lock was gone:
a shared counter incremented per record is the thing these rows would then be
measuring. The re-entrancy guard's storage is per (thread, handler) and is
read and written on every record; these curves are also where a change to
where that guard lives shows up. ``scripts/bench_thread_owned_state_scaling.py``
carries a companion ``logger_emit`` row with a handler per thread, which
isolates the guard from everything shared when the readings have to be told
apart.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import (
    drive_ready_coroutine,
    own_bytes,
    own_str,
)
from hyperdjango.logging import Logger, pin_logger
from hyperdjango.logging._core import Core
from hyperdjango.logging._handler import Handler
from hyperdjango.logging._record import RecordLevel
from hyperdjango.logging._sinks import ConsoleSink
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.response import Response

_HANDLER_COVERS = ("hyperdjango/logging/_handler.py",)


@dataclass(slots=True)
class _NullSink:
    """A sink that exists, is entered, and does nothing.

    A real destination's write dominates everything around it, which would make
    this curve a measurement of a file descriptor; so would a counter, once the
    handler's lock stopped standing in front of it — an attribute incremented
    per record by twenty-four threads is a shared write and would become the
    ceiling these rows exist to look underneath. Doing nothing keeps the call
    through the protocol in the path and nothing else.

    ``serializes`` is a constructor argument because the two rows that differ
    only by the handler's lock differ only by this.
    """

    serializes: bool = False

    def write(self, message: str, record: object) -> None:
        return

    def stop(self) -> None:
        return


#: One handler for the process, as a configured application has, over a sink
#: that serializes itself: the handler writes through without its lock.
_HANDLER = Handler(sink=_NullSink(serializes=True), level_no=0)

#: The same, over a sink that declares nothing, so the handler's lock is in
#: the path. Everything else about the two is identical.
_LOCKED_HANDLER = Handler(sink=_NullSink(), level_no=0)

#: A second one configured above the records offered to it, so `emit` returns
#: on its first comparison.
_QUIET_HANDLER = Handler(sink=_NullSink(serializes=True), level_no=20)

#: A real destination: one console sink over one file descriptor, opened for
#: the life of the process. ``/dev/null`` is a file like any other to the io
#: layer and to the kernel — a write is a write — and it keeps a benchmark
#: that emits millions of records from filling a disk.
_DEVNULL = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115 — process-lifetime fixture handle
_CONSOLE_HANDLER = Handler(
    sink=ConsoleSink(stream=_DEVNULL, colorize=False), level_no=0
)


def make_logger_emit(_index: int) -> Callable[[int], None]:
    """This thread's record, emitted through the shared handler.

    The record is built per thread — including its message string, which
    ``own_str`` keeps off the interned literal — because a record is what a
    caller hands in and a shared one would put its own reference count in the
    loop. ``_raw`` skips formatting, which belongs to the format engine rather
    than to emission.
    """
    record = {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": own_str("served a request"),
        "_raw": True,
    }
    emit = _HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


@register
def _logger_emit() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_emit",
        area="logging",
        make_work=make_logger_emit,
        description=(
            "Handler.emit of one record through one shared handler, "
            "over a sink that serializes itself"
        ),
        covers=_HANDLER_COVERS,
    )


def make_logger_emit_locked_sink(_index: int) -> Callable[[int], None]:
    """The same record, through a sink that declares nothing.

    The handler takes its lock around the write, which is what every record
    used to cost and what a sink written before the declaration existed still
    costs. Read against ``logger_emit``, the difference between the two curves
    is that lock and nothing else: same handler shape, same record, same sink
    class, same empty write.
    """
    record = {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": own_str("served a request"),
        "_raw": True,
    }
    emit = _LOCKED_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


@register
def _logger_emit_locked_sink() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_emit_locked_sink",
        area="logging",
        make_work=make_logger_emit_locked_sink,
        description=(
            "Handler.emit through one shared handler whose sink keeps the "
            "handler's lock"
        ),
        covers=_HANDLER_COVERS,
        reference=(
            "The handler's lock and nothing else. A sink that does not declare "
            "that it serializes itself needs that lock, and a lone acquire and "
            "release on one lock measures the same share of the control, so the "
            "row is the floor of that shape rather than a path to fix."
        ),
    )


def make_logger_emit_console_fd(_index: int) -> Callable[[int], None]:
    """One record to a real console sink over one file descriptor.

    The ceiling. Whatever the handler costs, an application that logs to a
    stream reaches that stream, and one stream is one object with one critical
    section in front of one descriptor. This row says what that floor is, so
    the emission rows above it can be read as "how much of the destination's
    cost is the destination's".
    """
    record = {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": own_str("served a request"),
        "_raw": True,
    }
    emit = _CONSOLE_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


@register
def _logger_emit_console_fd() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_emit_console_fd",
        area="logging",
        make_work=make_logger_emit_console_fd,
        description="Handler.emit through a console sink on one file descriptor",
        covers=_HANDLER_COVERS,
        reference=(
            "One text stream's write and flush per record, synchronously, which "
            "is what enqueue=False asks for: the stream's own write and flush "
            "measure the same few per cent alone, and a raw os.write on one "
            "descriptor barely more, so this is the destination's floor; the "
            "enqueued path writes it in batches from one thread."
        ),
    )


def make_logger_emit_suppressed(_index: int) -> Callable[[int], None]:
    """A record the handler will NOT emit, offered to the shared handler.

    The commonest call a configured application makes: a debug line reaching a
    handler configured above it. ``emit`` returns on its first comparison, so
    nothing is formatted, no guard is taken and no sink is called — what is
    left is reaching into a handler every thread shares.
    """
    record = {
        "level": RecordLevel(name="DEBUG", no=10, icon=""),
        "message": own_str("a debug line nobody asked for"),
        "_raw": True,
    }
    emit = _QUIET_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


@dataclass(slots=True)
class _CountingSink:
    """The sink the first harness measured through: it keeps a count, and says
    nothing about writing from several threads, so the handler keeps its lock
    around every write and the count is shared state inside that lock."""

    written: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1

    def stop(self) -> None:
        return


#: One handler for the process over the counting sink, as the harness built it.
_COUNTING_HANDLER = Handler(sink=_CountingSink(), level_no=0)


def make_logger_emit_shared(_index: int) -> Callable[[int], None]:
    """``Handler.emit`` through one shared handler over a counting sink.

    The shape ``scripts/bench_thread_owned_state_scaling.py`` first measured
    under this name, at 0.7x on twenty-four threads: the handler's lock around
    a write that increments one shared counter. It is registered so that first
    reading has a successor the sweep re-reads, and it is a reference row —
    ``logger_emit_locked_sink`` is the same lock without the counter, and the
    rows an application actually runs are ``logger_info_in_place`` and
    ``logger_info_enqueued`` below.
    """
    record = {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": own_str("served a request"),
        "_raw": True,
    }
    emit = _COUNTING_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


@register
def _logger_emit_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_emit_shared",
        area="logging",
        make_work=make_logger_emit_shared,
        description=(
            "Handler.emit through one shared handler whose sink counts under "
            "the handler's lock, the first harness's shape"
        ),
        covers=_HANDLER_COVERS,
        reference=(
            "The shape the first harness measured under this name: the "
            "handler's lock around a sink that keeps a shared count. The lock "
            "is what a sink that makes no promise needs, and a lone acquire "
            "and release measures the same share of the control; "
            "logger_info_in_place and logger_info_enqueued are what an "
            "application runs."
        ),
    )


# ── logger.info, the call an application makes ─────────────────────────────
#
# Every row above hands ``Handler.emit`` a record that is already built. What
# an application runs is ``logger.info(...)``: the level gate, the frame and
# module lookup, the clock, the thread and process records, the extra merge,
# the format, and then either the handler in place (``enqueue=False``) or one
# put on the core's queue for its background writer (``enqueue=True``, the
# default). These two rows drive that through the public API — ``add`` and
# ``info`` on a logger pinned the way the module logger is — each over a core
# of its own, because the process core carries the default stderr sink and a
# measurement must not write there. The call is the access line
# ``AccessLogMiddleware`` emits, with this thread's own arguments.

#: The template, keyword fields and level the access line carries.
_ACCESS_TEMPLATE = "{} {} {} {:.1f}ms"


def _app_logger(*, enqueue: bool) -> Logger:
    """A logger with one handler over a null sink, pinned for the process."""
    log = Logger(_core=Core())
    log.add(
        _NullSink(serializes=True), level="INFO", format="{message}", enqueue=enqueue
    )
    return pin_logger(log)


_IN_PLACE_LOGGER = _app_logger(enqueue=False)
_ENQUEUED_LOGGER = _app_logger(enqueue=True)


def _make_access_line(log: Logger, index: int) -> Callable[[int], None]:
    info = log.info
    template = own_str(_ACCESS_TEMPLATE)
    method = own_str("GET")
    path = own_str("/api/books/42")
    duration_ms = 1.25 + index

    def work(_i: int) -> None:
        info(
            template,
            method,
            path,
            200,
            duration_ms,
            status=200,
            duration_ms=duration_ms,
        )

    return work


def make_logger_info_in_place(index: int) -> Callable[[int], None]:
    """``logger.info`` with the handler run on the calling thread."""
    return _make_access_line(_IN_PLACE_LOGGER, index)


def make_logger_info_enqueued(index: int) -> Callable[[int], None]:
    """``logger.info`` appended to this thread's buffer for the background writer.

    What the calling thread pays is the record, its rendered line and the
    append to its own buffer; the writer only writes the lines, in batches,
    into a sink that does nothing. A thread a whole buffer ahead of the writer
    runs the drain itself, so the backlog cannot grow for the length of a
    measurement, and neither can the collector's work over it.
    """
    return _make_access_line(_ENQUEUED_LOGGER, index)


def _drain_enqueued() -> None:
    """Wait for the writer to finish what the measurement queued."""
    _ENQUEUED_LOGGER.complete()


_LOGGER_COVERS = ("hyperdjango/logging/_logger.py", "hyperdjango/logging/_handler.py")


@register
def _logger_info_in_place() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_info_in_place",
        area="logging",
        make_work=make_logger_info_in_place,
        description=(
            "logger.info of the access line, handler run in place "
            "(enqueue=False) over a sink that serializes itself"
        ),
        covers=_LOGGER_COVERS,
    )


@register
def _logger_info_enqueued() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_info_enqueued",
        area="logging",
        make_work=make_logger_info_enqueued,
        description=(
            "logger.info of the access line put on the background writer's "
            "queue (enqueue=True, the default)"
        ),
        covers=_LOGGER_COVERS,
        teardown=_drain_enqueued,
    )


def make_logger_bind(_index: int) -> Callable[[int], None]:
    """``logger.bind(request_id=...)`` off the process's pinned logger.

    What a handler that tags its lines with a request id does once per
    request: one new Logger over the shared core, holding this thread's own
    field. The logger it binds off is shared and pinned; the bound one is the
    thread's own and dropped at once.
    """
    bind = _IN_PLACE_LOGGER.bind
    request_id = own_str("0123456789abcdef")

    def work(_i: int) -> None:
        bind(request_id=request_id)

    return work


@register
def _logger_bind() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_bind",
        area="logging",
        make_work=make_logger_bind,
        description="Logger.bind of one request field off a pinned logger",
        covers=("hyperdjango/logging/_logger.py",),
    )


@register
def _logger_emit_suppressed() -> ScalingWorkload:
    return ScalingWorkload(
        name="logger_emit_suppressed",
        area="logging",
        make_work=make_logger_emit_suppressed,
        description="Handler.emit of a record below the handler's level",
        covers=_HANDLER_COVERS,
    )


# ── The middleware around the emission ───────────────────────────────────────
#
# Emission is what a record costs once it has been offered to a handler.
# ``AccessLogMiddleware.__call__`` is what every request costs to get there:
# it reads five fields off the request, sets a context variable, awaits the
# rest of the chain, reads the status off what came back, and emits. It ran
# an ``import`` statement inside itself as well — a ``sys.modules`` probe and
# an incref on a shared module on every request — which is why this row
# exists. The handler underneath is the quiet one, so the record is discarded
# on its first comparison and the curve is the middleware's own shape rather
# than a second reading of ``logger_emit``.


@dataclass(slots=True)
class _FakeUser:
    """What the middleware reads off ``request.user``: an id and a pk."""

    id: int
    pk: int


@dataclass(slots=True)
class _FakeRequest:
    """Exactly the five fields the middleware reads, and nothing else."""

    request_id: str
    path: str
    method: str
    client_ip: str
    user: _FakeUser


#: A logger over a core with no handlers: min_level is 100, so the access line
#: is discarded on its first comparison. Emission has its own rows above; this
#: one is about what the middleware costs to reach it.
_QUIET_LOGGER = Logger(_core=Core())


def make_access_log_middleware_call(_index: int) -> Callable[[int], None]:
    """One request through ``AccessLogMiddleware``, end to end.

    The request, the user and the response are this thread's own, as they are
    in a served process. What is shared is the middleware instance, the
    logger, the context variable and — until this package — the import system
    the body reached through on every call.
    """
    middleware = AccessLogMiddleware(logger_instance=_QUIET_LOGGER)
    request = _FakeRequest(
        request_id=own_str("0123456789abcdef"),
        path=own_str("/api/books/42"),
        method=own_str("GET"),
        client_ip=own_str("203.0.113.7"),
        user=_FakeUser(id=42, pk=42),
    )
    response = Response(body=own_bytes(b'{"ok":true}'), status=200)
    drive = drive_ready_coroutine

    async def call_next(_request: object) -> Response:
        return response

    def work(_i: int) -> None:
        drive(middleware(request, call_next))

    return work


@register
def _access_log_middleware_call() -> ScalingWorkload:
    return ScalingWorkload(
        name="access_log_middleware_call",
        area="logging",
        make_work=make_access_log_middleware_call,
        description=(
            "AccessLogMiddleware.__call__ around a ready response, the "
            "per-request wrapper in front of emission"
        ),
        covers=("hyperdjango/logging/access.py",),
    )
