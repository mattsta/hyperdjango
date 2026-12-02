"""The evidence a stopped test leaves: where it was, and what the database was doing.

Two halves, used by the test runner at a file's timeout and by
``testkit.dbsetup`` at a ``hyper setup`` attempt's ceiling — the one place each
is decided, so the two reports read the same.

:func:`hang_excerpt` keeps the Python frames faulthandler wrote when the
stopped process was aborted with SIGABRT under ``-X faulthandler``.

:func:`native_stacks` reads every thread's NATIVE stack with the host's sampler
before the abort: the only evidence for a hang past interpreter finalization
(faulthandler is gone by then) and for the threads a free-threaded build's
faulthandler does not dump.

:func:`database_snapshot` is read from the server BEFORE a stuck child is aborted, while its wait still
exists: a file that hangs in a ``CREATE TABLE``, a startup query or a pool open
otherwise leaves a Python stack that names the call that stalled and nothing
about what the other end was doing.

The snapshot lists, for this run's databases (``hd_*`` and ``postgres``):

* every backend waiting on a lock, and every backend it waits on, with who
  blocks whom;
* every client backend that is not idle and has been in its current state for
  longer than the threshold, WHATEVER that state is. A statement stalled on
  something that is not a lock (a DROP DATABASE waiting on its checkpoint, a
  WAL flush) is ``active``; a session that took a lock and went quiet is
  ``idle in transaction``; and a connection that the server has forked but not
  finished setting up is ``starting`` — authentication, relation-cache
  initialisation, or its database lock. A ``starting`` backend has not yet
  published its database name, so it is matched by being a client backend with
  no database rather than by name. A client blocked in a pool open is waiting
  on exactly such a backend, and a snapshot that asked only for lock waiters
  and long ``active`` statements reported nothing for it;
* the checkpointer, whenever anything above is listed;
* every connection of the STOPPED process tree, whatever its state, marked
  ``*`` in the ``own`` column. The threshold rows describe the server; these
  describe the stopped process's side of it: an ``active`` statement of its
  own says the server was still working for it, an ``idle`` one that the
  server had answered and was waiting for the process. Without them a report
  whose other rows were empty read as "the process was not waiting on the
  server" whether its own statement had been running for 19 s or not at all.

Each row carries the backend type, state, wait event and how long it has been
in that state. The listing is bounded (``SNAPSHOT_ROWS``); the server counts
every qualifying backend before the bound, and a listing that was cut says how
many it left out — a report never claims rows it does not show.

A probe that could not ask the server (psql refused, or did not answer within
``PROBE_TIMEOUT_S``) is reported as that, with the reason — never as an empty
snapshot, which is a statement about the server.

:func:`client_pool_snapshot` is the process's side of the same question, read
from INSIDE each process of the stopped tree (:mod:`hyperdjango.poolprobe`):
every live pool's size, connections in use, threads waiting for one, the
most that ever waited, and the connections pinned to threads for life -- a
``Database``'s pools and those the Django backend's connections opened. A wait
that is not on the server — a thread parked in the pool's acquire because
every connection is checked out — shows in no backend row; it shows here.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.digits import ascii_digits
from hyperdjango.poolprobe import answer_path, request_path
from hyperdjango.testkit.naming import scratch_dir

# ── where it was ─────────────────────────────────────────────────────────────

HANG_MARKER = "── where it hung (Python frames at the timeout) ──"

#: Lines of faulthandler output to keep. Enough for several thread stacks;
#: bounded so one wedged process cannot bury a report.
HANG_TRACE_LINES = 60


def hang_excerpt(stderr_text: str) -> str:
    """The PYTHON frames faulthandler wrote when a hung process was aborted.

    Order matters: faulthandler prints the Python stack FIRST and a long
    binary C stack LAST, so keeping the tail keeps ``Binary file ...
    [0x1c5c26c]`` and discards the only thing that names the hung call. This
    anchors on the Python section and drops the C trace.
    """
    lines = [ln.rstrip() for ln in stderr_text.splitlines() if ln.strip()]
    if not lines:
        return ""
    start = 0
    for i, line in enumerate(lines):
        if line.startswith("Stack (most recent call first)") or line.startswith(
            "Thread 0x"
        ):
            start = i
            break
    kept: list[str] = []
    for line in lines[start:]:
        if line.startswith("Current thread's C stack trace"):
            break  # binary frames from here down
        kept.append(line)
        if len(kept) >= HANG_TRACE_LINES:
            break
    if not kept:
        kept = lines[-HANG_TRACE_LINES:]
    body = "\n".join(f"    │ {ln}" for ln in kept)
    return f"    {HANG_MARKER}\n{body}"


def innermost_frame(stderr_text: str) -> str:
    """The first ``File ...`` line of the first faulthandler stack — the call
    the process was inside when it was aborted — or "" when there is none."""
    in_stack = False
    for raw in stderr_text.splitlines():
        line = raw.strip()
        if line.startswith("Stack (most recent call first)") or line.startswith(
            "Thread 0x"
        ):
            in_stack = True
            continue
        if in_stack and line.startswith("File "):
            return line
    return ""


# ── where every thread was, natively ─────────────────────────────────────────

NATIVE_MARKER = "── native stacks at the timeout (every thread) ──"

#: Lines kept of the per-thread summary and of the call graph.
NATIVE_TOP_LINES = 30
NATIVE_GRAPH_LINES = 80

#: The sampler gets this long; a process it cannot read is reported as that.
NATIVE_PROBE_TIMEOUT_S = 30.0


def _native_command(pid: int) -> list[str] | None:
    """The host's stack sampler for ``pid``: ``sample`` on darwin, then
    ``eu-stack`` or ``gdb``; ``None`` when the host has none."""
    if sys.platform == "darwin" and shutil.which("sample"):
        return ["sample", str(pid), "1", "-mayDie", "-file", "/dev/stdout"]
    if shutil.which("eu-stack"):
        return ["eu-stack", "-p", str(pid)]
    if shutil.which("gdb"):
        return ["gdb", "-p", str(pid), "-batch", "-ex", "thread apply all bt"]
    return None


def _darwin_sections(text: str) -> list[str]:
    """``sample``'s where-each-thread-is summary, then its call graph, each
    bounded — the summary first: it names every thread's parked frame in one
    line apiece, where the call graph may spend its lines on one thread."""
    lines = text.splitlines()

    def section(start: str, stop: str, limit: int) -> list[str]:
        kept: list[str] = []
        inside = False
        for line in lines:
            if line.startswith(start):
                inside = True
                kept.append(line)
                continue
            if inside:
                if line.startswith(stop) or len(kept) > limit:
                    break
                if line.strip():
                    kept.append(line)
        return kept

    return section("Sort by top of stack", "Binary Images", NATIVE_TOP_LINES) + section(
        "Call graph:", "Total number in stack", NATIVE_GRAPH_LINES
    )


def native_stacks(pid: int) -> str:
    """Every thread's native stack of process ``pid``, read by the host's
    sampler while it still runs — the evidence for a hang faulthandler cannot
    report: one past interpreter finalization (faulthandler is uninstalled by
    then) and, on a free-threaded build, every thread but the current one.

    Bounded; the reason instead when the host has no sampler or it fails."""
    argv = _native_command(pid)
    if argv is None:
        return (
            f"    {NATIVE_MARKER}\n    │ no native stack sampler on this host "
            "(sample on macOS; eu-stack or gdb on Linux)"
        )
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=NATIVE_PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            f"    {NATIVE_MARKER}\n    │ {argv[0]} did not finish within "
            f"{NATIVE_PROBE_TIMEOUT_S:g}s"
        )
    if done.returncode != 0 or not done.stdout.strip():
        why = (done.stderr.strip().splitlines() or ["no output"])[-1]
        return f"    {NATIVE_MARKER}\n    │ {argv[0]} could not read pid {pid}: {why}"
    if argv[0] == "sample":
        kept = _darwin_sections(done.stdout)
    else:
        kept = [ln for ln in done.stdout.splitlines() if ln.strip()][
            : NATIVE_TOP_LINES + NATIVE_GRAPH_LINES
        ]
    body = "\n".join(f"    │ {ln.rstrip()}" for ln in kept)
    return f"    {NATIVE_MARKER}\n{body}"


# ── what the database was doing ──────────────────────────────────────────────

SNAPSHOT_MARKER = (
    "── what the database was doing at the timeout "
    "(locks, stalled and unfinished backends) ──"
)

#: A backend in the same non-idle state this long is reported.
STALLED_BACKEND_S = 20

#: The most rows one snapshot lists. Sized for a busy shared server — dropped
#: databases alone can put a dozen DROP DATABASE statements and their
#: queued waiters in the listing — and bounded so one wedged server cannot
#: bury a report (about 250 bytes a row). Past it the report says how many
#: qualifying backends it did not list; it never drops them silently.
SNAPSHOT_ROWS = 200

#: How long the probe itself may take; it runs against a loaded server.
PROBE_TIMEOUT_S = 15

#: How long listing the stopped process tree's sockets may take.
LSOF_TIMEOUT_S = 10

HEADER = (
    "own | pid | database | backend | application | state | wait | state_s"
    " | xact_s | blocked_by | query"
)

_RUN_DATABASES = "(datname like 'hd_%' or datname = 'postgres')"


@dataclass(frozen=True, slots=True)
class ClientPorts:
    """The local TCP ports of a process tree's established connections."""

    ports: tuple[int, ...] = ()
    #: Why the ports could not be listed; "" when they were.
    error: str = ""


def client_ports(pids: Sequence[int]) -> ClientPorts:
    """The local ports of every established TCP connection ``pids`` hold.

    A PostgreSQL backend's ``client_port`` is exactly such a port, so these
    find the stopped process's own backends in ``pg_stat_activity`` without
    the process having to label its connections.
    """
    if not pids:
        return ClientPorts()
    try:
        out = subprocess.run(
            [
                "lsof",
                "-nP",
                "-a",
                "-p",
                ",".join(str(pid) for pid in pids),
                "-iTCP",
                "-sTCP:ESTABLISHED",
                "-Fn",
            ],
            capture_output=True,
            text=True,
            timeout=LSOF_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ClientPorts(error=f"lsof did not answer within {LSOF_TIMEOUT_S}s")
    except OSError as exc:
        return ClientPorts(error=f"lsof could not run: {exc}")
    ports: set[int] = set()
    for line in out.stdout.splitlines():
        # `n<local>-><remote>`, the local side `addr:port` or `[v6]:port`.
        if not line.startswith("n") or "->" not in line:
            continue
        port = line[1:].split("->", 1)[0].rsplit(":", 1)[-1]
        if ascii_digits(port):
            ports.add(int(port))
    # lsof exits 1 when a listed pid holds nothing that matches: not an error.
    return ClientPorts(ports=tuple(sorted(ports)))


def snapshot_sql(
    stalled_s: int = STALLED_BACKEND_S,
    own_ports: Sequence[int] = (),
    max_rows: int = SNAPSHOT_ROWS,
) -> str:
    """The one query behind :func:`database_snapshot`.

    Each row starts with the number of backends that qualified, counted
    before the limit, so a listing that was cut says by how much.
    """
    own = (
        f"a.client_port = any(array[{','.join(str(int(p)) for p in own_ports)}]::int[])"
        if own_ports
        else "false"
    )
    return (
        "with w as ("
        " select pid, pg_blocking_pids(pid) as blockers from pg_stat_activity"
        f" where ({_RUN_DATABASES} or datname is null)"
        " and cardinality(pg_blocking_pids(pid)) > 0),"
        " s as (select pid from pg_stat_activity"
        " where pid <> pg_backend_pid() and backend_type = 'client backend'"
        f" and ({_RUN_DATABASES} or datname is null)"
        " and coalesce(state, '') <> 'idle'"
        " and now() - coalesce(state_change, backend_start)"
        f" > interval '{int(stalled_s)} seconds')"
        " select count(*) over (),"
        f" case when {own} then '*' else '' end,"
        " a.pid, coalesce(a.datname, '<none yet>'), a.backend_type,"
        " coalesce(a.application_name, ''),"
        " coalesce(a.state, ''), coalesce(a.wait_event_type || ':' || a.wait_event, ''),"
        " coalesce(extract(epoch from now() - coalesce(a.state_change, a.backend_start))::int, -1),"
        " coalesce(extract(epoch from now() - a.xact_start)::int, -1),"
        " coalesce((select w.blockers::text from w where w.pid = a.pid), ''),"
        " left(regexp_replace(coalesce(a.query, ''), '\\s+', ' ', 'g'), 160)"
        " from pg_stat_activity a"
        " where a.pid in (select pid from w)"
        " or a.pid in (select unnest(blockers) from w)"
        " or a.pid in (select pid from s)"
        f" or ({own})"
        " or (a.backend_type = 'checkpointer'"
        " and (exists (select 1 from s) or exists (select 1 from w)))"
        # The own mark first ('*' sorts above ''): the stopped process's rows
        # are never cut off by the limit. By position — with no process given
        # the mark is a constant, which PostgreSQL refuses as a sort key.
        " order by 2 desc,"
        " coalesce(a.xact_start, a.state_change, a.backend_start) nulls last,"
        " a.pid"
        f" limit {int(max_rows)}"
    )


@dataclass(frozen=True, slots=True)
class DatabaseSnapshot:
    """What the server showed when a stopped process was stopped.

    Three outcomes a report must not confuse: the server could not be asked
    (``probe_error``), it was asked and nothing qualified (no ``rows``), or it
    listed backends (``rows``, the stopped process's own marked ``*``).
    """

    #: psql's rows, ``own | pid | ...`` as in :data:`HEADER`.
    rows: tuple[str, ...] = ()
    #: How many backends qualified, counted before the row limit; more than
    #: ``len(rows)`` when the listing was cut.
    qualifying: int = 0
    #: Why the server could not be asked; "" when it answered.
    probe_error: str = ""
    #: The stopped process tree's connections, as found before the probe.
    own: ClientPorts = ClientPorts()

    def _own_rows(self) -> list[list[str]]:
        cols = [[c.strip() for c in row.split("|")] for row in self.rows]
        return [c for c in cols if c and c[0] == "*"]

    def block(self) -> str:
        """The rows under :data:`SNAPSHOT_MARKER`, or "" when there are none."""
        if not self.rows:
            return ""
        body = "\n".join(f"    │ {ln}" for ln in [HEADER, *self.rows])
        return f"    {SNAPSHOT_MARKER}\n{body}"

    def describe(self, moment: str) -> str:
        """The evidence as sentences a reader acts on, then the rows.

        ``moment`` names when it was taken ("timeout", "kill").
        """
        if self.probe_error:
            return (
                f"At the {moment} the database could not be asked: "
                f"{self.probe_error}. Nothing is known about what it was doing "
                "- this is not evidence that the process was not waiting on it."
            )
        own_rows = self._own_rows()
        if self.own.error:
            own_line = (
                f"The stopped process's own connections could not be listed: "
                f"{self.own.error}."
            )
        elif not own_rows:
            own_line = "The stopped process held no connection to the server."
        elif all(c[5] == "idle" for c in own_rows if len(c) > 5):
            own_line = (
                "Every connection of the stopped process was idle: the server "
                "had answered it and was waiting for the process, which was "
                "stuck on its own side."
            )
        else:
            own_line = (
                "The stopped process's own connections (own = *) show what the "
                "server was doing for it."
            )
        others = self.qualifying - len(own_rows)
        if others:
            head = (
                f"At the {moment} the database had lock waits, or backends "
                f"stuck in one state for {STALLED_BACKEND_S}s or more:"
            )
        else:
            head = (
                f"At the {moment} the database had no lock waits and no backend "
                f"stuck in one state for {STALLED_BACKEND_S}s or more, "
                "connections still starting up included."
            )
        unlisted = self.qualifying - len(self.rows)
        cut_line = (
            f" {unlisted} more qualifying backends are not listed: the listing "
            f"stops at {len(self.rows)} rows, the stopped process's own first, "
            "then the oldest."
            if unlisted > 0
            else ""
        )
        block = self.block()
        return f"{head} {own_line}{cut_line}" + (f"\n{block}" if block else "")


def database_snapshot(
    stalled_s: int = STALLED_BACKEND_S,
    client_pids: Sequence[int] = (),
    *,
    database: str = "postgres",
    max_rows: int = SNAPSHOT_ROWS,
) -> DatabaseSnapshot:
    """Ask the server what it was doing, with ``client_pids``' own connections.

    ``database`` is the one psql connects to for the probe; ``max_rows``
    bounds the listing (the report counts what it leaves out).
    """
    own = client_ports(client_pids)
    try:
        probe = subprocess.run(
            [
                "psql",
                "--no-psqlrc",
                "-XAt",
                "-F",
                " | ",
                "-c",
                snapshot_sql(stalled_s, own.ports, max_rows),
                database,
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DatabaseSnapshot(
            probe_error=f"psql did not answer within {PROBE_TIMEOUT_S}s", own=own
        )
    except OSError as exc:
        return DatabaseSnapshot(probe_error=f"psql could not run: {exc}", own=own)
    if probe.returncode != 0:
        why = (probe.stderr or "").strip().splitlines()
        return DatabaseSnapshot(
            probe_error=f"psql exited {probe.returncode}"
            + (f" ({why[0]})" if why else ""),
            own=own,
        )
    # `qualifying | own | pid | ...`: the count leads, so the query text at
    # the end of a row can hold the separator without disturbing it.
    counted = [ln.split(" | ", 1) for ln in probe.stdout.splitlines() if " | " in ln]
    return DatabaseSnapshot(
        rows=tuple(row for _, row in counted),
        qualifying=int(counted[0][0]) if counted else 0,
        own=own,
    )


# ── what the process's own pools were doing ──────────────────────────────────

POOL_MARKER = (
    "── client-side database pools at the timeout "
    "(read inside each process of the stopped tree) ──"
)

#: How long the processes of a stopped tree get to answer, together.
POOL_PROBE_TIMEOUT_S = 5.0

#: How often the answers are looked for while they are awaited.
POOL_PROBE_POLL_S = 0.05


def _answer_int(entry: dict[str, int | str], key: str) -> int:
    value = entry.get(key, 0)
    return value if isinstance(value, int) else 0


def _answer_str(entry: dict[str, int | str], key: str) -> str:
    value = entry.get(key, "")
    return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class PoolState:
    """One live pool as its process saw it (the native ``_db_pool_stats``)."""

    #: Who opened it: ``poolprobe.SOURCE_DATABASE`` (a ``Database``) or
    #: ``poolprobe.SOURCE_DJANGO`` (a Django backend connection).
    source: str
    handle: int
    #: How many of the source's instances share the pool.
    refs: int
    database: str
    search_path: str
    #: The pool's size: every connection it may hold.
    total: int
    #: Checked out — by a thread for life (``thread_owned``), a transaction,
    #: or one statement.
    in_use: int
    available: int
    #: Slots never opened yet (filled by the acquire that needs one).
    missing: int
    #: Threads parked in the acquire right now, waiting for a connection.
    waiters: int
    max_waiters: int
    wait_count: int
    timeout_count: int
    #: Connections pinned to a thread for that thread's life.
    thread_owned: int
    acquire_timeout_ms: int

    @classmethod
    def from_answer(cls, entry: dict[str, int | str]) -> PoolState:
        return cls(
            source=_answer_str(entry, "source"),
            handle=_answer_int(entry, "handle"),
            refs=_answer_int(entry, "refs"),
            database=_answer_str(entry, "database"),
            search_path=_answer_str(entry, "search_path"),
            total=_answer_int(entry, "total"),
            in_use=_answer_int(entry, "in_use"),
            available=_answer_int(entry, "available"),
            missing=_answer_int(entry, "missing"),
            waiters=_answer_int(entry, "waiters"),
            max_waiters=_answer_int(entry, "max_waiters"),
            wait_count=_answer_int(entry, "wait_count"),
            timeout_count=_answer_int(entry, "timeout_count"),
            thread_owned=_answer_int(entry, "thread_owned"),
            acquire_timeout_ms=_answer_int(entry, "acquire_timeout_ms"),
        )

    def line(self) -> str:
        where = self.database + (f"/{self.search_path}" if self.search_path else "")
        return (
            f"pool {self.handle} ({where or 'unnamed'}, {self.refs} {self.source}): "
            f"size {self.total}, in use {self.in_use}, available {self.available}, "
            f"unopened {self.missing}, waiters {self.waiters} "
            f"(max {self.max_waiters}), thread-owned {self.thread_owned}, "
            f"waits {self.wait_count}, timeouts {self.timeout_count}, "
            f"acquire timeout {self.acquire_timeout_ms} ms"
        )


@dataclass(frozen=True, slots=True)
class ProcessPools:
    """One process's answer: its live pools, or why there is none."""

    pid: int
    pools: tuple[PoolState, ...] = ()
    #: Why the pools are not (all) known; "" when every one was read.
    error: str = ""


@dataclass(frozen=True, slots=True)
class ClientPoolSnapshot:
    """The stopped tree's client-side database state: one entry per process
    that had a pool open (a ``Database``'s or a Django connection's). A
    process that never opened one has no probe and no entry."""

    processes: tuple[ProcessPools, ...] = ()

    @property
    def waiting(self) -> int:
        return sum(pool.waiters for proc in self.processes for pool in proc.pools)

    def block(self) -> str:
        lines: list[str] = []
        for proc in self.processes:
            lines.extend(f"pid {proc.pid} {pool.line()}" for pool in proc.pools)
            if proc.error:
                lines.append(f"pid {proc.pid}: {proc.error}")
            elif not proc.pools:
                lines.append(f"pid {proc.pid}: every pool it opened is closed")
        body = "\n".join(f"    │ {ln}" for ln in lines)
        return f"    {POOL_MARKER}\n{body}"

    def describe(self, moment: str) -> str:
        """The evidence as a sentence, then one line per pool."""
        if not self.processes:
            return (
                f"At the {moment} no process of the stopped tree had a database "
                "pool open (a Database's or a Django connection's), so no thread "
                "was waiting for a pooled connection."
            )
        waiting = self.waiting
        if waiting:
            head = (
                f"At the {moment} {waiting} thread(s) were waiting for a pooled "
                "connection — a wait inside the process, which no backend row "
                "shows:"
            )
        elif any(proc.error for proc in self.processes):
            head = (
                f"At the {moment} not every process could say what its pools "
                "were doing:"
            )
        else:
            head = f"At the {moment} no thread was waiting for a pooled connection:"
        return f"{head}\n{self.block()}"


def make_pool_probe_dir() -> Path:
    """A fresh directory for one file's processes to arm their probes in
    (:data:`hyperdjango.poolprobe.POOL_PROBE_ENV`). The caller removes it."""
    root = scratch_dir("poolprobe")
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="file_", dir=root))


def _read_answer(path: Path, pid: int) -> ProcessPools:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return ProcessPools(pid=pid, error=f"its answer could not be read: {exc}")
    pools = tuple(PoolState.from_answer(entry) for entry in document["pools"])
    return ProcessPools(pid=pid, pools=pools, error=document["error"])


def client_pool_snapshot(
    directory: Path,
    pids: Sequence[int],
    timeout_s: float = POOL_PROBE_TIMEOUT_S,
) -> ClientPoolSnapshot:
    """Ask every process in ``pids`` that armed a probe in ``directory`` for
    its live pools, and wait at most ``timeout_s`` for all the answers.

    A process whose probe thread is not parked on its request (it could not
    run, or the process is gone) is reported as not answering — never as a
    process with no pools.
    """
    pending: list[int] = []
    answered: dict[int, ProcessPools] = {}
    for pid in pids:
        request = request_path(directory, pid)
        try:
            fd = os.open(request, os.O_WRONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            continue  # it never opened a pool: nothing to ask
        except OSError as exc:
            # ENXIO: nobody has the FIFO open for reading — the probe thread
            # is not parked on it.
            why = (
                "its probe thread was not waiting for a request"
                if exc.errno == errno.ENXIO
                else f"its probe could not be asked: {exc}"
            )
            answered[pid] = ProcessPools(pid=pid, error=why)
            continue
        try:
            os.write(fd, b"?")
        finally:
            os.close(fd)
        pending.append(pid)
    deadline = time.monotonic() + timeout_s
    while pending and time.monotonic() < deadline:
        for pid in list(pending):
            answer = answer_path(directory, pid)
            if answer.exists():
                answered[pid] = _read_answer(answer, pid)
                pending.remove(pid)
        if pending:
            time.sleep(POOL_PROBE_POLL_S)
    for pid in pending:
        answered[pid] = ProcessPools(
            pid=pid,
            error=(
                f"did not answer within {timeout_s:g}s: its probe thread could "
                "not run (every thread held by an interpreter-wide pause, or "
                "the process past finalization)"
            ),
        )
    return ClientPoolSnapshot(
        processes=tuple(answered[pid] for pid in pids if pid in answered)
    )
