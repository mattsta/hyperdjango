"""Two real transactions racing through ``OrgService``, interleaved on purpose.

Each lane is its own thread, its own event loop, its own ``Database`` pool and
so its own PostgreSQL backend — nothing serializes the two but the database.
A lane pauses at a named point in the service (a subclass hook that runs the
real method first), right after the check the race is about, and waits there
until the OTHER lane has either:

* reached its own pause point — both checks passed on the same snapshot, the
  interleaving that breaks an invariant held only in Python; or
* blocked on a lock — the write authority serialized the two, which is the
  interleaving a correct implementation produces; or
* finished — it was refused before it got that far.

The "blocked on a lock" test asks ``pg_stat_activity`` for the other lane's
backend, found by the ``application_name`` its pool connects with, so another
test's lock waits in the same database cannot answer for it. It asks through
``testkit.pgactivity``, which drops PostgreSQL's per-transaction statistics
copy before each read, so a lane born after the monitor's first read is never
hidden from it. The wait is a condition, bounded only by a deadline that fails
the run loudly if neither thing ever happens.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.database import Database
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends

#: How long a paused lane waits for the other lane to arrive or block before
#: the race is declared broken. A failure bound, never the answer.
PAUSE_DEADLINE_SECONDS = 30.0


def lane_url(base: str, name: str) -> str:
    """``base`` with the lane's ``application_name``, so its backend can be
    found in ``pg_stat_activity``."""
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}application_name={name}"


@dataclass(slots=True)
class Lane:
    """One side of a race."""

    name: str
    points: frozenset[str]
    passed: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    paused: bool = False


@dataclass(slots=True)
class Outcome[T]:
    """What one lane's call returned, or what it raised."""

    value: T | None = None
    error: BaseException | None = None


@dataclass(slots=True)
class Race:
    """Two lanes over one database."""

    url: str
    lanes: dict[str, Lane]

    def other(self, me: str) -> Lane:
        for name, lane in self.lanes.items():
            if name != me:
                return lane
        raise KeyError(me)


async def _lock_waiting(monitor: Database, application_name: str) -> bool:
    return bool(
        await count_backends(
            monitor,
            BackendMatch(application_name=application_name, waiting_on_lock=True),
        )
    )


@dataclass(slots=True)
class Gate:
    """The pause a lane's service calls at each hook point."""

    race: Race
    me: str
    monitor: Database

    async def __call__(self, point: str) -> None:
        lane = self.race.lanes[self.me]
        if point not in lane.points or lane.paused:
            return
        lane.paused = True
        lane.passed.set()
        other = self.race.other(self.me)
        deadline = time.monotonic() + PAUSE_DEADLINE_SECONDS
        while not (other.passed.is_set() or other.done.is_set()):
            if await _lock_waiting(self.monitor, other.name):
                return
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"lane {other.name!r} neither reached its pause point, "
                    f"blocked on a lock, nor finished"
                )
            await asyncio.sleep(0.005)


def run_race[T](
    url: str,
    jobs: dict[str, tuple[frozenset[str], Callable[[Database, Gate], Awaitable[T]]]],
) -> dict[str, Outcome[T]]:
    """Run each job on its own thread and connection; return every outcome.

    ``jobs`` maps a lane name to the hook points it pauses at and the job,
    which receives its own ``Database`` and the ``Gate`` its service calls.
    """
    race = Race(
        url=url,
        lanes={
            name: Lane(name=name, points=points) for name, (points, _) in jobs.items()
        },
    )
    outcomes: dict[str, Outcome[T]] = {name: Outcome() for name in jobs}

    def work(name: str, job: Callable[[Database, Gate], Awaitable[T]]) -> None:
        async def body() -> None:
            db = Database(lane_url(url, name), max_size=2)
            monitor = Database(lane_url(url, f"{name}_monitor"), max_size=1)
            await db.connect()
            await monitor.connect()
            try:
                outcomes[name].value = await job(db, Gate(race, name, monitor))
            # blind-except: the lane's outcome IS what it raised; the caller
            # asserts on it, so it is recorded rather than propagated.
            except Exception as exc:
                outcomes[name].error = exc
            finally:
                race.lanes[name].done.set()
                await monitor.disconnect()
                await db.disconnect()

        asyncio.run(body())

    threads = [
        threading.Thread(target=work, args=(name, job), name=f"race-{name}")
        for name, (_, job) in jobs.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


__all__ = ["Gate", "Outcome", "lane_url", "run_race"]
