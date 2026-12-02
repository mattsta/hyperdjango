"""Whether the running code is a provisioning command's, not the serving deployment's.

``hyper setup --seed`` runs a service's seed, and a seed that needs what the
server has (the pool, the organization tables and roles, the meters) runs
inside the application's lifespan -- whose startup starts every background
owner the application installed. One of them is the job engine's embedded
fleet, whose housekeeping thread fires the deployment's due schedules and runs
the monitor's sweeps. Those are the SERVING deployment's clock-driven work: in
a setup process they made what a seed run wrote depend on the minute it ran
(a boot that crossed a cron tick fired the marketplace's minute schedules and
folded its analytics rollups; one that did not, did not), and joined a
provisioning command to a live deployment's scheduler.

The setup command marks the seed's run with :func:`provisioning`; a background
owner that does clock-driven work asks :func:`is_provisioning` when it starts
and leaves that work to the serving processes. The job fleet still starts its
workers there -- what a seed enqueues is drained by the setup process -- but
asks for no housekeeping and runs no idle job
(:class:`~hyperdjango.jobs.embed.EmbeddedWorkers`): an idle job due a few
seconds after registering ran in any seed boot that outlived its interval, so
what a seed wrote depended on how fast the host booted it.

The mark is a ``ContextVar``: it covers the seed's coroutine and everything it
awaits (the lifespan's startup hooks run in it), and nothing another task or
process runs.

Usage::

    with provisioning():
        await seed(db)
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from hyperdjango.immortal import immortal

__all__ = ["is_provisioning", "provisioning"]

_provisioning: ContextVar[bool] = immortal(
    ContextVar("hyperdjango_provisioning", default=False)
)


@contextmanager
def provisioning() -> Iterator[None]:
    """Mark the code run inside the block as a provisioning command's."""
    token = _provisioning.set(True)
    try:
        yield
    finally:
        _provisioning.reset(token)


def is_provisioning() -> bool:
    """The running code is inside :func:`provisioning`: a setup command's seed,
    where the serving deployment's clock-driven work does not run."""
    return _provisioning.get()
