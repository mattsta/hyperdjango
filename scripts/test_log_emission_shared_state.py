#!/usr/bin/env python3
# hyper-test: unit
"""Log emission on the request path touches nothing every thread shares.

What was wrong. Three things put every logging thread through one shared
object per record or per request.

``AccessLogMiddleware.__call__`` asked ``isinstance(request.user, Mapping)`` on
every request. ``Mapping`` is an ABC: the answer goes through the ABC's
instance-check caches — weak sets every thread consults and updates — so the
middleware ran at 13 % of the machine's no-shared-state control at eight
threads with the log line itself discarded at the first comparison, and the
isinstance alone measured 6 %. The logger it wrote through was an ordinary
module-level object, and the middleware reached it per request.

``Logger._log`` built each record from shared state: it copied
``core.handlers.values()`` (a shared dict, whose copy takes its lock), asked
``threading.current_thread()`` (a lookup in the one table of every live
thread), subtracted an ordinary module-level ``START_TIME``, read an unpinned
tuple out of the module-enabled cache and the level table, allocated four
record objects of unpinned heap types, and decided whether to enqueue by
walking ``writer_thread.is_alive()`` through three ordinary objects. Each of
those measured between 3 % and 18 % of control on its own.

The background writer wrote and flushed one record at a time: one write(2)
per record on a descriptor every record shares, so a burst of N records cost
N system calls on the single thread every enqueued record waits for.

Why it mattered. The access log is one record per request; with it installed
the whole request path runs through these reads. A shared read is paid by
every thread at once, and throughput FELL as threads were added.

What the fix is. The middleware tries the user's attributes and reads a
mapping by key only when they are absent, and pins itself and the logger it
resolved once at construction. ``_log`` reads a pinned dispatch snapshot
republished on add/remove, the calling thread's Thread object from its own
native slot, a pinned ``START_TIME``, pinned cache entries and level entries,
pinned record classes, one pinned ``writer_started`` flag that the writer
clears as it exits and a forked child clears at the fork; it merges shared
extra tables only when they hold something. The writer drains what is
buffered in batches of up to ``WRITER_BATCH`` and hands each destination its
share in one ``emit_many`` — one joined write and one flush for a console or
JSON sink. Records buffered behind a stop, or appended after the writer's last
drain, are written rather than stranded. (The enqueue step itself — per-thread
buffers merged by the writer, ``complete()`` across threads, the fork child —
is proved in ``scripts/test_log_enqueue_per_thread.py``.)

What this proves. Every record from every thread reaches the destination
exactly once with each thread's records in the order it logged them; a drained
burst is a handful of writes, not one per record; a record buffered behind the
stop, or appended as the writer left, is written; a sink that logs from inside
a batch write loses only its own re-entrant record and does not deadlock; the
middleware never consults the Mapping ABC for a user object and still reads a
mapping user by key; a renamed thread is reported by its new name;
``configure(extra=)`` keeps the pinned table and the documented precedence;
and every object the request path reads is pinned.

Measured peak RSS: below the runner sampler resolution; this file writes a few
thousand short lines to in-memory streams.
"""

import io
import math
import multiprocessing
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

from hyperdjango.immortal import is_immortal
from hyperdjango.logging import logger as global_logger
from hyperdjango.logging._core import (
    START_TIME,
    WRITER_BATCH,
    Core,
    _monotonic_ns,
    get_core,
)
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import (
    NO_EXCEPTION,
    LogRecord,
    RecordFile,
    RecordLevel,
    RecordProcess,
    RecordThread,
)
from hyperdjango.logging._sinks import ConsoleSink
from hyperdjango.logging._threadlog import ThreadLog
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main

#: Threads and records per thread for the ordering check. Enough interleaving
#: that a writer reordering within a thread would show; small enough to be
#: instant.
_THREADS = 8
_PER_THREAD = 500

#: Records queued behind a blocked writer, so the next wake-up has a burst.
_BURST = 1000

#: How long any wait in this file may take before it is a failure rather than
#: a slow host. Every wait is on a condition; this only bounds a hang.
_WAIT_SECONDS = 10.0


@dataclass(slots=True)
class _Lines:
    """A sink that keeps each rendered line, with no batch method."""

    lines: list[str] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message.rstrip("\n"))

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _GatedBatchSink:
    """A batch sink whose FIRST batch blocks until the test opens the gate.

    While the writer is parked inside that first write, the test queues more;
    when the gate opens, what the writer finds queued is a burst.
    """

    entered: threading.Event = field(default_factory=threading.Event)
    gate: threading.Event = field(default_factory=threading.Event)
    lines: list[str] = field(default_factory=list)
    batch_calls: int = 0
    single_calls: int = 0
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.single_calls += 1
        self.lines.append(message.rstrip("\n"))

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        self.batch_calls += 1
        if self.batch_calls == 1:
            self.entered.set()
            self.gate.wait(_WAIT_SECONDS)
        self.lines.extend(message.rstrip("\n") for message, _record in lines)

    def stop(self) -> None:
        return


def _fresh_logger() -> tuple[Core, Logger]:
    core = Core()
    return core, Logger(_core=core)


def check_the_writer_writes_every_record_in_thread_order() -> None:
    core, log = _fresh_logger()
    stream = io.StringIO()
    log.add(
        ConsoleSink(stream=stream, colorize=False),
        level="DEBUG",
        format="{message}",
        enqueue=True,
    )

    def produce(index: int) -> None:
        for n in range(_PER_THREAD):
            log.info("t{}:{}", index, n)

    threads = [threading.Thread(target=produce, args=(i,)) for i in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    log.complete()
    lines = stream.getvalue().splitlines()
    log.shutdown()

    expected = {f"t{i}:{n}" for i in range(_THREADS) for n in range(_PER_THREAD)}
    check(
        "every record from every thread reached the stream exactly once",
        len(lines) == len(expected) and set(lines) == expected,
        f"{len(lines)} lines, {len(set(lines))} distinct, want {len(expected)}",
    )
    seen: dict[str, int] = {}
    out_of_order: list[str] = []
    for line in lines:
        thread_tag, _, seq = line.partition(":")
        n = int(seq)
        if seen.get(thread_tag, -1) >= n:
            out_of_order.append(line)
        seen[thread_tag] = n
    check(
        "each thread's records arrived in the order that thread logged them",
        out_of_order == [],
        f"out of order: {out_of_order[:5]}",
    )


def check_a_drained_burst_is_a_handful_of_writes() -> None:
    core, log = _fresh_logger()
    sink = _GatedBatchSink()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    log.info("first")
    parked = sink.entered.wait(_WAIT_SECONDS)
    for n in range(_BURST):
        log.info("burst {}", n)
    sink.gate.set()
    log.complete()
    log.shutdown()

    check("the writer reached the sink", parked, "first batch never arrived")
    want = ["first"] + [f"burst {n}" for n in range(_BURST)]
    check(
        "the burst reached the sink whole and in order",
        sink.lines == want,
        f"{len(sink.lines)} lines, first mismatch at "
        f"{next((i for i, (a, b) in enumerate(zip(sink.lines, want, strict=False)) if a != b), None)}",
    )
    ceiling = 2 + math.ceil(_BURST / WRITER_BATCH)
    check(
        f"the burst of {_BURST} was written in at most {ceiling} batch writes",
        sink.batch_calls <= ceiling and sink.single_calls == 0,
        f"{sink.batch_calls} batch writes, {sink.single_calls} single writes",
    )


def check_records_behind_the_stop_are_written() -> None:
    core, log = _fresh_logger()
    sink = _GatedBatchSink()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    writer = core.writer_thread
    log.info("A")
    sink.entered.wait(_WAIT_SECONDS)
    core.stopping = True
    core.wake.set()
    log.info("B")
    sink.gate.set()
    writer.join(_WAIT_SECONDS)

    check("the writer stopped when asked", not writer.is_alive())
    check(
        "the writer cleared its own flag on the way out",
        core.writer_started is False,
    )
    check(
        "a record buffered behind the stop was written, not stranded",
        sink.lines == ["A", "B"],
        f"lines={sink.lines}",
    )
    log.info("C")
    check(
        "with no writer, a record is written in place",
        sink.lines == ["A", "B", "C"],
        f"lines={sink.lines}",
    )
    log.remove()


class _WriterLeavesDuringAppend(Core):
    """A core whose writer leaves just as a producer appends.

    ``wake_writer`` is what a producer calls right after its append when the
    writer is idle; clearing ``writer_started`` there is exactly the
    interleaving where the writer exits between a producer's check and its
    append, after its own last drain.
    """

    def wake_writer(self) -> None:
        self.writer_started = False


def check_a_record_appended_as_the_writer_left_is_written() -> None:
    core = _WriterLeavesDuringAppend()
    log = Logger(_core=core)
    sink = _Lines()
    log.add(sink, level="DEBUG", format="{message}", enqueue=False)
    core.writer_started = True
    core.writer_idle = True
    log.info("late")
    check(
        "the producer that found the writer gone wrote its own record",
        sink.lines == ["late"],
        f"lines={sink.lines}",
    )
    check(
        "nothing was left in any buffer",
        not any(core.buffers) and core.held == [],
    )
    log.remove()


def check_a_sink_logging_from_its_batch_write_loses_only_that_record() -> None:
    core, log = _fresh_logger()
    other = _Lines()
    log.add(other, level="DEBUG", format="{message}", enqueue=False)

    @dataclass(slots=True)
    class _Chatty:
        lines: list[str] = field(default_factory=list)

        def write(self, message: str, record: LogRecord) -> None:
            self.lines.append(message.rstrip("\n"))

        def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
            log.info("inner")
            self.lines.extend(m.rstrip("\n") for m, _r in lines)

        def stop(self) -> None:
            return

    chatty = _Chatty()
    handler_id = log.add(chatty, level="DEBUG", format="{message}", enqueue=False)
    handler = core.handlers[handler_id]
    finished = threading.Event()

    def run() -> None:
        handler.emit_many(
            [{"level": RecordLevel("INFO", 20, ""), "message": "outer", "_raw": True}]
        )
        finished.set()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(_WAIT_SECONDS)
    check(
        "a sink logging from inside its batch write does not deadlock",
        finished.is_set(),
    )
    check(
        "the re-entrant record is dropped on the handler it re-entered",
        chatty.lines == ["outer"],
        f"lines={chatty.lines}",
    )
    check(
        "and still reaches every other handler",
        other.lines == ["inner"],
        f"lines={other.lines}",
    )
    log.remove()


class _CountingUser:
    """A user object that counts every read of its ``__class__``.

    An ABC instance check reads ``__class__`` off the instance; the
    middleware's own reads (``.id``, ``.pk``) do not. A count of zero means
    nothing asked the Mapping ABC about this user.
    """

    def __init__(self, uid: int) -> None:
        self.id = uid
        self.pk = uid
        self.class_reads = 0

    @property
    def __class__(self) -> type:
        self.class_reads += 1
        return _CountingUser


@dataclass(slots=True)
class _Request:
    user: object
    request_id: str = "req"
    path: str = "/x"
    method: str = "GET"
    client_ip: str = "203.0.113.7"


@dataclass(slots=True)
class _Records:
    """A sink that keeps the records themselves."""

    records: list[LogRecord] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.records.append(record)

    def stop(self) -> None:
        return

    def user_ids_inside(self) -> list[int | None]:
        """The user id on each record logged while a request was in flight."""
        return [r["extra"]["user_id"] for r in self.records if r["message"] == "inner"]


def _drive(middleware: AccessLogMiddleware, request: _Request, log: Logger) -> Response:
    """One request through the middleware; the handler logs one record,
    which is where the request's context — the user id — is observable."""
    response = Response(body=b"", status=200)

    async def call_next(_request: _Request) -> Response:
        log.info("inner")
        return response

    coro = middleware(request, call_next)
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("the middleware suspended on a ready response")


def check_the_access_log_never_asks_the_mapping_abc() -> None:
    core, log = _fresh_logger()
    sink = _Records()
    log.add(sink, level="DEBUG", enqueue=False)
    middleware = AccessLogMiddleware(logger_instance=log)

    user = _CountingUser(41)
    _drive(middleware, _Request(user=user), log)
    check(
        "the Mapping ABC was never consulted for a user object",
        user.class_reads == 0,
        f"__class__ read {user.class_reads} times",
    )
    check(
        "an object user is still identified by .id",
        sink.user_ids_inside() == [41],
        f"user ids={sink.user_ids_inside()}",
    )

    class _SessionPayload(dict):
        pass

    for payload, want in (
        ({"id": 42}, 42),
        ({"pk": 7}, 7),
        (_SessionPayload(id=5), 5),
    ):
        sink.records.clear()
        _drive(middleware, _Request(user=payload), log)
        check(
            f"a mapping user {type(payload).__name__}{dict(payload)} is read by key",
            sink.user_ids_inside() == [want],
            f"user ids={sink.user_ids_inside()}",
        )
    check(
        "the Mapping ABC still answers for a mapping — nothing was patched",
        isinstance(_SessionPayload(), Mapping),
    )
    check(
        "the middleware and the logger it resolved are pinned",
        is_immortal(middleware)
        and is_immortal(middleware._logger)
        and is_immortal(log._core),
    )
    log.remove()


def check_a_renamed_thread_is_reported_by_its_new_name() -> None:
    core, log = _fresh_logger()
    records: list[LogRecord] = []

    @dataclass(slots=True)
    class _Keep:
        def write(self, message: str, record: LogRecord) -> None:
            records.append(record)

        def stop(self) -> None:
            return

    log.add(_Keep(), level="DEBUG", enqueue=False)

    def body() -> None:
        log.info("before")
        threading.current_thread().name = "renamed-worker"
        log.info("after")

    worker = threading.Thread(target=body, name="original-worker")
    worker.start()
    worker.join()
    log.info("main")
    names = [r["thread"].name for r in records]
    idents = [r["thread"].id for r in records]
    check(
        "the record carries the thread's name at the time it logged",
        names == ["original-worker", "renamed-worker", threading.main_thread().name],
        f"names={names}",
    )
    check(
        "and each thread's own ident",
        idents[0] == idents[1] == worker.ident and idents[2] == threading.get_ident(),
        f"idents={idents}",
    )
    log.remove()


def check_configure_extra_keeps_the_table_and_the_precedence() -> None:
    core, log = _fresh_logger()
    records: list[LogRecord] = []

    @dataclass(slots=True)
    class _Keep:
        def write(self, message: str, record: LogRecord) -> None:
            records.append(record)

        def stop(self) -> None:
            return

    log.add(_Keep(), level="DEBUG", enqueue=False)
    table = core.extra
    log.configure(extra={"a": 1, "b": 1})
    check(
        "configure(extra=) fills the core's own table in place",
        core.extra is table and core.extra == {"a": 1, "b": 1},
        f"same={core.extra is table} extra={core.extra}",
    )
    with log.contextualize(b=2, c=2):
        log.bind(c=3, d=3).info("x", d=4)
    log.info("plain")
    check(
        "global < context < bound < call, as documented",
        records[0]["extra"] == {"a": 1, "b": 2, "c": 3, "d": 4},
        f"extra={records[0]['extra']}",
    )
    check(
        "a record with nothing bound carries the global extra, as its own dict",
        records[1]["extra"] == {"a": 1, "b": 1} and records[1]["extra"] is not table,
        f"extra={records[1]['extra']}",
    )
    log.remove()


def check_what_a_record_reads_is_pinned() -> None:
    sink = _Lines()
    handler_id = global_logger.add(sink, level="DEBUG", enqueue=False)
    core = get_core()
    try:
        global_logger.info("pin probe")
        check("START_TIME is pinned", is_immortal(START_TIME))
        check("NO_EXCEPTION is pinned", is_immortal(NO_EXCEPTION))
        unpinned = [
            cls.__name__
            for cls in (RecordLevel, RecordFile, RecordThread, RecordProcess)
            if not (is_immortal(cls) and is_immortal(cls.__mro__))
        ]
        check(
            "the record classes and their MROs are pinned",
            unpinned == [],
            str(unpinned),
        )
        celled = {
            cls.__name__: cls.__init__.__code__.co_freevars
            for cls in (RecordLevel, RecordFile, RecordThread, RecordProcess)
            if cls.__init__.__code__.co_freevars
        }
        check(
            "the record constructors read no closure cell",
            celled == {},
            f"free variables: {celled}",
        )
        level = RecordLevel("INFO", 20)
        check(
            "and still build the same frozen record",
            (level.name, level.no, level.icon) == ("INFO", 20, "")
            and RecordThread(id=7, name="w") == RecordThread(7, "w"),
        )
        check(
            "the dispatch snapshots are pinned, and the synchronous one names the handler",
            is_immortal(core.dispatch)
            and is_immortal(core.direct)
            and core.handlers[handler_id] in core.direct
            and core.handlers[handler_id] not in core.dispatch,
        )
        entry = core.enabled_cache.get(__name__)
        check(
            "the module-enabled entry a record fetched is pinned",
            entry is not None and is_immortal(entry),
            f"entry={entry!r}",
        )
        check(
            "the level entries are pinned",
            all(is_immortal(v) for v in core.levels_lookup.values()),
        )
        check(
            "the process object is pinned",
            is_immortal(multiprocessing.current_process()),
        )
        check(
            "the global logger and the tables _log reads off it are pinned",
            is_immortal(global_logger)
            and is_immortal(global_logger._extra)
            and is_immortal(global_logger._patchers),
        )
        check(
            "the clock a buffered record is stamped with is pinned",
            is_immortal(_monotonic_ns),
        )
        check(
            "the per-thread log class and its MRO are pinned",
            is_immortal(ThreadLog) and is_immortal(ThreadLog.__mro__),
        )
    finally:
        global_logger.remove(handler_id)


def main() -> bool:
    check_the_writer_writes_every_record_in_thread_order()
    check_a_drained_burst_is_a_handful_of_writes()
    check_records_behind_the_stop_are_written()
    check_a_record_appended_as_the_writer_left_is_written()
    check_a_sink_logging_from_its_batch_write_loses_only_that_record()
    check_the_access_log_never_asks_the_mapping_abc()
    check_a_renamed_thread_is_reported_by_its_new_name()
    check_configure_extra_keeps_the_table_and_the_precedence()
    check_what_a_record_reads_is_pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
