"""
Every configured database pool is sampled, not just the default one.

# hyper-test: db_isolated

What was wrong
--------------
The pool sampler read the module-global `_db` and returned. Seven gauges —
size, in-use, available, waiters, the waiter high-water mark, acquires and
timeouts — described one pool, and the seven names said nothing about which.

A ConnectionManager opens a separate pool per configured alias, which is the
entire point of the module, so a primary/replica deployment exported seven
numbers for the primary and none for the replicas. When read traffic stalled,
the pool dashboard was green, because it was the primary's dashboard, and the
number that would have said the read pool was undersized for its worker
threads — the exact pathology the dynamic pool sizing exists to prevent — was
never collected.

What this proves
----------------
* A pool registered under an alias is sampled, and its readings appear under
  that alias, carrying the size that pool was actually opened with — so two
  pools of different sizes are distinguishable rather than aliased together.
* Every pool shares one metric family per reading, distinguished by a `pool`
  label — adding a replica adds a series, never a new metric name.
* A pool that is deregistered when it closes stops being read, so the gauges
  cannot serve a dead pool's last numbers as if it were idle.
* ConnectionManager registers what it opens: the aliases it was configured
  with are the aliases that appear.

With the walk over registered pools reverted, the alias series is absent
entirely and those checks fail.
"""

import asyncio

from hyperdjango.conf import resolve_database_url
from hyperdjango.database import (
    Database,
    _sample_pool_gauges,
    register_pool_for_sampling,
    unregister_pool_for_sampling,
)
from hyperdjango.multi_db import ConnectionManager
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

REPLICA_POOL_SIZE = 3
ANALYTICS_POOL_SIZE = 2


def _value(name: str, alias: str) -> float:
    text = collect_prometheus_text().decode("utf-8")
    prefix = f'{name}{{pool="{alias}"}} '
    for line in text.splitlines():
        if line.startswith(prefix):
            try:
                return float(line[len(prefix) :])
            except ValueError:
                return 0.0
    return 0.0


def _present(name: str, alias: str) -> bool:
    text = collect_prometheus_text().decode("utf-8")
    prefix = f'{name}{{pool="{alias}"}} '
    return any(line.startswith(prefix) for line in text.splitlines())


def _type_lines(name: str) -> list[str]:
    text = collect_prometheus_text().decode("utf-8")
    return [ln for ln in text.splitlines() if ln.startswith(f"# TYPE {name} ")]


async def _run() -> None:
    url = resolve_database_url()

    replica = Database(url, min_size=1, max_size=REPLICA_POOL_SIZE)
    await replica.connect()
    try:
        register_pool_for_sampling("replica", replica)
        _sample_pool_gauges()
        check(
            "a registered pool is sampled under its alias",
            _present("hyperdjango_pool_total_connections", "replica"),
        )
        check(
            "the alias series carries THAT pool's size",
            _value("hyperdjango_pool_total_connections", "replica")
            == REPLICA_POOL_SIZE,
            f"got {_value('hyperdjango_pool_total_connections', 'replica')}",
        )
        check(
            "the alias pool reports its waiters too",
            _present("hyperdjango_pool_waiters", "replica"),
        )
        check(
            "the alias is a label on the shared family, not a family of its own",
            _type_lines("hyperdjango_pool_total_connections")
            == ["# TYPE hyperdjango_pool_total_connections gauge"],
            f"got {_type_lines('hyperdjango_pool_total_connections')}",
        )

        # A second pool of a different size must not be folded into the first.
        analytics = Database(url, min_size=1, max_size=ANALYTICS_POOL_SIZE)
        await analytics.connect()
        try:
            register_pool_for_sampling("analytics", analytics)
            _sample_pool_gauges()
            check(
                "two pools report two different sizes",
                _value("hyperdjango_pool_total_connections", "analytics")
                == ANALYTICS_POOL_SIZE
                and _value("hyperdjango_pool_total_connections", "replica")
                == REPLICA_POOL_SIZE,
                f"analytics="
                f"{_value('hyperdjango_pool_total_connections', 'analytics')} "
                f"replica={_value('hyperdjango_pool_total_connections', 'replica')}",
            )
        finally:
            unregister_pool_for_sampling("analytics")
            await analytics.disconnect()
    finally:
        unregister_pool_for_sampling("replica")
        await replica.disconnect()

    # A deregistered pool is no longer read. The gauge keeps its last value —
    # that is what a gauge does — but nothing touches the closed handle.
    before = _value("hyperdjango_pool_total_connections", "replica")
    _sample_pool_gauges()
    check(
        "a deregistered pool is not read again",
        _value("hyperdjango_pool_total_connections", "replica") == before,
    )

    # And the manager registers what it opens.
    manager = ConnectionManager()
    await manager.configure(
        {
            "default": url,
            "reports": {"url": url, "min_size": 1, "max_size": ANALYTICS_POOL_SIZE},
        }
    )
    try:
        _sample_pool_gauges()
        check(
            "ConnectionManager registers each alias it opens",
            _value("hyperdjango_pool_total_connections", "reports")
            == ANALYTICS_POOL_SIZE,
            f"got {_value('hyperdjango_pool_total_connections', 'reports')}",
        )
    finally:
        await manager.close_all()


def main() -> bool:
    enable()
    try:
        asyncio.run(_run())
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
