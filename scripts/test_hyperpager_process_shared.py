#!/usr/bin/env python3
# hyper-test: db_isolated
"""HyperPager's own background work is shared by every process (plan B5a).

With the application started (its message queue, maintenance queue and
scheduler, and the deadline sweeper running), no task queue or scheduler it
started is a process-local authority — the state the doctor's
``config/process_local_authorities`` refuses at ``PROCESS_COUNT > 1``. Its
retention sweep is a schedule declared on the maintenance job queue
(``add_retention_sweep``), a row in ``jorb_schedule`` fired once per tick
across processes. (The rate limiter and the cache are the deployment's settings
— ``RATE_LIMIT_BACKEND``, ``CACHE_BACKEND`` — and the doctor judges them on
their own.)

Peak RSS: 400 MB measured (the service app imported, set up and seeded).
"""

import asyncio

from hyperdjango.process_scope import AuthorityRole, installed_authorities
from hyperdjango.retention import SWEEP_JOB_NAME
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager.app import _maintenance_queue, app

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_OWN = frozenset({AuthorityRole.JOB_QUEUE, AuthorityRole.JOB_SCHEDULER})


async def run_tests() -> None:
    async with app.lifespan():
        installed = [e for e in installed_authorities() if e.role in _OWN]
        local = [
            f"{e.role.value}: {e.implementation}"
            for e in installed
            if not e.process_shared
        ]
        check(
            "the queues and scheduler it started are installed",
            {e.role for e in installed} == set(_OWN),
            repr(installed),
        )
        check(
            "…and none of them is process-local",
            local == [],
            "\n".join(local),
        )
        check(
            "the retention sweep is a schedule on the maintenance queue",
            [d.name for d in _maintenance_queue.declared] == [SWEEP_JOB_NAME],
            repr(_maintenance_queue.declared),
        )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
