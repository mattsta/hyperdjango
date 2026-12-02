"""A pass run every N seconds on a thread of its own -- the platform's one runner.

The deadline sweeper, the order-book job, the meter flusher, the slow-query
writer and the pool heartbeat each ran the same shape by hand: a platform
thread, an event loop of its own, a stop event, a pass, a caught failure, a
wait. Each hand copy differed where it mattered: only the sweeper isolated
its loop's default executor (the others' ``run_in_executor(None, ...)`` took
the stdlib pool, whose threads keep the first caller's context), and their
readiness rules disagreed -- the book job reported ready while its every
pass failed, because it only asked whether its thread was alive.

:class:`PeriodicPass` is that shape once:

* the pass is an ``async`` callable run on the thread's own loop (its
  default executor isolated, ``threadstart.isolate_default_executor``), in
  an EMPTY context (``threadstart.platform_thread``: a runner started from
  a request carries none of its tenant or trace);
* it returns the seconds until the next pass when that is SOONER than the
  interval (``0``: at once -- a backlog), or None for the interval;
  :meth:`PeriodicPass.wake` runs the next pass now (a LISTEN callback);
* a pass that raises is counted on the runner's own failure counter and
  logged with its traceback, and the next pass retries -- the runner
  outlives it;
* READINESS IS A RECENT SUCCESSFUL PASS, not a live thread (the job
  engine's housekeeping rule, lifted here): :meth:`PeriodicPass.is_running`
  is started, its thread alive, and a pass completed within
  :func:`stale_after` of now (counted from the start, so a runner just
  started is ready). A runner whose every pass fails reads not ready once
  that passes;
* :meth:`PeriodicPass.install` runs it with an application by the
  platform's one rule -- started with the application (which puts it on the
  shutdown path) and reported on its readiness route under the runner's
  ``readiness`` name;
* ``final`` runs once after a stop, on the same loop (a buffer written out
  rather than dropped).

Gate: tests/test_periodic_passes_through_the_primitive.py -- an event loop
built on a platform thread outside this module is a stated long-lived loop
(a server, a delivery loop, a worker), never another hand-rolled pass.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.logging import logger
from hyperdjango.telemetry.metrics import Counter
from hyperdjango.threadstart import isolate_default_executor, platform_thread
lazy from hyperdjango.app import HyperApp
lazy from hyperdjango.tasks import track_started_workers, untrack_started_workers

#: A pass is stale -- and its runner not ready -- once none has succeeded for
#: this many of its intervals...
STALE_AFTER_INTERVALS = 3
#: ...and never sooner than this: a pass that legitimately runs long (a
#: monitor cycle draining retention, a sweep of a backlog) must not flap the
#: readiness route and page on nothing.
STALE_AFTER_FLOOR_SECONDS = 120.0

#: The pass: its awaitable returns the seconds until the next pass when that
#: is sooner than the interval (0: at once), or None for the interval.
type Pass = Callable[[], Awaitable[float | None]]


def stale_after(
    interval_seconds: float, floor_seconds: float = STALE_AFTER_FLOOR_SECONDS
) -> float:
    """Seconds without a successful pass of a runner that passes every
    ``interval_seconds`` before it reads not ready: :data:`STALE_AFTER_INTERVALS`
    intervals, never under ``floor_seconds``."""
    return max(STALE_AFTER_INTERVALS * interval_seconds, floor_seconds)


@dataclass(slots=True, eq=False)
class _Run:
    """One start of a runner: the events its thread reads. A fresh one per
    start, so a thread still finishing after a stop keeps its own (set) stop
    and never runs on beside the next start's."""

    stop: threading.Event = field(default_factory=threading.Event)
    wake: threading.Event = field(default_factory=threading.Event)


# The shutdown path tracks started owners in a weak set: weak-referenceable,
# and hashed by identity (eq=False) -- a runner is one object, not a value.
@dataclass(slots=True, weakref_slot=True, eq=False)
class PeriodicPass:
    """``run`` every ``interval_seconds`` on a platform thread of its own,
    until stopped (see the module docstring)."""

    #: The thread's name, the log lines' subject and the offload pool's prefix.
    name: str
    run: Pass
    interval_seconds: float
    #: The runner's own failure counter: one increment per pass that raised.
    failures: Counter | None = None
    #: The readiness check :meth:`install` registers; "" registers none.
    readiness: str = ""
    #: The floor of :func:`stale_after` for this runner.
    stale_floor_seconds: float = STALE_AFTER_FLOOR_SECONDS
    #: Wait one interval before the first pass (a probe that need not run at
    #: boot); otherwise the first pass runs at once.
    wait_first: bool = False
    #: Run once after a stop, on the runner's loop (failures logged).
    final: Callable[[], Awaitable[object]] | None = None
    #: The monotonic clock readiness is measured on (a test holds it with
    #: ``testkit.clock.HeldClock`` instead of racing the host's time).
    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)
    _current: _Run | None = field(default=None, init=False)
    #: When a pass last succeeded (monotonic), or the runner started.
    _last_ok: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0:
            raise ValueError(
                f"{self.name}: a periodic pass runs at a positive interval, "
                f"not {self.interval_seconds!r}"
            )

    def install(self, app: HyperApp) -> None:
        """Run this with ``app``: started when ``app`` starts (which puts it
        on the shutdown path), and reported on its readiness route as
        ``readiness`` through :meth:`is_running`. An application never
        spells the check."""

        async def start() -> None:
            self.start()

        app.on_startup(start)
        if self.readiness:
            app.add_health_check(self.readiness, self.is_running)

    def start(self) -> None:
        """Start the thread (a no-op while one runs)."""
        with self._lock:
            if self._current is not None:
                return
            run = self._current = _Run()
            self._last_ok = self.clock()
            self._thread = platform_thread(lambda: self._main(run), name=self.name)
            self._thread.start()
        track_started_workers(self)

    def stop(self, timeout: float | None = None) -> None:
        """Stop after the pass in flight (then ``final``); wait at most
        ``timeout`` seconds (default: two intervals, at least five)."""
        with self._lock:
            run, thread = self._current, self._thread
            self._current = self._thread = None
        if run is None:
            return
        untrack_started_workers(self)
        run.stop.set()
        run.wake.set()
        if thread is not None:
            thread.join(
                timeout if timeout is not None else max(5.0, self.interval_seconds * 2)
            )
            if thread.is_alive():
                logger.error(
                    "{name} did not stop within the wait; it ends after its pass",
                    name=self.name,
                )

    def wake(self) -> None:
        """Run the next pass now, not after the rest of the wait."""
        run = self._current
        if run is not None:
            run.wake.set()

    def stale_after(self) -> float:
        """Seconds without a successful pass after which it is not running."""
        return stale_after(self.interval_seconds, self.stale_floor_seconds)

    def is_running(self) -> bool:
        """Started, its thread alive, and a pass succeeded (or the runner
        started) within :meth:`stale_after` -- true from the start, false
        once its passes have failed for that long."""
        thread = self._thread
        return (
            self._current is not None
            and thread is not None
            and thread.is_alive()
            and self.clock() - self._last_ok < self.stale_after()
        )

    @property
    def thread_ident(self) -> int | None:
        """The running thread's ident (a writer that must not record its
        own statements reads it), or None when not started."""
        thread = self._thread
        return None if thread is None else thread.ident

    def _main(self, run: _Run) -> None:
        loop = asyncio.new_event_loop()
        isolate_default_executor(loop, f"{self.name}-offload")
        asyncio.set_event_loop(loop)
        try:
            if self.wait_first:
                run.wake.wait(self.interval_seconds)
            while not run.stop.is_set():
                run.wake.clear()
                wait = self.interval_seconds
                try:
                    sooner = loop.run_until_complete(self.run())
                    self._last_ok = self.clock()
                    if sooner is not None:
                        wait = max(0.0, min(wait, sooner))
                # blind-except: one failed pass (a database restarting, a connection lost) is counted, logged and retried next interval; the runner must outlive it, and readiness reads the failures.
                except Exception:
                    if self.failures is not None:
                        self.failures.inc()
                    logger.exception(
                        "{name}: pass failed; retrying next interval", name=self.name
                    )
                if wait > 0:
                    run.wake.wait(wait)
            if self.final is not None:
                try:
                    loop.run_until_complete(self.final())
                # blind-except: the last pass after a stop; its failure is logged, and the stop goes on.
                except Exception:
                    logger.exception("{name}: final pass failed", name=self.name)
        finally:
            loop.close()


__all__ = [
    "STALE_AFTER_FLOOR_SECONDS",
    "STALE_AFTER_INTERVALS",
    "Pass",
    "PeriodicPass",
    "stale_after",
]
