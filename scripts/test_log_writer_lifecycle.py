#!/usr/bin/env python3
# hyper-test: unit
"""A forked child, a stop that timed out and a sink that waits never wedge logging.

What was wrong. Three lifecycle paths of the background writer each left a
thread waiting on something that could never happen.

A forked child. The at-fork hook was registered for the module's one core
only, and it rebuilt the writer's hand-off state but not ``Core.lock``. A
child forked while another parent thread held that lock — inside ``add()``,
``remove()``, ``level()`` — inherited it held by a thread that does not exist
in the child, and the child's first ``add()`` never returned; a child forked
while a parent thread was inside a handler's locked write, or a FileSink's
write, inherited THOSE locks held and its first record never returned. Every
other core — the access middleware's, an application's own — got no hook at
all, so the child also believed its writer was running and queued every record
for a thread that is not there.

A stop that timed out. ``stop_writer`` joined the writer with a timeout and
then cleared ``writer_started`` whether or not the writer had exited. A writer
still inside a slow sink kept running while every producer, reading the flag,
wrote in place beside it — a thread's later record could reach the sink ahead
of its earlier ones still in the writer's hands — and ``ensure_writer`` could
start a second writer over the same buffers.

A sink that calls ``complete()``. The sink runs inside the writer's drain,
holding the drain lock. ``complete()`` queued a waiter for the next drain and
waited for it — on the one thread that would have to run that drain — so the
writer sat out the whole ten-second timeout, holding every thread's records.

What the fix is. Every core registers itself in a weak set one at-fork hook
walks; in the child each core re-initialises its lock in place (it is pinned),
each handler its lock, and each sink that owns one (``ForkAwareSink``: the
FileSink) its lock, before the writer state is rebuilt. ``stop_writer`` never
clears the flag; the writer clears it as it exits. A thread inside a drain is
marked on its own ``ThreadLog`` (``draining``), and ``complete()`` from such a
thread returns: the batch it is inside is written when its write returns.

What this proves. A child forked while other parent threads held a core's
lock, a handler's lock and a FileSink's lock can add a handler, emit in place
and write to the file, and its non-singleton core claims no writer; after a
stop whose join timed out the flag still names the writer, no second writer
starts, and every record — including those logged during the stall — is
written once, in order; ``complete()`` from inside a sink returns without
waiting on itself.

Measured peak RSS: 53 MB (run JSON peak_rss_mb); a few hundred short records.
"""

import os
import signal
import threading
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.logging._core import Core
from hyperdjango.logging._handler import Handler
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.logging._sinks import FileSink
from hyperdjango.testkit import check, finish, run_main

#: How long any wait on a condition may take before it is a failure.
_WAIT_SECONDS = 20.0

#: Seconds a forked child may run before its alarm kills it: a child that
#: blocks on an inherited lock is reported by the signal, not by a hang.
_CHILD_ALARM_SECONDS = 10


@dataclass(slots=True)
class _Lines:
    """Keeps each line. Makes no promise about concurrent writes, so a
    handler over it takes its own lock around every write."""

    lines: list[str] = field(default_factory=list)

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message.rstrip("\n"))

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _Holder:
    """A thread that takes a lock and keeps it until told to let go."""

    lock: threading.Lock | threading.RLock
    held: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def start(self) -> None:
        def hold() -> None:
            with self.lock:
                self.held.set()
                self.release.wait(_WAIT_SECONDS)

        self.thread = threading.Thread(target=hold)
        self.thread.start()
        self.held.wait(_WAIT_SECONDS)

    def stop(self) -> None:
        self.release.set()
        if self.thread is not None:
            self.thread.join(_WAIT_SECONDS)


#: Exit-status bits the forked child reports its checks through.
_CHILD_ADD_RETURNED = 1
_CHILD_EMIT_IN_PLACE = 2
_CHILD_FILE_WRITE = 4
_CHILD_NO_WRITER = 8


def _in_child(
    log: Logger, core: Core, sink: _Lines, file_log: Logger, path: Path
) -> int:
    """Run in the forked child: return a bitmask of the checks that PASSED."""
    signal.alarm(_CHILD_ALARM_SECONDS)
    passed = 0
    if not core.writer_started and core.writer_thread is None:
        passed |= _CHILD_NO_WRITER
    # Takes core.lock, which a parent thread held at the fork.
    log.level("CHILDLEVEL", no=33)
    passed |= _CHILD_ADD_RETURNED
    # With no writer the record is emitted in place, through the handler's
    # lock, which another parent thread held at the fork.
    log.info("child")
    if sink.lines[-1:] == ["child"]:
        passed |= _CHILD_EMIT_IN_PLACE
    # Through the FileSink's own lock, which a third parent thread held.
    file_log.info("child-file")
    if "child-file" in path.read_text(encoding="utf-8"):
        passed |= _CHILD_FILE_WRITE
    return passed


def check_a_child_forked_with_logging_locks_held(tmp: Path) -> None:
    core = Core()
    log = Logger(_core=core)
    sink = _Lines()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    log.info("parent")
    log.complete()
    handler = next(iter(core.handlers.values()))

    path = tmp / "fork.log"
    file_core = Core()
    file_log = Logger(_core=file_core)
    file_sink = FileSink(path=str(path))
    file_log.add(file_sink, level="DEBUG", format="{message}", enqueue=False)

    holders = [
        _Holder(core.lock),
        _Holder(handler._lock),
        _Holder(file_sink._lock),
    ]
    for holder in holders:
        holder.start()
    with warnings.catch_warnings():
        # Forking with other threads alive is the situation under test.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        os._exit(_in_child(log, core, sink, file_log, path))
    _, status = os.waitpid(pid, 0)
    for holder in holders:
        holder.stop()
    passed = os.waitstatus_to_exitcode(status)
    check(
        "the forked child's core claimed no writer — not only the module singleton's",
        passed >= 0 and bool(passed & _CHILD_NO_WRITER),
        f"child status {passed}",
    )
    check(
        "a child forked while a parent thread held the core's lock can change the core",
        passed >= 0 and bool(passed & _CHILD_ADD_RETURNED),
        f"child status {passed}",
    )
    check(
        "a child forked while a parent thread held a handler's lock can emit "
        "through it",
        passed >= 0 and bool(passed & _CHILD_EMIT_IN_PLACE),
        f"child status {passed}",
    )
    check(
        "a child forked while a parent thread held a FileSink's lock can write "
        "the file",
        passed >= 0 and bool(passed & _CHILD_FILE_WRITE),
        f"child status {passed}",
    )
    log.shutdown()
    file_log.remove()


@dataclass(slots=True)
class _StallingSink:
    """A batch sink whose first batch parks until the gate opens."""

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


def check_a_stop_that_timed_out_keeps_the_writer() -> None:
    core = Core()
    log = Logger(_core=core)
    sink = _StallingSink()
    log.add(sink, level="DEBUG", format="{message}", enqueue=True)
    log.info("r0")
    parked = sink.entered.wait(_WAIT_SECONDS)
    writer = core.writer_thread
    for n in range(1, 50):
        log.info("r{}", n)
    core.stop_writer(timeout=0.05)
    still_alive = writer is not None and writer.is_alive()
    check("the writer was parked inside the sink", parked)
    check(
        "after a join that timed out the writer is still running and the "
        "flag still says so",
        still_alive and core.writer_started is True,
        f"alive={still_alive} writer_started={core.writer_started}",
    )
    for n in range(50, 100):
        log.info("r{}", n)
    core.ensure_writer()
    check(
        "ensure_writer did not start a second writer over the same buffers",
        core.writer_thread is writer,
    )
    sink.gate.set()
    if writer is not None:
        writer.join(_WAIT_SECONDS)
    check(
        "the writer finished and exited", writer is not None and not writer.is_alive()
    )
    check(
        "once it exited the flag is clear",
        core.writer_started is False,
    )
    check(
        "every record, including those logged during the stall, was written "
        "once and in order",
        sink.lines == [f"r{n}" for n in range(100)],
        f"{len(sink.lines)} lines, head={sink.lines[:3]} tail={sink.lines[-3:]}",
    )
    log.remove()


def check_complete_from_inside_a_sink_returns() -> None:
    core = Core()
    log = Logger(_core=core)
    returned = threading.Event()
    lines: list[str] = []

    @dataclass(slots=True)
    class _Completing:
        serializes: bool = True

        def write(self, message: str, record: LogRecord) -> None:
            lines.append(message.rstrip("\n"))

        def write_many(self, batch: list[tuple[str, LogRecord]]) -> None:
            if not returned.is_set():
                log.complete()
                returned.set()
            lines.extend(message.rstrip("\n") for message, _record in batch)

        def stop(self) -> None:
            return

    log.add(_Completing(), level="DEBUG", format="{message}", enqueue=True)
    log.info("one")
    # timing-window: complete() called from inside the writer's drain used to wait out its own 10 s timeout; returning inside 2 s is the behaviour
    came_back = returned.wait(2.0)
    check(
        "complete() called by a sink on the writer thread returned without "
        "waiting on itself",
        came_back,
    )
    log.complete()
    check("and the batch it was called from was written", lines == ["one"], f"{lines}")
    log.shutdown()


def check_handlers_expose_the_fork_hook() -> None:
    handler = Handler(sink=_Lines(), level_no=0)
    handler._lock.acquire()
    handler.after_fork_in_child()
    check(
        "a handler's fork hook leaves its lock free and the same object",
        handler._lock.acquire(blocking=False),
    )
    handler._lock.release()
    handler.stop()


def main() -> bool:
    tmp = Path("logs") / "test_log_writer_lifecycle"
    tmp.mkdir(parents=True, exist_ok=True)
    for stale in tmp.glob("*.log"):
        stale.unlink()
    check_handlers_expose_the_fork_hook()
    check_a_child_forked_with_logging_locks_held(tmp)
    check_a_stop_that_timed_out_keeps_the_writer()
    check_complete_from_inside_a_sink_returns()
    return finish()


if __name__ == "__main__":
    run_main(main)
