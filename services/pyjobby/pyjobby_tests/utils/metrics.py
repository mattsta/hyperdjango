"""Reading a Prometheus exposition in tests, and binding the collectors."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from hyperdjango.database import Database
from hyperdjango.jobs.db import DEFAULT_LIVENESS_GRACE_SECONDS
from hyperdjango.jobs.metrics import (
    register_jobs_collectors,
    unregister_jobs_collectors,
)


def parse_samples(body: str) -> dict[str, float]:
    """Map ``name{labels}`` -> value for every sample line in an exposition."""
    return {
        line.split(" ", 1)[0]: float(line.rsplit(" ", 1)[1])
        for line in body.splitlines()
        if line and not line.startswith("#")
    }


def jobs_samples(body: str) -> dict[str, float]:
    """:func:`parse_samples` narrowed to the job engine's own series.

    ``/metrics`` is the platform's exposition, so it also carries the
    telemetry registry's ``hyperdjango_*`` series; a contract about what
    the engine emits is a contract about the ``hyperdjango_jobs_*`` ones."""
    return {
        k: v
        for k, v in parse_samples(body).items()
        if k.startswith("hyperdjango_jobs_")
    }


@contextmanager
def jobs_collectors_bound(
    database: Database,
    *,
    liveness_grace_seconds: float = DEFAULT_LIVENESS_GRACE_SECONDS,
) -> Iterator[None]:
    """pyjobby's collectors registered on ``database`` for the block, as
    the front's startup registers them, but with a ttl of 0: a test
    writes rows and scrapes again at once, and must see the database, not
    the previous scrape's answer. ``replace`` because a test may rebind
    (another grace, another schema) inside one process."""
    register_jobs_collectors(
        database,
        liveness_grace_seconds=liveness_grace_seconds,
        ttl_seconds=0.0,
        replace=True,
    )
    try:
        yield
    finally:
        unregister_jobs_collectors()
