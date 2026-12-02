"""This process's client-side database state, written when the test runner asks.

A wait inside the process — a thread parked in the native pool's acquire
because every connection is checked out, a native call that never came back —
is invisible to the server: ``pg_stat_activity`` shows no backend waiting, and
a hang report built only from the server's side names nothing. The pool's own
counters do name it (size, in use, waiters, thread-owned slots: the native
``_db_pool_stats``), but only the process that owns the pool can read them,
and at a timeout its threads may all be blocked in native code, where a Python
signal handler never runs.

So a process the runner started keeps one thread parked on a request FIFO,
armed when its first pool opens -- a ``Database``'s, or one the Django backend
opens (``hyperdjango.db.pgzig_connection``); each owner of pools registers
itself as a source (:func:`arm`), and the answer lists every source's live
pools, each named with its source. At a file's timeout the runner
opens each FIFO of the stopped process tree (:mod:`hyperdjango.testkit.hangreport`);
the parked thread wakes — it holds nothing and waits on nothing but the FIFO,
so it runs whatever the other threads are blocked in — reads every live pool's
counters and writes them as one JSON document beside the FIFO. A process whose
thread cannot run (an interpreter-wide pause that never ends) does not answer,
and the report says that.

Only a process the runner named a directory for (:data:`POOL_PROBE_ENV`) arms
anything; everywhere else :func:`arm` returns at once.

The answer, one JSON object::

    {"pid": 123, "pools": [{"source": "Database", "handle": 4, "refs": 1,
      "total": 2, "in_use": 2, "available": 0, "missing": 0, "waiters": 1,
      ...}], "error": ""}

Each pool's entry is the native ``_db_pool_stats`` dict plus ``source`` (who
opened it: :data:`SOURCE_DATABASE` or :data:`SOURCE_DJANGO`), ``handle`` and
``refs`` (how many of the source's connections share it); ``error`` names a
pool whose counters could not be read.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

# Lazy: the test runner imports this module for the protocol's names (the env
# var, the two paths) and must work on a checkout with no extension built.
lazy from hyperdjango._hyperdjango_native import _db_pool_stats
lazy from hyperdjango.native import fast_json_dumps
lazy from hyperdjango.threadstart import platform_thread

__all__ = [
    "POOL_PROBE_ENV",
    "SOURCE_DATABASE",
    "SOURCE_DJANGO",
    "answer_path",
    "arm",
    "request_path",
]

#: The directory a runner-started process arms its probe in. Set by the test
#: runner for each file it runs, inherited by everything the file starts.
POOL_PROBE_ENV: Final[str] = "HYPER_TEST_POOL_PROBE_DIR"

#: The probe thread's name, so a stack dump says what the parked thread is.
PROBE_THREAD_NAME: Final[str] = "hyper-pool-probe"

#: How many bytes of a request are read; a request carries nothing but its
#: arrival, so any content is drained and ignored.
_REQUEST_READ: Final[int] = 64


def request_path(directory: Path, pid: int) -> Path:
    """The FIFO process ``pid`` waits on for a request."""
    return directory / f"{pid}.request"


def answer_path(directory: Path, pid: int) -> Path:
    """Where process ``pid`` writes its answer (atomically, by rename)."""
    return directory / f"{pid}.json"


#: The live pools to report, each as ``(handle, refs)``: supplied by an
#: owner of pools when it arms the probe.
LivePools = Callable[[], tuple[tuple[int, int], ...]]

#: The pools ``hyperdjango.database``'s registry holds (``Database``).
SOURCE_DATABASE: Final[str] = "Database"

#: The pools the Django backend's connections open
#: (``hyperdjango.db.pgzig_connection.PgZigConnection``).
SOURCE_DJANGO: Final[str] = "Django connection"


@dataclass(slots=True)
class _Armed:
    """Which process armed its probe, and the sources it reports. A forked
    child inherits the record but not the thread, so the pid — not a flag —
    says whether this process has one."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    pid: int = 0
    #: Each owner of pools, by its source name, in the order it armed.
    sources: dict[str, LivePools] = field(default_factory=dict)


_armed = _Armed()


def arm(source: str, live_pools: LivePools) -> None:
    """Report ``source``'s live pools, and start this process's probe thread,
    once, if the runner asked for one.

    Called by each owner of pools each time it opens one; a source already
    registered, and a thread already started in this process, are kept.
    """
    # env-boundary: the test runner's contract with the process it runs, not a setting.
    directory = os.environ.get(POOL_PROBE_ENV, "")
    if not directory:
        return
    pid = os.getpid()
    with _armed.lock:
        _armed.sources.setdefault(source, live_pools)
        if _armed.pid == pid:
            return
        _armed.pid = pid
    request = request_path(Path(directory), pid)
    answer = answer_path(Path(directory), pid)
    try:
        os.mkfifo(request, 0o600)
    except FileExistsError:
        pass
    except OSError:
        # The directory is gone (the file it was made for has ended): there
        # is nobody left to ask.
        return

    def serve() -> None:
        _serve(request, answer)

    platform_thread(serve, name=PROBE_THREAD_NAME).start()


def _serve(request: Path, answer: Path) -> None:
    """Answer each request for as long as the process lives.

    ``open`` of a FIFO for reading blocks until a writer opens it, so the
    thread costs nothing until the runner asks. A request FIFO removed under
    it ends the thread.
    """
    while True:
        try:
            fd = os.open(request, os.O_RDONLY)
        except OSError:
            return
        try:
            while os.read(fd, _REQUEST_READ):
                pass
        finally:
            os.close(fd)
        _write_answer(answer)


def _write_answer(answer: Path) -> None:
    with _armed.lock:
        sources = tuple(_armed.sources.items())
    pools: list[dict[str, int | str]] = []
    errors: list[str] = []
    for source, live_pools in sources:
        for handle, refs in live_pools():
            try:
                stats = _db_pool_stats(handle)
            # blind-except: a diagnostic read of a pool another thread may be closing; the failure is reported in the answer, never raised into the probe thread.
            except Exception as exc:
                errors.append(f"{source} pool {handle}: {exc}")
                continue
            pools.append({"source": source, "handle": handle, "refs": refs, **stats})
    document = {"pid": os.getpid(), "pools": pools, "error": "; ".join(errors)}
    staged = answer.with_suffix(".staged")
    try:
        staged.write_bytes(fast_json_dumps(document))
        Path(staged).replace(answer)
    except OSError:
        # The directory went away between the request and the answer: the
        # runner that asked has stopped waiting.
        return
