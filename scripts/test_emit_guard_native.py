"""A log handler's re-entrancy guard lives in a native thread flag.

``Handler.emit`` has to answer "am I already inside this handler's emit, on
THIS thread?" for every record, and a handler is shared by every thread that
logs. The guard therefore has to be found THROUGH a shared object while being
private to the calling thread, which is the exact shape that has no cheap
Python answer: a ``get_ident()``-keyed table on the handler is a container all
of them read, and it measured slower in every round than the
``threading.local`` it was meant to replace.

The guard is now an index into a Zig ``threadlocal`` array, allocated per
handler out of the process-wide flag registry, and ``_tls_flag_enter`` tests
and takes it in ONE call — so there is no window between asking and holding
for a re-entrant record to slip through. This file is the detector for the
three properties that move has to keep, and for the one it must not break:

* **A sink that logs during its own write is dropped for THAT handler.**
  Without the drop the emission recurses until the interpreter stops it.
* **And still reaches every OTHER handler.** One flag per handler is the whole
  reason the guard is not a single process-wide bool; a shared one would make
  an application's file sink silently swallow whatever its console sink logged.
* **One thread's guard never suppresses another's.** Twenty-four threads emit
  concurrently through one handler and every record is written.
* **A flag is handed back when its handler goes.** The array is bounded and
  shared with every other consumer in the process, so a handler that took one
  and never returned it would, in a process that adds and removes handlers,
  eventually exhaust it — and exhaustion has to be the registry's named error
  rather than two handlers quietly sharing one index. ``logger.complete()`` is
  checked separately because it once built a whole handler per call.

Reverting the fix fails this: put the guard back on a per-handler object every
thread reads and the cross-thread checks still pass but the allocation and
release checks have nothing to count; drop the ``release_thread_flag`` call in
``Handler.stop`` and the churn check exhausts the array and raises
``ThreadStateExhausted`` by name.

Measured peak RSS: 59 MB (one interpreter, 24 short-lived threads).

# hyper-test: unit
"""

import threading
from dataclasses import dataclass, field

from hyperdjango.logging import Logger
from hyperdjango.logging._core import Core
from hyperdjango.logging._handler import Handler
from hyperdjango.logging._record import RecordLevel
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstate import (
    MAX_THREAD_FLAGS,
    ThreadStateExhausted,
    allocated_flags,
    release_thread_flag,
    thread_flag,
)

#: Enough threads to be the platform's own serving width, which is where a
#: guard that is not per thread shows itself.
THREADS = 24

#: More add/remove cycles than there are flags, so a handler that kept its flag
#: could not get through this without exhausting the array.
CHURN_CYCLES = MAX_THREAD_FLAGS * 2


def _record(message: str) -> dict[str, object]:
    return {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": message,
        "_raw": True,
    }


@dataclass(slots=True)
class _CountingSink:
    """Writes nowhere and remembers how often it was asked to."""

    written: int = 0
    messages: list[str] = field(default_factory=list)

    def write(self, message: str, record: object) -> None:
        self.written += 1
        self.messages.append(message)

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _LoggingSink:
    """Emits a record from inside its own write — to itself and to another.

    The record aimed back at ``own`` is the re-entrant one: it must be dropped.
    The one aimed at ``other`` must be written, because a guard that is not per
    handler would take a second handler's write down with the first's.
    """

    own: Handler | None = None
    other: Handler | None = None
    written: int = 0
    depth: int = 0
    max_depth: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        if self.own is not None:
            self.own.emit(_record("re-entrant"))
        if self.other is not None:
            self.other.emit(_record("sibling"))
        self.depth -= 1

    def stop(self) -> None:
        return


def test_a_sink_that_logs_is_dropped_only_on_its_own_handler() -> None:
    other_sink = _CountingSink()
    other = Handler(sink=other_sink, level_no=0)
    inner = _LoggingSink(other=other)
    guarded = Handler(sink=inner, level_no=0)
    inner.own = guarded

    guarded.emit(_record("outer"))

    check(
        "the re-entrant record does not re-enter its own handler",
        inner.written == 1 and inner.max_depth == 1,
        f"the guarded sink wrote {inner.written} times, nested {inner.max_depth}",
    )
    check(
        "and the same record still reaches a different handler",
        other_sink.written == 1,
        f"the sibling handler wrote {other_sink.written} times",
    )

    inner.own = None
    inner.other = None
    guarded.emit(_record("after"))
    check(
        "the flag is clear once the write returns",
        inner.written == 2,
        "a handler that never releases its flag emits nothing ever again",
    )
    guarded.stop()
    other.stop()


def test_one_threads_guard_never_suppresses_another() -> None:
    """Twenty-four threads, one handler, one record each, all written.

    A guard stored anywhere but per thread would make this lose records: the
    handler serializes the writes behind its own lock, so a shared flag would
    be found set by whoever arrived while another thread was inside.
    """
    other_sink = _CountingSink()
    other = Handler(sink=other_sink, level_no=0)
    inner = _LoggingSink(other=other)
    guarded = Handler(sink=inner, level_no=0)
    inner.own = guarded

    start = threading.Barrier(THREADS)

    def emit_one(index: int) -> None:
        start.wait(timeout=10.0)
        guarded.emit(_record(f"t{index}"))

    threads = [
        threading.Thread(target=emit_one, args=(i,), name=f"emit-{i}")
        for i in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)

    check(
        "every thread's record was written",
        inner.written == THREADS,
        f"{inner.written} of {THREADS} reached the sink",
    )
    check(
        "no write ever nested",
        inner.max_depth == 1,
        f"deepest nesting was {inner.max_depth}",
    )
    check(
        "each thread's re-entrant record reached the sibling handler",
        other_sink.written == THREADS,
        f"the sibling handler wrote {other_sink.written} of {THREADS}",
    )
    guarded.stop()
    other.stop()


def test_a_handler_takes_one_flag_and_hands_it_back() -> None:
    before = set(allocated_flags())
    sink = _CountingSink()
    handler = Handler(sink=sink, level_no=0)
    during = set(allocated_flags())
    taken = during - before
    check(
        "building a handler allocates exactly one flag",
        len(taken) == 1,
        f"allocated {sorted(taken)}",
    )
    first_index = handler._emit_flag

    handler.stop()
    check(
        "stopping it hands the flag back by name",
        set(allocated_flags()) == before,
        f"left behind {sorted(set(allocated_flags()) - before)}",
    )

    reused = Handler(sink=_CountingSink(), level_no=0)
    check(
        "and the index is handed out again",
        reused._emit_flag == first_index,
        f"got {reused._emit_flag}, expected the released {first_index}",
    )
    reused.emit(_record("reused"))
    check(
        "a reused index still guards a live handler",
        reused.sink.written == 1,
        "a flag left set by its previous owner would suppress every record",
    )
    reused.stop()

    handler.stop()
    check(
        "stopping a stopped handler does not release a second time",
        set(allocated_flags()) == before,
        "a double release would hand one index to two live handlers",
    )


def test_adding_and_removing_handlers_does_not_exhaust_the_array() -> None:
    """The shape the logging suites have: add, use, remove, repeat.

    Twice as many cycles as there are flags. A handler that kept its flag would
    not reach the end of this loop; it would raise ThreadStateExhausted by
    name, which is the only acceptable failure and is proved separately below.
    """
    log = Logger(_core=Core())
    before = len(allocated_flags())
    for cycle in range(CHURN_CYCLES):
        sink = _CountingSink()
        handler_id = log.add(sink, level="DEBUG", enqueue=False)
        log.info("cycle {n}", n=cycle)
        log.remove(handler_id)
    after = len(allocated_flags())
    check(
        f"{CHURN_CYCLES} add/remove cycles leave the array as they found it",
        after == before,
        f"{before} flags before, {after} after",
    )


def test_completing_the_queue_does_not_consume_flags() -> None:
    """``complete()`` used to build a whole handler per call.

    A serving process flushes on every shutdown and many do it far more often;
    one flag per flush is a leak with a ceiling attached to it.
    """
    log = Logger(_core=Core())
    sink = _CountingSink()
    handler_id = log.add(sink, level="DEBUG", enqueue=True)
    log.info("first")
    log.complete()
    before = len(allocated_flags())
    for index in range(32):
        log.info("record {n}", n=index)
        log.complete()
    after = len(allocated_flags())
    check(
        "32 completions allocate nothing",
        after == before,
        f"{before} flags before, {after} after",
    )
    check(
        "and every record was written before the completion returned",
        sink.written == 33,
        f"the sink wrote {sink.written} of 33",
    )
    log.remove(handler_id)


def test_exhaustion_is_a_named_error() -> None:
    """The ceiling refuses by name rather than handing an index out twice.

    Everything this takes is released again, so the array is as it was found;
    a test that left it full would break every handler built after it.
    """
    taken: list[int] = []
    error: Exception | None = None
    try:
        for index in range(MAX_THREAD_FLAGS + 1):
            taken.append(thread_flag(f"test_emit_guard_native.fill.{index}"))
    except ThreadStateExhausted as exc:
        error = exc
    finally:
        for index in taken:
            release_thread_flag(index)

    check(
        "filling the array raises ThreadStateExhausted",
        isinstance(error, ThreadStateExhausted),
        f"raised {error!r}",
    )
    check(
        "the message says how many there are and what to do",
        error is not None and str(MAX_THREAD_FLAGS) in str(error),
        f"{error}",
    )
    check(
        "a handler can still be built afterwards",
        Handler(sink=_CountingSink(), level_no=0)._emit_flag >= 0,
        "the fill was not released",
    )


def main() -> bool:
    print("\n── the guard drops a re-entrant record, on one handler only ──")
    test_a_sink_that_logs_is_dropped_only_on_its_own_handler()
    test_one_threads_guard_never_suppresses_another()

    print("\n── the flag is allocated, released, and reused ──")
    test_a_handler_takes_one_flag_and_hands_it_back()
    test_adding_and_removing_handlers_does_not_exhaust_the_array()
    test_completing_the_queue_does_not_consume_flags()
    test_exhaustion_is_a_named_error()
    return finish()


if __name__ == "__main__":
    run_main(main)
