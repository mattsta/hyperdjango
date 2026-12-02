#!/usr/bin/env python3
# hyper-test: unit
"""Enqueued logging renders where the capacity is and never outruns the writer unbounded.

What was wrong. With the background writer running, a record was built on
the thread that logged and then EVERYTHING else — filter, template, colour,
traceback, write — happened on the one writer thread. Rendering is most of
what a line costs (a default-format line took the writer 3.2 us, longer than
the 2.8 us a producer took to build it), so one writer rendering for every
thread capped all enqueued logging at roughly one thread's worth of lines.
And nothing bounded how far producers could run ahead of it: each thread's
buffer grew without limit while the writer fell behind. Every record in a
buffer is live tracked objects, so the free-threaded collector — triggered by
the net count of live tracked objects and walking all of them — ran more
often and paused longer the further behind the writer was: on a loaded host
the enqueued row spent about a second of every 1.5 s window in collector
pauses at 8 and 24 threads, and memory grew for as long as the burst lasted.

What the fix is. While the writer is saturated (from a drain that found a
full batch until one that found almost nothing), ``Logger._log`` asks each
handler to ``prepare`` the record on the logging thread — level, re-entrancy
guard, filter, template, colour, traceback, exactly the first half of
``emit`` — and appends one flat tuple ``(stamp, record, handler, line,
...)``; the writer only groups the lines by handler and hands each group to
``write_prepared``. While it keeps up, the record is appended unrendered and
the writer renders it, so a caller in an ordinary process pays no rendering
at all. A buffer that reaches ``THREAD_BUFFER_BOUND`` makes its thread run the
writer's own drain (``Core.drain_behind``: the same lock, cut and merged
order) before it logs again: no record is dropped, an ERROR or any other;
the producer waits only on the drain lock, never on the writer thread; and
a thread already inside a drain (a sink that logs) appends past the bound
rather than taking the lock it holds.

What this proves. Eight threads logging thousands of records each, every
seventh an ERROR, through a sink that sleeps on every batch: every record is
written exactly once, each thread's in the order it logged them, every ERROR
among them; no buffer ever held more than the bound plus the records one
thread appends while another drains; logging threads, not only the writer,
did the writing; a sink that logs from inside a back-pressure drain does not
deadlock and its lines are written; a format callable runs on the writer
while it keeps up and on the thread that logged while it is saturated, and
either way a filter that raises on one handler does not stop the record
reaching the other; and saturation begins at a full batch and ends only at
almost nothing, not in between.

Measured peak RSS: 98 MB (run JSON peak_rss_mb); at most a bound's worth of
short records per thread held at once.
"""

import threading
import time
from dataclasses import dataclass, field

from hyperdjango.logging._core import (
    SATURATION_EXIT,
    THREAD_BUFFER_BOUND,
    WRITER_BATCH,
    Core,
)
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.testkit import check, finish, run_main

_THREADS = 8
_PER_THREAD = 6000

#: Every n-th record a producer logs is an ERROR.
_ERROR_EVERY = 7

#: What the slow sink sleeps per batch: enough that producers outrun it.
_BATCH_SLEEP_SECONDS = 0.003

_WAIT_SECONDS = 60.0


@dataclass(slots=True)
class _SlowLines:
    """A batch sink that sleeps on every batch and records who wrote it and
    how full the buffers were when it did."""

    core: Core | None = None
    lines: list[str] = field(default_factory=list)
    writers: set[str] = field(default_factory=set)
    deepest: int = 0
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message.rstrip("\n"))

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        if self.core is not None:
            depth = max((len(buffer) for buffer in self.core.buffers), default=0)
            self.deepest = max(self.deepest, depth)
        self.writers.add(threading.current_thread().name)
        time.sleep(_BATCH_SLEEP_SECONDS)
        self.lines.extend(message.rstrip("\n") for message, _record in lines)

    def stop(self) -> None:
        return


def check_no_record_lost_under_a_slow_sink() -> None:
    core = Core()
    log = Logger(_core=core)
    sink = _SlowLines(core=core)
    log.add(sink, level="DEBUG", format="{level.name}|{message}", enqueue=True)

    def produce(index: int) -> None:
        for n in range(_PER_THREAD):
            if n % _ERROR_EVERY == 0:
                log.error("t{}:{}", index, n)
            else:
                log.info("t{}:{}", index, n)

    threads = [
        threading.Thread(target=produce, args=(i,), name=f"producer-{i}")
        for i in range(_THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_WAIT_SECONDS)
    log.complete()
    lines = list(sink.lines)
    log.shutdown()

    expected = {
        f"{'ERROR' if n % _ERROR_EVERY == 0 else 'INFO'}|t{i}:{n}"
        for i in range(_THREADS)
        for n in range(_PER_THREAD)
    }
    check(
        "every record from every thread was written exactly once",
        len(lines) == len(expected) and set(lines) == expected,
        f"{len(lines)} lines, {len(set(lines))} distinct, want {len(expected)}",
    )
    errors = sum(1 for line in lines if line.startswith("ERROR|"))
    want_errors = _THREADS * len(range(0, _PER_THREAD, _ERROR_EVERY))
    check(
        "every ERROR among them",
        errors == want_errors,
        f"{errors} of {want_errors}",
    )
    last: dict[str, int] = {}
    out_of_order: list[str] = []
    for line in lines:
        tag, _, seq = line.partition("|")[2].partition(":")
        n = int(seq)
        if last.get(tag, -1) >= n:
            out_of_order.append(line)
        last[tag] = n
    check(
        "each thread's records were written in the order it logged them",
        out_of_order == [],
        f"out of order: {out_of_order[:5]}",
    )
    # A buffer can pass the bound only by what its thread appends while it
    # waits for the drain lock — one record — so the ceiling is the bound
    # plus one per thread.
    check(
        "no thread's buffer grew past the bound",
        sink.deepest <= THREAD_BUFFER_BOUND + 1,
        f"deepest buffer {sink.deepest}, bound {THREAD_BUFFER_BOUND}",
    )
    producers_wrote = {name for name in sink.writers if name.startswith("producer-")}
    check(
        "logging threads that got a buffer ahead wrote, not only the writer",
        producers_wrote != set(),
        f"writers: {sorted(sink.writers)}",
    )


def check_a_sink_that_logs_during_backpressure() -> None:
    # Saturated, so the producer certainly drains its own buffer (and calls the
    # sink on its own thread): with a plain Core a writer that kept up -- a
    # loaded ReleaseSafe CI runner -- meant no drain, and nothing to observe.
    core = _SaturatedCore()
    log = Logger(_core=core)
    inner_logged = threading.Event()

    @dataclass(slots=True)
    class _Chatty:
        lines: list[str] = field(default_factory=list)
        serializes: bool = True

        def write(self, message: str, record: LogRecord) -> None:
            self.lines.append(message.rstrip("\n"))

        def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
            if threading.current_thread().name.startswith("chatty-producer"):
                # Inside a back-pressure drain on a logging thread: this
                # thread holds the drain lock.
                if not inner_logged.is_set():
                    inner_logged.set()
                    log.info("from-inside-the-drain")
            time.sleep(_BATCH_SLEEP_SECONDS)
            self.lines.extend(message.rstrip("\n") for message, _record in lines)

        def stop(self) -> None:
            return

    sink = _Chatty()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    done = threading.Event()

    def produce() -> None:
        for n in range(THREAD_BUFFER_BOUND * 4):
            log.info("c{}", n)
        done.set()

    producer = threading.Thread(target=produce, name="chatty-producer")
    producer.start()
    producer.join(_WAIT_SECONDS)
    check(
        "a sink logging inside a producer's back-pressure drain does not deadlock",
        done.is_set(),
    )
    log.complete()
    log.complete()
    lines = list(sink.lines)
    log.shutdown()
    check(
        "every record was written, and the one logged from inside the drain",
        inner_logged.is_set()
        and len(lines) == THREAD_BUFFER_BOUND * 4 + 1
        and "from-inside-the-drain" in lines,
        f"{len(lines)} lines, inner logged: {inner_logged.is_set()}",
    )


class _SaturatedCore(Core):
    """A core whose writer always reads as saturated, so every record takes
    the path a producer takes while the writer cannot keep up.

    A subclass of the plain ``Core`` class, not a dataclass: it only replaces
    the one flag the writer writes after each drain.
    """

    @property
    def writer_saturated(self) -> bool:
        return True

    @writer_saturated.setter
    def writer_saturated(self, _value: bool) -> None:
        return


def _render_threads(core: Core) -> tuple[list[str], list[str]]:
    """Log one record from a named thread through two handlers — one whose
    format callable notes the thread it runs on, one whose filter raises —
    and return (threads the format ran on, lines the first handler wrote)."""
    log = Logger(_core=core)
    rendered_on: list[str] = []
    kept: list[str] = []

    def fmt(record: LogRecord) -> str:
        rendered_on.append(threading.current_thread().name)
        return "{message}"

    def refuse(record: LogRecord) -> bool:
        raise RuntimeError("this filter always fails")

    @dataclass(slots=True)
    class _Keep:
        serializes: bool = True

        def write(self, message: str, record: LogRecord) -> None:
            kept.append(message.rstrip("\n"))

        def stop(self) -> None:
            return

    log.add(_Keep(), level="DEBUG", format=fmt, enqueue=True)
    log.add(_Keep(), level="DEBUG", format="{message}", filter=refuse, enqueue=True)
    worker = threading.Thread(target=lambda: log.info("rendered"), name="render-thread")
    worker.start()
    worker.join(_WAIT_SECONDS)
    log.complete()
    log.shutdown()
    return rendered_on, kept


def check_who_renders() -> None:
    rendered_on, kept = _render_threads(Core())
    check(
        "while the writer keeps up, it renders the line, off the caller",
        rendered_on == ["hyper-logger"],
        f"{rendered_on}",
    )
    check(
        "a filter that raises on one handler does not stop the other (writer)",
        kept == ["rendered"],
        f"{kept}",
    )
    rendered_on, kept = _render_threads(_SaturatedCore())
    check(
        "while the writer is saturated, the thread that logged renders its line",
        rendered_on == ["render-thread"],
        f"{rendered_on}",
    )
    check(
        "a filter that raises on one handler does not stop the other (caller)",
        kept == ["rendered"],
        f"{kept}",
    )


def check_saturation_has_hysteresis() -> None:
    core = Core()
    log = Logger(_core=core)
    sink = _SlowLines()
    # A QUEUED handler, whose records reach the drains; the writer thread its
    # add started is stopped, because this test drives the drains itself.
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    core.stop_writer()
    core.writer_started = True

    def drain_after(count: int) -> bool:
        for n in range(count):
            log.info("h{}", n)
        core._drain(final=True)
        return core.writer_saturated

    states = [
        drain_after(WRITER_BATCH),
        drain_after(SATURATION_EXIT + 1),
        drain_after(SATURATION_EXIT - 1),
        drain_after(SATURATION_EXIT + 1),
    ]
    core.writer_started = False
    log.remove()
    check(
        "a drain that finds a full batch saturates; one between the marks keeps "
        "the state; one that finds almost nothing ends it; and a middling one "
        "does not start it again",
        states == [True, True, False, False],
        f"{states}",
    )


def main() -> bool:
    check_no_record_lost_under_a_slow_sink()
    check_a_sink_that_logs_during_backpressure()
    check_who_renders()
    check_saturation_has_hysteresis()
    return finish()


if __name__ == "__main__":
    run_main(main)
