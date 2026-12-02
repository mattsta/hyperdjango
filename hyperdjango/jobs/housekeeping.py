"""The scheduler and the monitor, run by embedded fleets on ONE thread per database.

``hyper jobs scheduler`` and ``hyper jobs monitor`` are processes an
operator runs beside a worker fleet. An application that runs its fleets in
its own process (:class:`~hyperdjango.jobs.embed.EmbeddedWorkers`, and every
:class:`~hyperdjango.jobs.queue.JobQueue`) runs both here instead: one
platform thread per DATABASE per process, on its own loop and its own small
pool, that fires every due schedule each scheduler interval and runs one
monitor cycle (timeouts, dead workers, stuck claims, stranded waiters,
retention) each monitor interval.

One per database, not one per fleet: both passes work over the whole jorb
tables, never one queue's rows, so a process with four queues on one
database running four of each did the same work four times -- correct
(every pass is SKIP LOCKED-safe) but four pools, four threads and four
times the statements. Each started fleet takes a lease
(:func:`acquire_housekeeping`) stating what it wants; the thread runs what
the leases together want and stops when the last is released:

* the scheduler runs when any lease asks for it, at the SHORTEST interval
  asked, and fires against the HIGHEST priority ceiling among them -- a
  firing above it is SKIPPED (never disabled: another deployment on the
  database may claim higher, and its scheduler fires it);
* the monitor runs at the shortest monitor interval asked, one cycle per
  distinct :class:`~hyperdjango.jobs.monitor.MonitorPolicy` (leases asking
  the same policy share one cycle; a different retention is honoured, not
  overruled).

A lease joining or leaving re-reads all of that at once, not at the next
pass.

READINESS IS A RECENT SUCCESSFUL PASS, not a live thread: a thread that is
alive but whose database never answers, or whose every scheduler pass or
monitor cycle fails, fires no schedule and recovers no job. So
:meth:`Housekeeping.is_running` -- what ``<queue>.housekeeping`` reports --
is the thread alive AND, for each pass the leases ask for, one that
succeeded within :func:`stale_after` of now (counted from when the pass was
first asked for, so a thread just started is ready). A monitor cycle
succeeds when none of its sweeps failed. Every failure is also counted
(``hyperdjango_jobs_housekeeping_pass_failures_total{pass}``).

The scheduler pass also wakes EARLY for a tick: after each pass it reads the
earliest enabled schedule's next tick on the database clock and comes back
then when that is sooner than the interval (never under the scheduler's
50 ms floor), so an interval of one second fires every second. The bound on
how late a sub-minute tick fires is therefore the floor plus a monitor cycle
in flight on the same thread -- and, for a schedule written while this
thread sleeps (a new declaration, ``schedules run``), one interval until the
pass that first sees it.

On a thread of its own -- not as idle work of the workers -- because a fleet
whose queue is never empty never idles, and its schedules must still fire
and a crashed process's jobs still be recovered. Every pass is safe beside
any number of others (the scheduler fires each due row under FOR UPDATE SKIP
LOCKED re-checked on the database clock; every monitor sweep is one atomic
statement over SKIP LOCKED rows), so another process's housekeeping, or a
standalone scheduler or monitor process, may run as well.

While the scheduler pass is asked for, the thread marks its schema as fired
(:class:`~hyperdjango.jobs.db.FirerPresence`: a schema-scoped advisory lock
held on one extra session) -- what ``hyper doctor``'s jobs/housekeeping
check counts -- and drops the mark when no lease asks for it any more.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field

from hyperdjango.database import Database
from hyperdjango.logging import logger
from hyperdjango.periodic import stale_after
from hyperdjango.threadstart import platform_thread, set_on_loop

from .db import HOUSEKEEPING_APPLICATION_NAME, FirerPresence, open_database
from .metrics import (
    HOUSEKEEPING_FAILED_CONNECT,
    HOUSEKEEPING_FAILED_MONITOR,
    HOUSEKEEPING_FAILED_SCHEDULER,
    HOUSEKEEPING_PASS_FAILURES,
)
from .monitor import (
    MONITOR_POOL_MAX_SIZE,
    MONITOR_POOL_MIN_SIZE,
    MonitorPolicy,
    monitor_cycle,
)
from .scheduler import Scheduler, wake_after

#: Seconds between attempts to open the database when it does not answer.
OPEN_RETRY_SECONDS = 5.0

#: The longest the pass loop sleeps when nothing is due: with no lease left
#: it is being stopped, and a stop or a lease change wakes it sooner anyway.
IDLE_RECHECK_SECONDS = 60.0

#: The pass kinds whose last success readiness reads -- each by the
#: platform's one staleness rule (:func:`hyperdjango.periodic.stale_after`:
#: three intervals, never under two minutes, so a monitor cycle draining
#: retention for its budget does not flap readiness). Housekeeping runs its
#: own thread rather than a :class:`~hyperdjango.periodic.PeriodicPass`: its
#: passes and their intervals are a plan the leases change while it runs,
#: and the scheduler wakes early for a tick.
SCHEDULER_PASS = "scheduler"
MONITOR_PASS = "monitor"


@dataclass(frozen=True, slots=True)
class HousekeepingDemand:
    """What one started fleet asks of its database's housekeeping."""

    #: Seconds between scheduler passes; None asks for no scheduler (a
    #: ``hyper jobs scheduler`` process fires the schedules).
    scheduler_interval_seconds: float | None
    #: The fleet's priority ceiling, which a firing is checked against.
    priority_ceiling: int
    #: The monitor's sweeps; None asks for none (a monitor process does).
    monitor: MonitorPolicy | None
    monitor_interval_seconds: float
    #: The fleet's name, for the log lines of the passes run for it.
    name: str

    @property
    def needed(self) -> bool:
        return self.scheduler_interval_seconds is not None or self.monitor is not None


@dataclass(frozen=True, slots=True)
class _Plan:
    """What the leases of one database want together, read at every pass."""

    scheduler_interval_seconds: float | None
    priority_ceiling: int
    #: Each distinct policy once, in the order its first lease arrived.
    policies: tuple[MonitorPolicy, ...]
    monitor_interval_seconds: float
    name: str


def _plan_of(demands: list[HousekeepingDemand]) -> _Plan:
    schedulers = [d for d in demands if d.scheduler_interval_seconds is not None]
    monitors = [d for d in demands if d.monitor is not None]
    policies: list[MonitorPolicy] = []
    for demand in monitors:
        if demand.monitor is not None and demand.monitor not in policies:
            policies.append(demand.monitor)
    return _Plan(
        scheduler_interval_seconds=min(
            (float(d.scheduler_interval_seconds or 0) for d in schedulers), default=None
        ),
        priority_ceiling=max((d.priority_ceiling for d in schedulers), default=0),
        policies=tuple(policies),
        monitor_interval_seconds=min(
            (d.monitor_interval_seconds for d in monitors), default=0.0
        ),
        name=",".join(dict.fromkeys(d.name for d in demands)),
    )


@dataclass(slots=True, eq=False)
class Housekeeping:
    """One database's scheduler and monitor passes, on their own thread,
    run for every lease held on it (see the module docstring)."""

    database_url: str
    _demands: dict[int, HousekeepingDemand] = field(default_factory=dict)
    _next_token: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = field(default=None, init=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False)
    _stop: asyncio.Event | None = field(default=None, init=False)
    #: Set when the leases changed: the pass loop re-reads its plan now.
    _changed: asyncio.Event | None = field(default=None, init=False)
    _ready: threading.Event = field(default_factory=threading.Event, init=False)
    #: When each pass kind last succeeded (monotonic), or was first asked
    #: for -- what readiness measures staleness from. Under ``_lock``.
    _last_ok: dict[str, float] = field(default_factory=dict, init=False)

    def plan(self) -> _Plan:
        with self._lock:
            return _plan_of(list(self._demands.values()))

    def _add(self, demand: HousekeepingDemand) -> int:
        now = time.monotonic()
        with self._lock:
            before = _plan_of(list(self._demands.values()))
            self._next_token += 1
            token = self._next_token
            self._demands[token] = demand
            # A pass kind this lease is the first to ask for is counted from
            # now: a stale reading from before anyone asked is no reading.
            if (
                demand.scheduler_interval_seconds is not None
                and before.scheduler_interval_seconds is None
            ):
                self._last_ok[SCHEDULER_PASS] = now
            if demand.monitor is not None and not before.policies:
                self._last_ok[MONITOR_PASS] = now
        self._poke()
        return token

    def _passed(self, kind: str) -> None:
        with self._lock:
            self._last_ok[kind] = time.monotonic()

    def healthy(self) -> bool:
        """Every pass kind the leases ask for succeeded within
        :func:`stale_after` of its interval (see the module docstring)."""
        now = time.monotonic()
        with self._lock:
            plan = _plan_of(list(self._demands.values()))
            last_ok = dict(self._last_ok)
        interval = plan.scheduler_interval_seconds
        if interval is not None and now - last_ok.get(
            SCHEDULER_PASS, now
        ) > stale_after(interval):
            return False
        return not (
            plan.policies
            and now - last_ok.get(MONITOR_PASS, now)
            > stale_after(plan.monitor_interval_seconds)
        )

    def _remove(self, token: int) -> int:
        """Drop one lease's demand; the number still held."""
        with self._lock:
            self._demands.pop(token, None)
            left = len(self._demands)
        self._poke()
        return left

    def _poke(self) -> None:
        loop, changed = self._loop, self._changed
        if loop is not None and changed is not None:
            set_on_loop(loop, changed)

    def start(self) -> None:
        """Start the thread (a no-op when it runs already)."""
        if self._thread is not None:
            return
        self._ready.clear()
        self._thread = platform_thread(
            self._body, name="jobs-housekeeping", daemon=True
        )
        self._thread.start()
        # the loop and its events exist before stop() can be asked
        self._ready.wait(timeout=10)

    def is_running(self) -> bool:
        """The thread is alive AND its passes are succeeding (:meth:`healthy`):
        the readiness ``<queue>.housekeeping`` reports."""
        thread = self._thread
        return thread is not None and thread.is_alive() and self.healthy()

    def stop(self, timeout: float | None = None) -> None:
        """Stop after the pass in flight; wait at most ``timeout`` seconds."""
        thread, loop, stop = self._thread, self._loop, self._stop
        if thread is None:
            return
        if loop is not None and stop is not None:
            set_on_loop(loop, stop)
        thread.join(timeout)
        self._thread = None

    def _body(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = stop = asyncio.Event()
        self._changed = changed = asyncio.Event()
        self._ready.set()
        db = await self._open(stop)
        if db is None:
            return
        scheduler: Scheduler | None = None
        # The scheduler's mark on the schema, while this thread fires it.
        presence: FirerPresence | None = None
        # When each pass last ran, and how long the scheduler's own reading
        # of the next tick said to wait after it: the next pass is computed
        # from these and the CURRENT plan every time round, so a lease that
        # asks for a shorter interval moves the next pass at once.
        last_schedule = last_monitor = float("-inf")
        schedule_wait = 0.0
        try:
            while not stop.is_set():
                plan = self.plan()
                now = time.monotonic()
                interval = plan.scheduler_interval_seconds
                if interval is None and presence is not None:
                    # No lease asks for the scheduler any more: this thread
                    # no longer fires the schedules, so it stops saying so.
                    await presence.close()
                    scheduler = presence = None
                if interval is not None:
                    if scheduler is None:
                        presence = FirerPresence(
                            db.url, db.search_path, HOUSEKEEPING_APPLICATION_NAME
                        )
                        scheduler = Scheduler(
                            db,
                            priority_ceiling=plan.priority_ceiling,
                            presence=presence,
                        )
                    if now >= last_schedule + min(schedule_wait, interval):
                        scheduler.priority_ceiling = plan.priority_ceiling
                        if await self._guarded(
                            plan.name, SCHEDULER_PASS, scheduler.fire_due()
                        ):
                            self._passed(SCHEDULER_PASS)
                        else:
                            HOUSEKEEPING_PASS_FAILURES.inc_tuple(
                                HOUSEKEEPING_FAILED_SCHEDULER
                            )
                        last_schedule = time.monotonic()
                        schedule_wait = await self._scheduler_wait(
                            plan.name, interval, scheduler
                        )
                if (
                    plan.policies
                    and now >= last_monitor + plan.monitor_interval_seconds
                ):
                    last_monitor = now
                    clean = True
                    for policy in plan.policies:
                        clean = await self._monitor_cycle(db, policy, stop) and clean
                    if clean:
                        self._passed(MONITOR_PASS)
                    else:
                        HOUSEKEEPING_PASS_FAILURES.inc_tuple(
                            HOUSEKEEPING_FAILED_MONITOR
                        )
                wake = min(
                    last_schedule + min(schedule_wait, interval)
                    if interval is not None
                    else float("inf"),
                    last_monitor + plan.monitor_interval_seconds
                    if plan.policies
                    else float("inf"),
                )
                changed.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        _first_of(stop, changed),
                        timeout=min(
                            IDLE_RECHECK_SECONDS, max(0.05, wake - time.monotonic())
                        ),
                    )
        finally:
            if presence is not None:
                await presence.close()
            await db.disconnect()

    async def _open(self, stop: asyncio.Event) -> Database | None:
        """The pool, opened once the database answers: a database that is
        down at boot (or restarting) is waited out, retried every
        :data:`OPEN_RETRY_SECONDS`, never a dead thread. None when told to
        stop first."""
        while not stop.is_set():
            try:
                return await open_database(
                    self.database_url,
                    min_size=MONITOR_POOL_MIN_SIZE,
                    max_size=MONITOR_POOL_MAX_SIZE,
                    application_name=HOUSEKEEPING_APPLICATION_NAME,
                )
            except Exception as exc:  # blind-except: the database is unreachable for now; logged, counted, and retried until it answers or the fleet stops (readiness goes false once the passes are stale)
                HOUSEKEEPING_PASS_FAILURES.inc_tuple(HOUSEKEEPING_FAILED_CONNECT)
                logger.warning(
                    "[{}] housekeeping cannot reach its database ({}); retrying in {}s",
                    self.plan().name,
                    exc,
                    OPEN_RETRY_SECONDS,
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=OPEN_RETRY_SECONDS)
        return None

    async def _scheduler_wait(
        self, name: str, interval: float, scheduler: Scheduler
    ) -> float:
        """Seconds until the next scheduler pass: ``interval``, or sooner
        when a schedule's next tick comes first (``wake_after``: never under
        its floor). A failed read of the next tick waits the interval."""
        try:
            next_tick = await scheduler.seconds_to_next_tick()
        except Exception:  # blind-except: the read is advisory (when to look again); a failure is logged and the pass waits its interval
            logger.exception("[{}] reading the next schedule tick failed", name)
            next_tick = None
        return wake_after(interval, next_tick)

    async def _guarded(self, name: str, what: str, pass_: Awaitable[int]) -> bool:
        """Run one pass; True when it returned, False when it raised (logged
        here; the caller counts it and readiness reads it)."""
        try:
            await pass_
        except Exception:  # blind-except: one failed pass (its own errors logged by the scheduler and the monitor) is retried next interval; housekeeping must outlive it
            logger.exception("[{}] {} pass failed", name, what)
            return False
        return True

    async def _monitor_cycle(
        self, db: Database, policy: MonitorPolicy, stop: asyncio.Event
    ) -> bool:
        """One monitor cycle; True when every sweep in it succeeded (each
        failed sweep is logged and counted by the monitor itself)."""
        try:
            failed = await monitor_cycle(db, policy, stop)
        except Exception:  # blind-except: monitor_cycle contains each sweep's failure; anything escaping it is logged here and the cycle retried next interval
            logger.exception("[{}] monitor pass failed", self.plan().name)
            return False
        return not failed


async def _first_of(stop: asyncio.Event, changed: asyncio.Event) -> None:
    """Return when either event is set (the stop, or a lease that changed
    the plan)."""
    waits = {
        asyncio.ensure_future(stop.wait()),
        asyncio.ensure_future(changed.wait()),
    }
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


#: The one Housekeeping per database URL in this process, while any lease
#: on it is held.
_SHARED: dict[str, Housekeeping] = {}
_SHARED_LOCK = threading.Lock()


@dataclass(slots=True, eq=False)
class HousekeepingLease:
    """One started fleet's hold on its database's housekeeping."""

    housekeeping: Housekeeping
    token: int
    _released: bool = False

    def is_running(self) -> bool:
        return not self._released and self.housekeeping.is_running()

    def release(self, timeout: float | None = None) -> None:
        """Give the lease back; the last one stops the thread (waiting at
        most ``timeout`` seconds for the pass in flight). Idempotent."""
        with _SHARED_LOCK:
            if self._released:
                return
            self._released = True
            left = self.housekeeping._remove(self.token)
            last = left == 0
            if (
                last
                and _SHARED.get(self.housekeeping.database_url) is self.housekeeping
            ):
                del _SHARED[self.housekeeping.database_url]
        if last:
            self.housekeeping.stop(timeout)


def acquire_housekeeping(
    database_url: str, demand: HousekeepingDemand
) -> HousekeepingLease | None:
    """A lease on ``database_url``'s housekeeping in this process, started
    by the first; None when ``demand`` asks for nothing to be run."""
    if not demand.needed:
        return None
    with _SHARED_LOCK:
        housekeeping = _SHARED.get(database_url)
        if housekeeping is None:
            housekeeping = _SHARED[database_url] = Housekeeping(database_url)
        token = housekeeping._add(demand)
        housekeeping.start()
    return HousekeepingLease(housekeeping, token)


def running_housekeeping() -> dict[str, Housekeeping]:
    """This process's housekeeping, by database URL (for tests and tooling)."""
    with _SHARED_LOCK:
        return dict(_SHARED)


__all__ = [
    "Housekeeping",
    "HousekeepingDemand",
    "HousekeepingLease",
    "acquire_housekeeping",
    "running_housekeeping",
]
