"""The marketplace e2e files' race harness: writers in flight at once behind a held lock.

A race is staged so that every racing writer is IN FLIGHT together: a third
connection (the holder) takes a row lock the writers' verbs will ask for,
the writers start on threads of their own (each with its own event loop — two
on one loop could never contend, the first to wait stops the loop the other
needs), and the holder lets go only once every writer has

1. REPORTED its row-locking statement on the wire and not answered — each
   writer watches its own statements through an ``execute_wrapper`` on its
   flow, so a writer that never got there is told apart from one slow to; and
2. shows, in the lock manager as it stands (``pg_blocking_pids`` — live in
   any transaction, never a ``pg_stat_activity`` copy), behind the holder:
   directly, or behind another writer that is (row lockers queue: the second
   waits on the tuple lock the first holds).

A writer that finishes first means the race did not overlap; a wait that
does not end within its bound reads each writer's trail back with
PostgreSQL's view of its backend (``testkit.pgactivity``, statistics copy
dropped first), so a harness defect fails with evidence instead of hanging.

This is the proof shape of the batch race (the M6b mechanism: a wait on
``pg_stat_activity`` from inside the holder's transaction reads a copy taken
at its first read and never sees a racer born after it).

Usage:
    writers = [Writer(work, db, "trailer"), Writer(other, db, "expiry")]
    overlap = await start_behind(locker, holder_pid, writers, timeout_s=10.0)
    for writer in writers:
        await writer.joined()
"""

import asyncio
import enum
import threading
import time as time_mod
from collections.abc import Callable, Coroutine, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from hyperdjango.database import Database
from hyperdjango.testkit.pgactivity import activity_rows, blocking_pids
from hyperdjango.where import BindValue


class Phase(enum.Enum):
    """Where one racing writer is, as it reports it."""

    QUEUED = "queued"  # submitted; its thread has not picked it up
    GATED = "gated"  # on its thread, waiting for the gate
    CONNECTING = "connecting"  # asking for its backend (its first query)
    CONNECTED = "connected"  # its backend known; the verb is starting
    SENT = "statement sent"  # a statement is on the wire, not yet answered
    ANSWERED = "statement answered"  # the last statement came back
    FINISHED = "finished"  # the verb returned or raised


RACERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="racer")
"""The two threads racing writers run on — two at a time is every race the
marketplace stages."""


@dataclass(slots=True)
class Writer[R]:
    """One writer on a thread of its own, reporting where it is: its
    backend's pid (asked on the connection its thread holds, before the
    verb), and every statement it puts on the wire, as it sends it and as it
    is answered."""

    work: Callable[[], Coroutine[None, None, R]]
    db: Database
    name: str
    gate: threading.Event = field(default_factory=threading.Event)
    result: R | None = None
    error: BaseException | None = None
    future: Future[None] | None = None
    phase: Phase = Phase.QUEUED
    pid: int | None = None
    statement: str = ""
    trail: list[str] = field(default_factory=list)
    started: float = field(default_factory=time_mod.monotonic)

    def _enter(self, phase: Phase) -> None:
        self.phase = phase
        elapsed = time_mod.monotonic() - self.started
        what = f" {self.statement[:70]!r}" if phase is Phase.SENT else ""
        self.trail.append(f"{elapsed:.3f}s {phase.value}{what}")

    def start(self) -> None:
        self.started = time_mod.monotonic()
        self.future = RACERS.submit(self._run)

    def _run(self) -> None:
        self._enter(Phase.GATED)
        self.gate.wait()
        try:
            self.result = asyncio.run(self._go())
        except Exception as exc:  # the refusal is what the check reads
            self.error = exc
        finally:
            self._enter(Phase.FINISHED)

    async def _go(self) -> R:
        self._enter(Phase.CONNECTING)
        self.pid = await self.db.query_val("SELECT pg_backend_pid()")
        self._enter(Phase.CONNECTED)
        with self.db.execute_wrapper(self._observe):
            return await self.work()

    def _observe[T](
        self,
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        self.statement = sql
        self._enter(Phase.SENT)
        try:
            return execute(sql, params)
        finally:
            self._enter(Phase.ANSWERED)

    @property
    def done(self) -> bool:
        return self.future is not None and self.future.done()

    @property
    def waiting_to_lock(self) -> bool:
        """It reported a locking statement on the wire and no answer: a row
        lock (``FOR UPDATE``, or an ``UPDATE`` — a counter row such as a
        watch ledger's head) or a key lock (``hyperdjango.locks.locked_key``,
        an advisory transaction lock — a settlement period's book, a quota
        pool)."""
        return self.phase is Phase.SENT and (
            "FOR UPDATE" in self.statement
            or self.statement.startswith("UPDATE")
            or "pg_advisory_xact_lock" in self.statement
        )

    async def joined(self) -> None:
        if self.future is not None:
            await asyncio.wrap_future(self.future)


@dataclass(frozen=True, slots=True)
class Overlap:
    """Whether every writer was seen blocked behind the held lock at once,
    and — when not — what each had reported and what PostgreSQL said of its
    backend when the wait gave up."""

    overlapped: bool
    waited: float
    diagnosis: str = ""


_BACKENDS_SQL = (
    "SELECT pid, state, wait_event_type, wait_event, "
    "pg_blocking_pids(pid) AS blockers, left(query, 90) AS query "
    "FROM pg_stat_activity WHERE pid = ANY($1)"
)


def behind(pid: int | None, holder: int, blockers: dict[int, tuple[int, ...]]) -> bool:
    """Whether backend ``pid`` waits on ``holder`` — directly, or behind
    another racer that does."""
    chain: set[int] = set()
    while pid is not None and pid in blockers and pid not in chain:
        chain.add(pid)
        if holder in blockers[pid]:
            return True
        pid = next((b for b in blockers[pid] if b in blockers), None)
    return False


async def all_blocked[R](
    locker: Database, holder: int, writers: Sequence[Writer[R]], *, timeout_s: float
) -> Overlap:
    """Wait until every writer has reported its row-locking statement sent
    (and not answered) AND the lock manager shows its backend behind
    ``holder`` (module docstring). Bounded by ``timeout_s`` only so a
    harness defect fails with the trails instead of hanging."""
    began = time_mod.monotonic()
    deadline = began + timeout_s
    while time_mod.monotonic() < deadline:
        if any(w.done for w in writers):
            break
        if all(w.waiting_to_lock for w in writers):
            blockers = await blocking_pids(
                locker, [w.pid for w in writers if w.pid is not None]
            )
            if all(behind(w.pid, holder, blockers) for w in writers):
                if not any(w.done for w in writers):
                    return Overlap(True, time_mod.monotonic() - began)
                break
        await asyncio.sleep(0.005)
    pids = [w.pid for w in writers if w.pid is not None]
    seen = (
        {row["pid"]: row for row in await activity_rows(locker, _BACKENDS_SQL, pids)}
        if pids
        else {}
    )
    lines = [
        f"{w.name}: pid {w.pid} phase {w.phase.value!r} done={w.done} "
        f"trail {w.trail} backend {seen.get(w.pid) if w.pid is not None else None}"
        for w in writers
    ]
    return Overlap(False, time_mod.monotonic() - began, " | ".join(lines))


async def start_behind[R](
    locker: Database, holder: int, writers: Sequence[Writer[R]], *, timeout_s: float
) -> Overlap:
    """Start ``writers`` together (every gate opened at once) while ``locker``
    — whose backend is ``holder`` — holds the lock they will ask for, and
    wait until all of them are blocked behind it (:func:`all_blocked`). The
    caller ends its transaction afterwards to let them go, then joins them."""
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.gate.set()
    return await all_blocked(locker, holder, writers, timeout_s=timeout_s)
