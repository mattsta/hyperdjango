"""One housekeeping thread per database per process, however many fleets.

Every embedded fleet (an ``EmbeddedWorkers``, every ``JobQueue``) used to run
its own scheduler and monitor on a thread and pool of its own, though both
work over the whole jorb tables: four queues on one database ran four of
each. Each started fleet now takes a lease on its database's ONE
housekeeping (``hyperdjango.jobs.housekeeping``): the shortest interval asked
wins, the highest priority ceiling is what a firing is checked against,
distinct monitor policies each still get their cycle, a lease joining or
leaving changes the plan at once, and the last release stops the thread.

A fleet started inside ``hyperdjango.provisioning`` (``hyper setup``'s seed)
takes no lease: its workers run, the deployment's scheduler and monitor stay
the serving processes'.

Its readiness is a recent SUCCESSFUL pass, not a live thread: a thread
retrying an unreachable database forever, or failing every pass, fires no
schedule and recovers no job, and reads not ready once its passes are stale.
"""

from __future__ import annotations

import asyncio
import time

from hyperdjango import telemetry
from hyperdjango.jobs.config import WorkerSettings
from hyperdjango.jobs.embed import EmbeddedWorkers
from hyperdjango.jobs.housekeeping import (
    SCHEDULER_PASS,
    Housekeeping,
    HousekeepingDemand,
    acquire_housekeeping,
    running_housekeeping,
    stale_after,
)
from hyperdjango.jobs.metrics import (
    HOUSEKEEPING_FAILED_CONNECT,
    HOUSEKEEPING_PASS_FAILURES,
)
from hyperdjango.jobs.monitor import MonitorPolicy
from hyperdjango.provisioning import provisioning

from .conftest import wait_for_job_state

OK = "pyjobby_tests.dxe_jobs.OkJob"
#: The policy a fleet sweeps with unless a test says otherwise.
DEFAULT_POLICY = MonitorPolicy()
#: A database nobody answers at: its housekeeping keeps retrying the open.
UNREACHABLE = "postgresql://127.0.0.1:1/no_such_database"


def _fleet(
    url: str,
    queue: str,
    *,
    scheduler_interval_seconds: float | None = 5.0,
    monitor: MonitorPolicy | None = DEFAULT_POLICY,
    monitor_interval_seconds: float = 10.0,
    priority_ceiling: int | None = None,
) -> EmbeddedWorkers:
    return EmbeddedWorkers(
        WorkerSettings(
            queue=(queue,),
            workers=1,
            jobs=("pyjobby_tests",),
            poll_interval_seconds=0.2,
            priority_ceiling=priority_ceiling,
        ),
        database_url=url,
        scheduler_interval_seconds=scheduler_interval_seconds,
        monitor=monitor,
        monitor_interval_seconds=monitor_interval_seconds,
    )


async def _stop_all(fleets: list[EmbeddedWorkers]) -> None:
    for fleet in fleets:
        await asyncio.to_thread(fleet.stop, 10)


async def test_four_fleets_on_one_database_share_one_thread(
    installed_schema, unique_queue
):
    retention = MonitorPolicy(retention_days=7.0)
    fleets = [
        _fleet(installed_schema, f"{unique_queue}_a", scheduler_interval_seconds=30.0),
        _fleet(
            installed_schema,
            f"{unique_queue}_b",
            scheduler_interval_seconds=2.0,
            monitor_interval_seconds=20.0,
            priority_ceiling=5000,
        ),
        _fleet(installed_schema, f"{unique_queue}_c", monitor_interval_seconds=3.0),
        _fleet(
            installed_schema,
            f"{unique_queue}_d",
            scheduler_interval_seconds=None,
            monitor=retention,
        ),
    ]
    try:
        for fleet in fleets:
            fleet.start()
        shared = running_housekeeping()
        assert list(shared) == [installed_schema], "one per database"
        housekeeping = shared[installed_schema]
        assert housekeeping.is_running()
        assert all(f.is_running() for f in fleets)

        plan = housekeeping.plan()
        assert plan.scheduler_interval_seconds == 2.0, "the shortest scheduler interval"
        assert plan.monitor_interval_seconds == 3.0, "the shortest monitor interval"
        assert plan.priority_ceiling == 5000, "the highest ceiling any fleet claims"
        assert plan.policies == (MonitorPolicy(), retention), (
            "each distinct policy once"
        )

        # the shortest leaves: the plan follows at once, the thread stays
        await asyncio.to_thread(fleets[1].stop, 10)
        plan = housekeeping.plan()
        assert plan.scheduler_interval_seconds == 5.0 and plan.priority_ceiling == 1000
        assert running_housekeeping()[installed_schema] is housekeeping
        assert housekeeping.is_running()
        assert fleets[0].housekeeping_is_running()
    finally:
        await _stop_all(fleets)
    # the last release stopped it
    assert running_housekeeping() == {}
    assert not housekeeping.is_running()


async def test_two_databases_keep_two_threads(installed_schema, unique_queue):
    other = UNREACHABLE
    demand = HousekeepingDemand(
        scheduler_interval_seconds=5.0,
        priority_ceiling=1000,
        monitor=None,
        monitor_interval_seconds=10.0,
        name=unique_queue,
    )
    first = acquire_housekeeping(installed_schema, demand)
    second = acquire_housekeeping(other, demand)
    assert first is not None and second is not None
    try:
        assert set(running_housekeeping()) == {installed_schema, other}
        assert first.housekeeping is not second.housekeeping
    finally:
        await asyncio.to_thread(first.release, 10)
        await asyncio.to_thread(second.release, 10)
    assert running_housekeeping() == {}


async def test_a_lease_asking_for_nothing_takes_none(installed_schema, unique_queue):
    nothing = HousekeepingDemand(
        scheduler_interval_seconds=None,
        priority_ceiling=1000,
        monitor=None,
        monitor_interval_seconds=10.0,
        name=unique_queue,
    )
    assert acquire_housekeeping(installed_schema, nothing) is None
    assert running_housekeeping() == {}


async def test_a_fleet_started_while_provisioning_runs_workers_and_no_housekeeping(
    client, installed_schema, unique_queue
):
    """``hyper setup`` runs a seed under ``provisioning()``: a fleet its
    lifespan starts drains what the seed enqueues, but takes no lease -- no
    scheduler fires the deployment's due schedules and no monitor sweeps in a
    setup run (what a seed run wrote depended on the minute it ran) -- and
    runs no idle job (one ran whenever a seed's boot outlived its interval:
    marketplace's price-move fold wrote its watermark on a slow host only).
    The same fleet started outside it takes its lease and runs its idle job."""
    ran: list[str] = []

    async def fold() -> None:
        ran.append("fold")

    fleet = _fleet(installed_schema, unique_queue)
    fleet.on_idle("test.fold", fold, every_seconds=0.1)
    try:
        with provisioning():
            fleet.start()
        assert fleet.workers_are_running() and fleet.is_running()
        assert running_housekeeping() == {}, "no housekeeping while provisioning"
        assert not fleet.housekeeping_is_running()
        assert fleet.idle_job_names() == (), "no idle job while provisioning"
        job_id = await client.enqueue(OK, queue=unique_queue)
        await wait_for_job_state(client.db, job_id, ("finished",), timeout=30)
    finally:
        await _stop_all([fleet])
    assert ran == [], "the idle job never ran in the provisioning fleet"
    try:
        fleet.start()
        assert list(running_housekeeping()) == [installed_schema]
        assert fleet.idle_job_names() == ("test.fold",)
        await _until(lambda: "fold" in ran, "the idle job ran outside provisioning")
    finally:
        await _stop_all([fleet])
    assert running_housekeeping() == {}


async def test_a_joining_fleets_monitor_runs_on_the_thread_already_there(
    client, installed_schema, unique_queue
):
    """The first fleet asks for no monitor; a job a dead worker holds stays
    held. A second fleet on the same database asks for one: the SAME thread
    runs it at once -- the dead worker's job is recovered and runs."""
    first = _fleet(installed_schema, f"{unique_queue}_first", monitor=None)
    second = _fleet(installed_schema, unique_queue, monitor_interval_seconds=0.2)
    fleets = [first, second]
    try:
        first.start()
        housekeeping = running_housekeeping()[installed_schema]
        assert housekeeping.plan().policies == (), "nothing sweeps yet"

        job_id = await client.enqueue(OK, queue=unique_queue)
        dead = await client.db.query_val(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('gone', 1, $1, now() - interval '1 hour') RETURNING id""",
            unique_queue,
        )
        await client.db.execute(
            """UPDATE jorb SET state = 'running', worker_id = $2,
                      claimed_at = now()
                WHERE id = $1""",
            job_id,
            dead,
        )

        second.start()
        assert running_housekeeping()[installed_schema] is housekeeping
        assert housekeeping.plan().policies == (MonitorPolicy(),)
        await wait_for_job_state(client.db, job_id, ("finished",), timeout=30)
    finally:
        await _stop_all(fleets)
    assert running_housekeeping() == {}


async def test_a_release_is_idempotent_and_a_restart_gets_a_new_thread(
    installed_schema, unique_queue
):
    fleet = _fleet(installed_schema, unique_queue)
    fleet.start()
    first = running_housekeeping()[installed_schema]
    await asyncio.to_thread(fleet.stop, 10)
    await asyncio.to_thread(fleet.stop, 10)  # a second stop: a no-op
    assert running_housekeeping() == {}
    deadline = time.monotonic() + 15
    while first.is_running() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not first.is_running()

    fleet.start()
    try:
        again = running_housekeeping()[installed_schema]
        assert again is not first and again.is_running()
    finally:
        await asyncio.to_thread(fleet.stop, 10)


#: How often the readiness tests' scheduler pass runs.
FAST_PASS = 0.05


def _scheduler_only(name: str) -> HousekeepingDemand:
    return HousekeepingDemand(
        scheduler_interval_seconds=FAST_PASS,
        priority_ceiling=1000,
        monitor=None,
        monitor_interval_seconds=10.0,
        name=name,
    )


def _backdate(housekeeping: Housekeeping) -> None:
    """The scheduler pass last succeeded longer ago than readiness allows."""
    with housekeeping._lock:
        housekeeping._last_ok[SCHEDULER_PASS] = (
            time.monotonic() - stale_after(FAST_PASS) - 1.0
        )


async def _until(predicate, what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} within {timeout}s")
        await asyncio.sleep(0.05)


async def test_a_thread_whose_database_never_answers_is_not_ready(unique_queue):
    """Alive, retrying the open forever, firing nothing: readiness once read
    only thread.is_alive(), so this was a green probe over a queue whose
    schedules had stopped. Each failed open is counted too."""
    was_enabled = telemetry.is_enabled()
    telemetry.enable()
    before = HOUSEKEEPING_PASS_FAILURES.value(HOUSEKEEPING_FAILED_CONNECT) or 0
    lease = acquire_housekeeping(UNREACHABLE, _scheduler_only(unique_queue))
    assert lease is not None
    housekeeping = lease.housekeeping
    try:
        assert housekeeping.is_running(), "just started: nothing is stale yet"
        await _until(
            lambda: (
                (HOUSEKEEPING_PASS_FAILURES.value(HOUSEKEEPING_FAILED_CONNECT) or 0)
                > before
            ),
            "a failed open counted",
        )
        _backdate(housekeeping)
        assert housekeeping._thread is not None and housekeeping._thread.is_alive()
        assert not housekeeping.is_running()
        assert not lease.is_running()
    finally:
        await asyncio.to_thread(lease.release, 10)
        if not was_enabled:
            telemetry.disable()


async def test_a_successful_pass_makes_it_ready_again(installed_schema, unique_queue):
    lease = acquire_housekeeping(installed_schema, _scheduler_only(unique_queue))
    assert lease is not None
    housekeeping = lease.housekeeping
    try:
        _backdate(housekeeping)
        await _until(housekeeping.is_running, "the next scheduler pass succeeded")
    finally:
        await asyncio.to_thread(lease.release, 10)
