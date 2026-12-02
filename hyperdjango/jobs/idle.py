"""Housekeeping a fleet runs on its idle workers (``EmbeddedWorkers.on_idle``).

A subsystem that owes its rows periodic work -- draining a change feed,
sweeping lost deliveries -- registers it once with the fleet that staffs its
queue, and it runs wherever that fleet runs, with no schedule an application
has to remember to add. A worker that finds nothing to claim runs each job
whose interval has passed: at most once per interval per PROCESS (the
fleet's workers share one :class:`IdleJobs`, and the due check is taken
under its lock), so the job must be safe to run in several processes at
once. A job that raises is logged with its traceback and runs again next
interval; the worker goes on claiming.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.cache import PeriodicReap
from hyperdjango.logging import logger


@dataclass(frozen=True, slots=True)
class IdleJob:
    """One registered idle job: its function and when it is next due."""

    name: str
    job: Callable[[], Awaitable[None]]
    due: PeriodicReap


@dataclass(slots=True)
class IdleJobs:
    """The idle jobs of one fleet, shared by its workers."""

    _jobs: dict[str, IdleJob] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def register(
        self, name: str, job: Callable[[], Awaitable[None]], *, every_seconds: float
    ) -> None:
        """Run ``job`` on an idle worker at most once per ``every_seconds``.
        The same name again with the same job is a no-op; with another job,
        a ValueError. The first run is one interval after registering."""
        self._add(IdleJob(name=name, job=job, due=PeriodicReap(float(every_seconds))))

    def _add(self, idle: IdleJob) -> None:
        name = idle.name
        with self._lock:
            existing = self._jobs.get(name)
            if existing is not None:
                if existing.job is not idle.job:
                    raise ValueError(
                        f"idle job {name!r} is already registered to another function"
                    )
                return
            self._jobs[name] = idle

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._jobs)

    async def run_due(self, where: str) -> int:
        """Run every job whose interval has passed; how many ran. Claimed
        under the lock, run outside it, so two workers never run one job's
        interval twice and a slow job holds up no other worker."""
        with self._lock:
            due = [idle for idle in self._jobs.values() if idle.due.due()]
        for idle in due:
            try:
                await idle.job()
            except Exception:  # blind-except: an idle job is housekeeping; its failure is logged with the traceback and it runs again next interval, while the worker goes on claiming
                logger.exception("[{}] idle job {} failed", where, idle.name)
        return len(due)


__all__ = ["IdleJob", "IdleJobs"]
