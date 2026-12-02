#!/usr/bin/env python3
# hyper-test: unit
"""A sink that serializes itself is written without the handler's lock.

What was wrong. ``Handler.emit`` took the handler's one lock around every sink
write. A handler is shared by every thread that logs — that is what a
configured destination is — so emission was one serialized critical section for
the whole process. Measured at twenty-four threads, ``Handler.emit`` through
one shared handler ran at twelve per cent of the machine's no-shared-state
control while LOSING throughput as threads arrived (0.67x), and the empty lock
on its own measured 1.06x against a 5.43x control.

Why it mattered. ``AccessLogMiddleware`` emits one record per request, so
emission is a per-request path in any served process whether or not the
application logs anything of its own, and every thread serving a request queued
behind every other thread's log line.

What the fix is. Whether two threads can be inside a write at once is a
property of the DESTINATION, and only the sink knows it. A sink now DECLARES
``serializes = True`` when its write is one atomic call or when it takes
whatever exclusion it needs itself, and the handler stops wrapping that write
in a lock nothing needs. A sink that does not declare it keeps the lock, which
is what every sink written before the declaration existed gets. The shipped
console and JSON sinks declare it when the stream they actually hold is one of
the interpreter's own io types, whose ``write`` runs inside that object's
critical section on the free-threaded build; the file sink declares it and
holds its OWN lock across the write and the rotation that write may trigger,
because a rotation closes the handle and a writer inside a write when that
happens cannot be told afterwards whether its line landed — measured here,
trusting a successful write lost 41 of 4800 records over a hundred rotations
and retrying a failed one duplicated 62.

What this proves. A declared sink is entered by many threads at once (the
proof is a barrier every thread must reach, which cannot be met while a lock
admits one at a time) and still receives every record whole and exactly once,
in each thread's own emission order; an undeclared sink is still entered by one
thread at a time; the interpreter's io write really is atomic, which is what
the console and JSON declarations rest on, and a console sink driven by
twenty-four unlocked threads onto one real file descriptor — the production
shape, which is what stderr is — puts every line in the file whole and once;
a file sink rotated by twenty-four
concurrent writers loses no record and splits no line, under both the size
policy and a predicate policy; a stopped sink does not resurrect its file; the
re-entrancy guard still drops a record a sink logs during its own write; and
``enqueue=True``, the default, is unchanged — one background writer emits, and
every record arrives.

Reverting the lock drop in ``Handler.emit`` — taking ``self._lock`` around the
write whatever the sink declared — fails "every thread was inside the declared
sink's write at once" and the concurrency-count checks beside it.

Measured peak RSS: 141.5 MB. Most of that is the interpreter; the file's own
share is the 48000 four-hundred-byte lines one check holds in a list to count
them, about 21 MB, built one at a time and dropped with the sink.
"""

# hyper-test-scans: scratch

import io
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from hyperdjango.logging import logger
from hyperdjango.logging._handler import Handler, SelfSerialisingSink
from hyperdjango.logging._record import (
    LogRecord,
    RecordFile,
    RecordLevel,
    RecordProcess,
    RecordThread,
)
from hyperdjango.logging._sinks import ConsoleSink, FileSink, JsonSink
from hyperdjango.testkit import check, finish, run_main

#: Writers used everywhere concurrency is the subject. Twenty-four is the
#: platform's serving thread count.
_THREADS = 24

#: Records per thread for the whole-and-exactly-once claim. Two thousand is
#: enough that an interleaved or lost line is a certainty rather than a chance
#: if the write is not atomic, and cheap enough to stay a unit test.
_PER_THREAD = 2000

#: How long a thread waits at the in-sink barrier of the UNDECLARED sink
#: before concluding that the others cannot get in: the handler's lock makes
#: the barrier unmeetable, so the timeout is the proof, and load can only
#: make it arrive later, never make it met. Only paid once: the barrier
#: breaks for everyone the first time it is not met.
_BARRIER_TIMEOUT = 2.0

# timing-window: the DECLARED sink's barrier is met once every thread has
# been scheduled into the write, which on a saturated host (a full suite's
# load) can take longer than the undeclared case's proof window — 23 of 24
# threads inside with the 24th not yet run broke a 2 s barrier. The bound
# exists only so a regression (a lock back on the write) fails naming it
# instead of hanging.
_BARRIER_TIMEOUT_DECLARED = 60.0

#: A line long enough that a torn write would land halves of two different
#: records next to each other rather than coincidentally matching.
_WIDE_LINE = "x" * 400


def _record(message: str) -> LogRecord:
    """One log record, fully formed, with formatting switched off.

    ``_raw`` skips the format engine, which belongs to another file's tests;
    what is under test here is what ``emit`` does with the line once it has
    one.
    """
    return {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": message,
        "_raw": True,
        "time": datetime.now(),
        "elapsed": timedelta(seconds=0),
        "module": "test_sink_serializes",
        "function": "work",
        "line": 1,
        "name": "test",
        "file": RecordFile(name="test.py", path="test.py"),
        "thread": RecordThread(id=0, name="t"),
        "process": RecordProcess(id=0, name="p"),
        "extra": {},
    }


@dataclass(slots=True)
class _RecordingSink:
    """A memory sink that records what it received and how it was entered.

    ``serializes`` is a constructor argument so the SAME sink can be installed
    both ways: undeclared it must be entered by one thread at a time, declared
    it must be entered by many. Nothing else about it changes between the two
    installations, so the difference in what it observes is the handler's lock
    and nothing else.

    ``lines`` is a list and ``append`` is one atomic call, which is exactly the
    kind of destination the declaration is for.
    """

    serializes: bool = False
    lines: list[str] = field(default_factory=list)
    #: Threads currently inside ``write``. Bounded above by the handler's lock
    #: when there is one.
    inside: int = 0
    max_inside: int = 0
    #: How many threads met the barrier, and how many gave up on it.
    met: int = 0
    broken: int = 0
    barrier: threading.Barrier | None = None
    barrier_timeout: float = _BARRIER_TIMEOUT
    counter_lock: threading.Lock = field(default_factory=threading.Lock)

    def write(self, message: str, record: LogRecord) -> None:
        with self.counter_lock:
            self.inside += 1
            if self.inside > self.max_inside:
                self.max_inside = self.inside
        if self.barrier is not None:
            try:
                self.barrier.wait(timeout=self.barrier_timeout)
                with self.counter_lock:
                    self.met += 1
            except threading.BrokenBarrierError:
                with self.counter_lock:
                    self.broken += 1
        self.lines.append(message)
        with self.counter_lock:
            self.inside -= 1

    def stop(self) -> None:
        return


def _run_threads(work: Callable[[int], None], threads: int = _THREADS) -> None:
    """Start ``threads`` workers on ``work(index)`` and join them all."""
    workers = [threading.Thread(target=work, args=(index,)) for index in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()


def check_the_declaration_is_what_drops_the_lock() -> None:
    """The same sink, installed twice, entered one thread at a time or many.

    The barrier is the proof and not a timing guess: every thread inside the
    sink's write must reach it before any of them leaves. A lock that admits
    one thread at a time makes that impossible — the first arrival waits out
    the timeout alone and breaks the barrier for the rest — so "all twenty-four
    met it" cannot happen unless the lock is gone.
    """
    for declared, name in ((False, "undeclared"), (True, "declared")):
        sink = _RecordingSink(serializes=declared)
        sink.barrier = threading.Barrier(_THREADS)
        if declared:
            sink.barrier_timeout = _BARRIER_TIMEOUT_DECLARED
        handler = Handler(sink=sink, level_no=0)

        check(
            f"a {name} sink's lock decision is taken from the sink",
            handler._write_needs_lock is (not declared),
            f"_write_needs_lock={handler._write_needs_lock} for serializes={declared}",
        )

        def work(index: int, handler: Handler = handler) -> None:
            handler.emit(_record(f"line {index}\n"))

        _run_threads(work)
        handler.stop()

        if declared:
            check(
                "every thread was inside the declared sink's write at once",
                sink.met == _THREADS,
                f"{sink.met} of {_THREADS} threads met the barrier, "
                f"{sink.broken} gave up; max concurrent entries {sink.max_inside}",
            )
            check(
                "the declared sink saw more than one thread inside it",
                sink.max_inside > 1,
                f"max concurrent entries {sink.max_inside}",
            )
        else:
            check(
                "no thread met the barrier inside the undeclared sink",
                sink.met == 0,
                f"{sink.met} threads met the barrier, which means two were "
                "inside a write the handler was supposed to serialize",
            )
            check(
                "the undeclared sink was entered by one thread at a time",
                sink.max_inside == 1,
                f"max concurrent entries {sink.max_inside}",
            )
        check(
            f"the {name} sink received every record",
            len(sink.lines) == _THREADS,
            f"{len(sink.lines)} of {_THREADS}",
        )


def check_a_declared_sink_gets_every_record_whole_and_in_order() -> None:
    """Twenty-four threads, two thousand records each, through one sink."""
    sink = _RecordingSink(serializes=True)
    handler = Handler(sink=sink, level_no=0)

    def work(index: int) -> None:
        for sequence in range(_PER_THREAD):
            handler.emit(_record(f"{index}:{sequence}:{_WIDE_LINE}\n"))

    _run_threads(work)
    handler.stop()

    expected = _THREADS * _PER_THREAD
    check(
        "every record reached the sink exactly once",
        len(sink.lines) == expected,
        f"{len(sink.lines)} lines for {expected} records",
    )
    check(
        "no line arrived torn",
        all(
            line.endswith(f":{_WIDE_LINE}\n") and line.count(":") == 2
            for line in sink.lines
        ),
        "a line did not have the shape one emission produces",
    )
    per_thread: dict[str, list[int]] = {}
    for line in sink.lines:
        owner, sequence, _rest = line.split(":", 2)
        per_thread.setdefault(owner, []).append(int(sequence))
    check(
        "every thread's records are all there",
        sorted(per_thread) == sorted(str(i) for i in range(_THREADS))
        and all(len(seen) == _PER_THREAD for seen in per_thread.values()),
        f"{ {owner: len(seen) for owner, seen in per_thread.items()} }",
    )
    check(
        "each thread's records arrived in the order that thread emitted them",
        all(seen == sorted(seen) for seen in per_thread.values()),
        "a thread's own records were reordered",
    )


def check_the_interpreters_io_write_is_atomic() -> None:
    """What the console and JSON declarations rest on, measured here.

    ``ConsoleSink`` and ``JsonSink`` declare themselves self-serializing only
    when the stream they hold is one of the interpreter's own io types, because
    those types run ``write`` inside the object's critical section on the
    free-threaded build: the whole string lands before another thread's write
    is admitted. This is the check that says so about the interpreter actually
    running, rather than about the documentation.
    """
    stream = io.StringIO()

    def work(index: int) -> None:
        line = f"{index}:{_WIDE_LINE}\n"
        for _ in range(200):
            stream.write(line)

    _run_threads(work)
    lines = stream.getvalue().splitlines()
    check(
        "a StringIO written by twenty-four threads kept every line whole",
        len(lines) == _THREADS * 200
        and all(line.endswith(_WIDE_LINE) for line in lines),
        f"{len(lines)} lines, {sum(1 for x in lines if not x.endswith(_WIDE_LINE))} torn",
    )

    # The production shape: a console sink over a real file descriptor, which
    # is what stderr is, driven through the handler that no longer locks it.
    with tempfile.TemporaryDirectory(prefix="hd_sink_") as tmp:
        path = Path(tmp) / "console.log"
        with path.open("w", encoding="utf-8") as opened:
            console_sink = ConsoleSink(stream=opened, colorize=False)
            check(
                "a console sink on a real file descriptor declares itself",
                console_sink.serializes is True,
                f"serializes={console_sink.serializes}",
            )
            handler = Handler(sink=console_sink, level_no=0)

            def emit_lines(index: int, handler: Handler = handler) -> None:
                for sequence in range(200):
                    handler.emit(_record(f"{index}:{sequence}:{_WIDE_LINE}\n"))

            _run_threads(emit_lines)
            handler.stop()
        written = path.read_text(encoding="utf-8").splitlines()
        check(
            "twenty-four unlocked threads wrote whole lines to one descriptor",
            len(written) == _THREADS * 200
            and all(line.endswith(_WIDE_LINE) for line in written)
            and len(set(written)) == _THREADS * 200,
            f"{len(written)} lines, "
            f"{sum(1 for x in written if not x.endswith(_WIDE_LINE))} torn, "
            f"{len(written) - len(set(written))} duplicated",
        )

    console = ConsoleSink(stream=io.StringIO(), colorize=False)
    check(
        "a console sink on an interpreter stream declares itself",
        console.serializes is True,
        f"serializes={console.serializes}",
    )
    json_sink = JsonSink(stream=io.StringIO())
    check(
        "a JSON sink on an interpreter stream declares itself",
        json_sink.serializes is True,
        f"serializes={json_sink.serializes}",
    )


@dataclass(slots=True)
class _NotAStream:
    """A file-like object of the caller's own — write is ordinary Python."""

    chunks: list[str] = field(default_factory=list)

    def write(self, message: str) -> int:
        self.chunks.append(message)
        return len(message)

    def flush(self) -> None:
        return

    def isatty(self) -> bool:
        return False


def check_an_unknown_stream_keeps_the_lock() -> None:
    """A sink is only as safe as the destination under it."""
    # dynamic-attr: ConsoleSink's stream field is typed TextIO and this stands
    # in for one; there is no narrower way to hand it an object that is
    # file-like without being one of the interpreter's io types.
    console = ConsoleSink(stream=_NotAStream(), colorize=False)
    check(
        "a console sink on a stream of unknown kind does not declare itself",
        console.serializes is False,
        f"serializes={console.serializes}",
    )
    handler = Handler(sink=console, level_no=0)
    check(
        "so its handler keeps the lock",
        handler._write_needs_lock is True,
        f"_write_needs_lock={handler._write_needs_lock}",
    )
    handler.stop()


def _read_every_line(directory: Path, stem: str) -> list[str]:
    """Every line the sink wrote, live file and rotated backups together."""
    lines: list[str] = []
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith(stem):
            lines.extend(entry.read_text(encoding="utf-8").splitlines())
    return lines


def check_a_file_sink_rotates_under_many_writers() -> None:
    """Both rotation shapes, twenty-four writers, nothing lost or torn.

    The sink's own lock spans the write and the rotation the write triggers,
    so a handle is never exchanged under a writer. Both policies have to come
    out of twenty-four concurrent writers with every record present, exactly
    once, whole — under a hundred-odd rotations, which is where a write path
    that did not hold that lock lost records and then duplicated them.
    """
    per_thread = 200
    policies: tuple[tuple[str, str | int, str], ...] = (
        ("size", 4096, "rotating by size"),
        ("predicate", "", "rotating on a predicate"),
    )
    for kind, spec, label in policies:
        with tempfile.TemporaryDirectory(prefix="hd_sink_") as tmp:
            directory = Path(tmp)
            path = directory / "app.log"
            rotation = (
                spec
                if kind == "size"
                else (lambda message, handle: message.startswith("0:1"))
            )
            sink = FileSink(path=str(path), rotation=rotation)
            handler = Handler(sink=sink, level_no=0)

            def work(index: int, handler: Handler = handler) -> None:
                for sequence in range(per_thread):
                    handler.emit(_record(f"{index}:{sequence}:{_WIDE_LINE}\n"))

            _run_threads(work)
            handler.stop()

            lines = _read_every_line(directory, "app")
            expected = _THREADS * per_thread
            check(
                f"{label}: every record is in the files",
                len(lines) == expected,
                f"{len(lines)} lines for {expected} records across "
                f"{len(list(directory.iterdir()))} files",
            )
            check(
                f"{label}: no line was torn",
                all(line.endswith(_WIDE_LINE) for line in lines),
                f"{sum(1 for x in lines if not x.endswith(_WIDE_LINE))} torn lines",
            )
            check(
                f"{label}: every record is there exactly once",
                len(set(lines)) == expected,
                f"{expected - len(set(lines))} duplicate or missing records",
            )
            check(
                f"{label}: the file actually rotated",
                len(list(directory.iterdir())) > 1,
                "only one file, so the rotation path never ran",
            )


def check_a_stopped_file_sink_does_not_reopen() -> None:
    """A record in flight when the handler is removed must not recreate it."""
    with tempfile.TemporaryDirectory(prefix="hd_sink_") as tmp:
        path = Path(tmp) / "app.log"
        sink = FileSink(path=str(path))
        handler = Handler(sink=sink, level_no=0)
        handler.emit(_record("before\n"))
        handler.stop()
        path.unlink()
        # The handler is stopped, but a sink is a public object and a caller
        # holding one must not be able to resurrect the file behind it.
        sink.write("after\n", _record("after\n"))
        check(
            "a stopped file sink does not reopen its file",
            not path.exists(),
            "the file was recreated after stop()",
        )


@dataclass(slots=True)
class _ReentrantSink:
    """A declared sink that logs from inside its own write."""

    handler: Handler | None = None
    depth: int = 0
    max_depth: int = 0
    writes: int = 0
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.depth += 1
        self.writes += 1
        if self.depth > self.max_depth:
            self.max_depth = self.depth
        if self.handler is not None:
            self.handler.emit(_record("from inside the sink\n"))
        self.depth -= 1

    def stop(self) -> None:
        return


def check_the_reentrancy_guard_still_trips() -> None:
    """Dropping the lock must not drop the guard that stands in front of it."""
    sink = _ReentrantSink()
    handler = Handler(sink=sink, level_no=0)
    sink.handler = handler
    handler.emit(_record("outer\n"))
    handler.stop()
    check(
        "a declared sink that logs during its own write is not re-entered",
        sink.max_depth == 1 and sink.writes == 1,
        f"depth reached {sink.max_depth} over {sink.writes} writes",
    )


def check_enqueue_is_unchanged() -> None:
    """The default shape: one background writer emits, every record arrives."""
    sink = _RecordingSink(serializes=True)
    # The default console handler is removed for the duration so the records
    # this check emits do not land in the runner's transcript; this file runs
    # as its own subprocess, so nothing else is logging here.
    logger.remove()
    handler_id = logger.add(sink, enqueue=True, level="DEBUG")
    try:

        def work(index: int) -> None:
            for sequence in range(50):
                logger.info("queued {i}:{s}", i=index, s=sequence)

        _run_threads(work, threads=4)
        logger.complete()
        check(
            "every enqueued record reached the sink",
            len(sink.lines) == 4 * 50,
            f"{len(sink.lines)} of {4 * 50}",
        )
        check(
            "the background writer entered the sink one thread at a time",
            sink.max_inside == 1,
            f"max concurrent entries {sink.max_inside}, and there is only "
            "one writer thread",
        )
    finally:
        logger.remove(handler_id)


def check_the_protocol_recognises_a_declaration() -> None:
    """The declaration is a protocol, not a string test on an attribute."""
    check(
        "a declaring sink satisfies the protocol",
        isinstance(_RecordingSink(serializes=True), SelfSerialisingSink),
        "the protocol did not recognise a sink that declares the attribute",
    )
    check(
        "a sink that never heard of the declaration does not",
        not isinstance(_ReentrantSinkWithoutAttribute(), SelfSerialisingSink),
        "a sink with no such attribute was taken for a declaring one",
    )


@dataclass(slots=True)
class _ReentrantSinkWithoutAttribute:
    """A sink from before the declaration existed: write and stop, nothing else."""

    def write(self, message: str, record: LogRecord) -> None:
        return

    def stop(self) -> None:
        return


def main() -> int:
    check_the_declaration_is_what_drops_the_lock()
    check_a_declared_sink_gets_every_record_whole_and_in_order()
    check_the_interpreters_io_write_is_atomic()
    check_an_unknown_stream_keeps_the_lock()
    check_a_file_sink_rotates_under_many_writers()
    check_a_stopped_file_sink_does_not_reopen()
    check_the_reentrancy_guard_still_trips()
    check_enqueue_is_unchanged()
    check_the_protocol_recognises_a_declaration()
    return finish()


if __name__ == "__main__":
    run_main(main)
