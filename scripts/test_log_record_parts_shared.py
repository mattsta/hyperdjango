#!/usr/bin/env python3
# hyper-test: unit
"""A record's level, thread, process and file parts are built once, not per record.

What was wrong. Every record allocated four frozen objects — a RecordLevel,
a RecordFile, a RecordProcess and a RecordThread — and ran the native
basename and module-name helpers over its source path, although for one
thread logging from one file at one level every one of them was equal to the
last record's. That was allocation per record on the calling thread, and for
a record waiting in a buffer for the background writer it was four more
objects alive per record for the free-threaded garbage collector to walk:
with a backlog in the buffers, each collection's pause grew with it.

What the fix is. A level the core defines carries its RecordLevel in its
``levels_lookup`` entry (pinned with it); a thread's ``ThreadLog`` keeps its
RecordThread (rebuilt when the thread is renamed), its RecordProcess (rebuilt
when the pid or process name changes), and a RecordFile with its module name
per source file. The at-fork hook forgets the forking thread's thread and
process parts. All four types are frozen, so sharing them between records
changes nothing a patcher or a sink can observe.

What this proves. Two records from one thread at one level share one
RecordLevel, RecordThread, RecordProcess and RecordFile, and the level part is
the core's own; records from two source files carry different files with the
right basename and module; renaming the thread or the process shows in the
next record; a level the core does not define still gets its own RecordLevel;
two threads get two thread parts; a record from a forked child carries the
child's pid; and the single-thread cost of a record went down (measured in
the commit, not asserted here).

Measured peak RSS: finished before the runner's first sample (run JSON
peak_rss_mb 0); a handful of records.
"""

import multiprocessing
import os
import threading
import warnings
from dataclasses import dataclass, field

from hyperdjango.logging._core import Core
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.testkit import check, finish, run_main

_WAIT_SECONDS = 20.0


@dataclass(slots=True)
class _Records:
    records: list[LogRecord] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.records.append(record)

    def stop(self) -> None:
        return


def _logger() -> tuple[Logger, _Records]:
    log = Logger(_core=Core())
    sink = _Records()
    log.add(sink, level="TRACE", format="{message}", enqueue=False)
    return log, sink


def _from_other_file(log: Logger) -> None:
    # A code object whose filename is a different source file.
    code = compile("log.info('other')", "/srv/app/other_module.py", "exec")
    exec(code, {"log": log, "__name__": "app.other_module"})  # noqa: S102 — a second source file for the record


def check_parts_are_shared_while_they_stay_true() -> None:
    log, sink = _logger()
    log.info("one")
    log.info("two")
    first, second = sink.records
    check(
        "one RecordLevel for two records at one level",
        first["level"] is second["level"],
    )
    check(
        "and it is the core's own for that level",
        first["level"] is log._core.levels_lookup["INFO"][3],
    )
    check("one RecordThread", first["thread"] is second["thread"])
    check("one RecordProcess", first["process"] is second["process"])
    check("one RecordFile", first["file"] is second["file"])
    check(
        "whose fields are what they always were",
        first["file"].name == "test_log_record_parts_shared.py"
        and first["module"] == "test_log_record_parts_shared"
        and first["thread"].id == threading.get_ident()
        and first["process"].id == os.getpid()
        and first["level"].name == "INFO"
        and first["level"].no == 20,
        f"{first['file']!r} {first['module']!r} {first['thread']!r}",
    )
    _from_other_file(log)
    other = sink.records[-1]
    check(
        "a second source file gets its own file part and module",
        other["file"] is not first["file"]
        and other["file"].name == "other_module.py"
        and other["file"].path == "/srv/app/other_module.py"
        and other["module"] == "other_module",
        f"{other['file']!r} {other['module']!r}",
    )
    log.log(33, "custom")
    custom = sink.records[-1]
    check(
        "a level the core does not define gets a RecordLevel of its own",
        custom["level"].no == 33 and custom["level"].name == "Level 33",
        f"{custom['level']!r}",
    )
    log.remove()


def check_a_rename_shows_in_the_next_record() -> None:
    log, sink = _logger()
    thread = threading.current_thread()
    process = multiprocessing.current_process()
    old_thread_name, old_process_name = thread.name, process.name
    try:
        log.info("before")
        thread.name = "renamed-thread"
        process.name = "renamed-process"
        log.info("after")
    finally:
        thread.name = old_thread_name
        process.name = old_process_name
    before, after = sink.records
    check(
        "a renamed thread is reported by its new name",
        after["thread"].name == "renamed-thread"
        and before["thread"].name == old_thread_name,
        f"{before['thread'].name!r} -> {after['thread'].name!r}",
    )
    check(
        "a renamed process is reported by its new name",
        after["process"].name == "renamed-process"
        and before["process"].name == old_process_name,
        f"{before['process'].name!r} -> {after['process'].name!r}",
    )
    log.remove()


def check_two_threads_two_thread_parts() -> None:
    log, sink = _logger()
    log.info("main")
    worker = threading.Thread(target=lambda: log.info("worker"), name="parts-worker")
    worker.start()
    worker.join(_WAIT_SECONDS)
    main_record, worker_record = sink.records
    check(
        "each thread's records carry that thread",
        main_record["thread"] is not worker_record["thread"]
        and worker_record["thread"].name == "parts-worker",
        f"{worker_record['thread']!r}",
    )
    log.remove()


def check_a_forked_child_reports_its_own_pid() -> None:
    log, sink = _logger()
    log.info("parent")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        log.info("child")
        ok = sink.records[-1]["process"].id == os.getpid()
        os._exit(0 if ok else 1)
    _, status = os.waitpid(pid, 0)
    check(
        "a record from a forked child carries the child's pid",
        os.waitstatus_to_exitcode(status) == 0,
        f"child status {os.waitstatus_to_exitcode(status)}",
    )
    log.remove()


def main() -> bool:
    check_parts_are_shared_while_they_stay_true()
    check_a_rename_shows_in_the_next_record()
    check_two_threads_two_thread_parts()
    check_a_forked_child_reports_its_own_pid()
    return finish()


if __name__ == "__main__":
    run_main(main)
