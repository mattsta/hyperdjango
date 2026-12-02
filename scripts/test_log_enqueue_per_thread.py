#!/usr/bin/env python3
# hyper-test: unit
"""A record bound for the background writer touches nothing another thread does.

What was wrong. With a writer running (``enqueue=True``, the default for every
sink ``add()`` builds), ``Logger._log`` ended each record with
``core.queue.put(...)`` on ONE ``queue.SimpleQueue`` shared by every thread
that logs. A put takes that queue's internal lock, so every serving thread
queued on one object once per record: at eight threads the enqueue measured
13 % of the machine's no-shared-state control, against 83-111 % for the same
append on a deque the thread owns, and the whole enqueued ``logger.info`` 43 %.

Why it mattered. The access log is one enqueued record per request, so the
request path of every application that installs it ran through that lock.

What the fix is. Each thread keeps a buffer of its own for each core, reached
through its own native slot (``ThreadLog``); a record is appended there with
the monotonic time of the append. The writer drains every buffer, merges what
it took by that stamp (a stable sort, so one thread's records keep their
append order), writes what was stamped at or before the cut it read before
looking at any buffer, and holds the rest for the next drain. A record is
appended before its ``_log`` returns, so before its thread can signal another:
a cause is stamped before its effect, and if the effect is at or before the
cut the cause was already appended when the drain began. A producer wakes the
writer only when the writer has declared itself idle; a busy writer comes back
on its own every few milliseconds. ``complete()`` queues a waiter the writer
takes BEFORE reading its cut, so it is released only after everything logged
before the call — on any thread — is written.

What this proves. Every record from every thread is written exactly once, each
thread's in the order it logged them, and each thread appended to a buffer of
its own; records from threads that hand control to each other through Events
come out in the order the Events imposed, over many hand-offs and with
unsynchronized threads logging around them; ``complete()`` from several
threads at once returns only after everything logged before each call is
written; stopping the writer writes what is still buffered; a sink that logs
from inside its own batch write does not deadlock and its record is written
once; an idle writer sleeps instead of polling; and a forked child writes its
own records and never the parent's backlog.

Measured peak RSS: 135 MB (run JSON peak_rss_mb); this file logs a few
tens of thousands of short records to in-memory sinks.
"""

import os
import threading
import warnings
from dataclasses import dataclass, field

from hyperdjango.logging import logger as global_logger
from hyperdjango.logging._core import (
    IDLE_WAIT_SECONDS,
    Core,
    get_core,
    thread_log,
)
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.testkit import check, finish, run_main

#: Producer threads and records each for the exactly-once / order check.
_THREADS = 8
_PER_THREAD = 2000

#: Event hand-offs between two threads for the happens-before check. Each
#: hand-off is a chance for a drain to fall between the two appends.
_HANDOFFS = 3000

#: Unsynchronized threads logging around the hand-off, so drains are frequent
#: and land at arbitrary points in it.
_NOISE_THREADS = 3

#: The most records one noise thread logs, so the sink stays small however
#: long the hand-offs take.
_NOISE_PER_THREAD = 20_000

#: Rounds of the cross-thread complete() barrier.
_BARRIER_ROUNDS = 50

#: How long any wait in this file may take before it is a failure rather than
#: a slow host. Every wait is on a condition; this only bounds a hang.
_WAIT_SECONDS = 20.0


@dataclass(slots=True)
class _Lines:
    """A batch sink that keeps each rendered line. Written by the writer only;
    the test reads it after a ``complete()``."""

    lines: list[str] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message.rstrip("\n"))

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        self.lines.extend(message.rstrip("\n") for message, _record in lines)

    def stop(self) -> None:
        return


def _writer_logger() -> tuple[Core, Logger, _Lines]:
    core = Core()
    log = Logger(_core=core)
    sink = _Lines()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    return core, log, sink


def check_every_record_once_in_thread_order_from_own_buffers() -> None:
    core, log, sink = _writer_logger()
    owned: dict[int, int] = {}
    owned_lock = threading.Lock()

    def produce(index: int) -> None:
        for n in range(_PER_THREAD):
            log.info("t{}:{}", index, n)
        buffer = thread_log().buffers[core]
        with owned_lock:
            owned[index] = id(buffer)

    threads = [threading.Thread(target=produce, args=(i,)) for i in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    log.complete()
    lines = list(sink.lines)
    log.shutdown()

    expected = {f"t{i}:{n}" for i in range(_THREADS) for n in range(_PER_THREAD)}
    check(
        "every record from every thread was written exactly once",
        len(lines) == len(expected) and set(lines) == expected,
        f"{len(lines)} lines, {len(set(lines))} distinct, want {len(expected)}",
    )
    last: dict[str, int] = {}
    out_of_order: list[str] = []
    for line in lines:
        tag, _, seq = line.partition(":")
        n = int(seq)
        if last.get(tag, -1) >= n:
            out_of_order.append(line)
        last[tag] = n
    check(
        "each thread's records were written in the order it logged them",
        out_of_order == [],
        f"out of order: {out_of_order[:5]}",
    )
    buffer_ids = {id(buffer) for buffer in core.buffers}
    check(
        "each thread appended to a buffer of its own, registered with the core",
        len(set(owned.values())) == _THREADS and set(owned.values()) <= buffer_ids,
        f"{len(set(owned.values()))} distinct buffers for {_THREADS} threads",
    )


def check_happens_before_is_kept_across_event_handoffs() -> None:
    core, log, sink = _writer_logger()
    a_turn = threading.Event()
    b_turn = threading.Event()
    stop_noise = threading.Event()

    def ping() -> None:
        for n in range(_HANDOFFS):
            log.info("a{}", n)
            a_turn.clear()
            b_turn.set()
            if not a_turn.wait(_WAIT_SECONDS):
                return

    def pong() -> None:
        for n in range(_HANDOFFS):
            if not b_turn.wait(_WAIT_SECONDS):
                return
            b_turn.clear()
            log.info("b{}", n)
            a_turn.set()

    def noise(index: int) -> None:
        n = 0
        while not stop_noise.is_set() and n < _NOISE_PER_THREAD:
            log.info("n{}:{}", index, n)
            n += 1

    noisy = [threading.Thread(target=noise, args=(i,)) for i in range(_NOISE_THREADS)]
    for thread in noisy:
        thread.start()
    pair = [threading.Thread(target=ping), threading.Thread(target=pong)]
    for thread in pair:
        thread.start()
    for thread in pair:
        thread.join()
    stop_noise.set()
    for thread in noisy:
        thread.join()
    log.complete()
    handoff = [line for line in sink.lines if line[0] in "ab"]
    noise_count = sum(1 for line in sink.lines if line[0] == "n")
    log.shutdown()

    want = [tag for n in range(_HANDOFFS) for tag in (f"a{n}", f"b{n}")]
    first_bad = next(
        (
            i
            for i, (got, exp) in enumerate(zip(handoff, want, strict=False))
            if got != exp
        ),
        None,
    )
    check(
        f"{_HANDOFFS} Event hand-offs came out in the order the Events imposed",
        handoff == want,
        f"{len(handoff)} lines; first mismatch at {first_bad}: "
        f"{handoff[first_bad - 2 : first_bad + 3] if first_bad else None}",
    )
    check(
        "with unsynchronized threads logging around them",
        noise_count > 0,
        f"noise records written: {noise_count}",
    )


def check_complete_is_a_barrier_across_threads() -> None:
    core, log, sink = _writer_logger()
    failures: list[str] = []
    failures_lock = threading.Lock()
    workers = 4
    per_round = 50
    start = threading.Barrier(workers)
    logged = threading.Barrier(workers)

    def work(index: int) -> None:
        for r in range(_BARRIER_ROUNDS):
            start.wait(_WAIT_SECONDS)
            for n in range(per_round):
                log.info("w{}:{}:{}", index, r, n)
            # Every worker has logged this round before any calls complete():
            # each complete() must cover every worker's records, not only its
            # own thread's.
            logged.wait(_WAIT_SECONDS)
            log.complete()
            seen = set(sink.lines)
            missing = [
                f"w{w}:{r}:{n}"
                for w in range(workers)
                for n in range(per_round)
                if f"w{w}:{r}:{n}" not in seen
            ]
            if missing:
                with failures_lock:
                    failures.append(f"round {r} worker {index}: {missing[:3]}")

    threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    log.shutdown()
    check(
        "complete() from several threads at once covered every thread's "
        "records logged before it",
        failures == [],
        "; ".join(failures[:3]),
    )


def check_stopping_the_writer_writes_what_is_buffered() -> None:
    core, log, sink = _writer_logger()
    for n in range(500):
        log.info("s{}", n)
    writer = core.writer_thread
    core.stop_writer()
    check("the writer has exited", writer is not None and not writer.is_alive())
    check(
        "every buffered record was written by the final drain, in order",
        sink.lines == [f"s{n}" for n in range(500)],
        f"{len(sink.lines)} lines",
    )
    check(
        "and nothing is left buffered or held",
        not any(core.buffers) and core.held == [] and core.writer_started is False,
    )
    log.info("after")
    check(
        "a record after the stop is written in place",
        sink.lines[-1:] == ["after"],
        f"tail={sink.lines[-1:]}",
    )
    log.remove()


def check_a_sink_logging_from_its_batch_write() -> None:
    core = Core()
    log = Logger(_core=core)
    other = _Lines()
    log.add(other, level="DEBUG", format="{message}", enqueue=True)

    @dataclass(slots=True)
    class _ChattyOnce:
        lines: list[str] = field(default_factory=list)
        spoke: bool = False
        serializes: bool = True

        def write(self, message: str, record: LogRecord) -> None:
            self.lines.append(message.rstrip("\n"))

        def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
            if not self.spoke:
                self.spoke = True
                log.info("inner")
            self.lines.extend(m.rstrip("\n") for m, _r in lines)

        def stop(self) -> None:
            return

    chatty = _ChattyOnce()
    log.add(chatty, level="DEBUG", format="{message}", enqueue=True)
    finished = threading.Event()

    def run() -> None:
        log.info("outer")
        log.complete()
        # The inner record was appended during the first drain's write, after
        # that drain's cut; the next complete() is what covers it.
        log.complete()
        finished.set()

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(_WAIT_SECONDS)
    check(
        "a sink logging from inside the writer's batch write does not deadlock",
        finished.is_set(),
    )
    check(
        "its record is written once to every destination, after the one it "
        "was written from",
        chatty.lines == ["outer", "inner"] and other.lines == ["outer", "inner"],
        f"chatty={chatty.lines} other={other.lines}",
    )
    log.shutdown()


class _CountingCore(Core):
    """Counts the writer's drains, to tell an idle writer from a polling one.

    A subclass of the plain ``Core`` class, not a dataclass: it only adds a
    counter to the state ``Core.__init__`` builds.
    """

    def __init__(self) -> None:
        Core.__init__(self)
        self.drains = 0

    def _drain(self, final: bool) -> int:
        self.drains += 1
        return Core._drain(self, final)


def check_an_idle_writer_sleeps() -> None:
    core = _CountingCore()
    log = Logger(_core=core)
    sink = _Lines()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    log.info("one")
    log.complete()
    before = core.drains
    window = threading.Event()
    # timing-window: an idle writer wakes once per IDLE_WAIT_SECONDS; over ten of those a polling writer would drain thousands of times, so a count bound over a fixed window is the behaviour itself
    window.wait(IDLE_WAIT_SECONDS * 10)
    passes = core.drains - before
    check(
        "an idle writer sleeps rather than polling",
        passes <= 20,
        f"{passes} drains in {IDLE_WAIT_SECONDS * 10:.1f}s idle",
    )
    log.info("two")
    log.complete()
    check(
        "and the next record still reaches the sink",
        sink.lines == ["one", "two"],
        f"lines={sink.lines}",
    )
    log.shutdown()


@dataclass(slots=True)
class _GatedSink:
    """A batch sink whose first batch parks until the gate opens, so records
    logged meanwhile stay buffered in the parent across a fork."""

    entered: threading.Event = field(default_factory=threading.Event)
    gate: threading.Event = field(default_factory=threading.Event)
    lines: list[str] = field(default_factory=list)
    batches: int = 0
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message.rstrip("\n"))

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        self.batches += 1
        if self.batches == 1:
            self.entered.set()
            self.gate.wait(_WAIT_SECONDS)
        self.lines.extend(message.rstrip("\n") for message, _record in lines)

    def stop(self) -> None:
        return


#: Exit-status bits the forked child reports its checks through.
_CHILD_NO_WRITER = 1
_CHILD_WROTE_IN_PLACE = 2
_CHILD_OWN_WRITER = 4


def _child_after_fork(sink: _GatedSink) -> int:
    """Run in the forked child: return a bitmask of the checks that failed."""
    core = get_core()
    failed = 0
    if core.writer_started or core.writer_thread is not None or any(core.buffers):
        failed |= _CHILD_NO_WRITER
    global_logger.info("child")
    if sink.lines != ["child"]:
        failed |= _CHILD_WROTE_IN_PLACE
    # A writer started in the child writes the child's records and only those:
    # the parent's backlog stayed in the parent's buffers.
    core.ensure_writer()
    global_logger.info("child2")
    global_logger.complete()
    if sink.lines != ["child", "child2"]:
        failed |= _CHILD_OWN_WRITER
    return failed


def check_a_forked_child_starts_fresh() -> None:
    global_logger.remove()
    sink = _GatedSink()
    handler_id = global_logger.add(
        sink, level="DEBUG", format="{message}", enqueue=True
    )
    global_logger.info("first")
    parked = sink.entered.wait(_WAIT_SECONDS)
    for n in range(10):
        global_logger.info("p{}", n)
    # Forking with the writer thread alive is exactly the situation the at-fork
    # hook exists for; the interpreter's warning about it is expected here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        os._exit(_child_after_fork(sink))
    _, status = os.waitpid(pid, 0)
    failed = os.waitstatus_to_exitcode(status)
    sink.gate.set()
    global_logger.complete()
    check("the parent's writer was parked across the fork", parked)
    check(
        "the child's core claimed no writer and held none of the parent's buffers",
        failed >= 0 and not failed & _CHILD_NO_WRITER,
        f"child status {failed}",
    )
    check(
        "the child's record was written in place, alone",
        failed >= 0 and not failed & _CHILD_WROTE_IN_PLACE,
        f"child status {failed}",
    )
    check(
        "a writer started in the child wrote only the child's records",
        failed >= 0 and not failed & _CHILD_OWN_WRITER,
        f"child status {failed}",
    )
    check(
        "the parent still wrote its own backlog, once",
        sink.lines == ["first"] + [f"p{n}" for n in range(10)],
        f"lines={sink.lines}",
    )
    global_logger.remove(handler_id)


def main() -> bool:
    check_every_record_once_in_thread_order_from_own_buffers()
    check_happens_before_is_kept_across_event_handoffs()
    check_complete_is_a_barrier_across_threads()
    check_stopping_the_writer_writes_what_is_buffered()
    check_a_sink_logging_from_its_batch_write()
    check_an_idle_writer_sleeps()
    check_a_forked_child_starts_fresh()
    return finish()


if __name__ == "__main__":
    run_main(main)
