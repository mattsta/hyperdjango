"""An application whose installed queue provides a resource, for
``hyper jobs worker --app pyjobby_tests.worker_app_resources:app``
(test_worker_app_resources.py).

The queue's database is never opened here: a standalone worker reads only the
providers the application declares, and serves its queue on its own pool.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field

from hyperdjango import HyperApp
from hyperdjango.database import Database
from hyperdjango.jobs import job
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.stored_results import StoredResults
from hyperdjango.storage import MemoryStorage

#: The queue the application installs and the worker serves.
QUEUE = "wr_resources"


@dataclass
class Counter:
    """The resource: what the factory built it with."""

    value: int


@dataclass
class Lifecycle:
    """What the factory saw: built, then closed after the workers stopped."""

    events: list[str] = field(default_factory=list)


LIFECYCLE = Lifecycle()


def counter() -> Generator[Counter]:
    LIFECYCLE.events.append("built")
    yield Counter(41)
    LIFECYCLE.events.append("closed")


@job(name="wr_count")
async def count(step: int, tally: Counter) -> int:
    return tally.value + step


#: A result store only this application's module declares: importing the
#: application (``hyper jobs monitor --app``) is what makes it sweepable.
EXPORTS = StoredResults(MemoryStorage(), name="wr_exports", prefix="wr/exports")


@job(name="wr_export", result_store=EXPORTS)
async def export(n: int) -> list[int]:
    return list(range(n))


app = HyperApp()
queue = JobQueue(
    Database("postgresql://worker-app-resources.invalid/unused"), name=QUEUE
)
queue.provide(Counter, counter)
queue.install(app)
