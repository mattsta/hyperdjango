"""Interval schedules: any positive seconds, fired once per tick across schedulers.

What was lost. The engine's schedules were cron-only at minute grain, so the
fleet-once schedules the platform's retired per-process scheduler (with its
claimed ticks) used to fire -- every 0.5 s, every 90 s, every 7 h, every two
days -- had nowhere to go: ``every_seconds=`` had to divide an hour or a day, under a
minute was refused, and the services that swept on a fast demo cadence lost
it.

What the engine does now. ``jorb_schedule`` carries one of two timings
(``jorb_schedule_one_timing``): a cron expression, or ``every_seconds``
with an ``anchor`` -- ticks ``anchor + k * interval``, computed from the row,
so every process names the same instants and the scheduler's row lock (and
its per-tick pending key) fires each one once. A scheduler pass wakes for
the earliest next tick when it is sooner than its poll interval, so a
one-second schedule fires every second on a pass interval of a minute.

What this proves, against the database:

* uneven intervals (90 s, 7 h, two days, sub-second) tick on the anchor's
  grid: the next tick and the missed window agree with a walk of the grid,
  and two readings of the same row are the same timing;
* ``create_schedule`` writes a first ``next_run_at`` on that grid, after the
  database clock; a cron row switched to an interval (and back) by
  ``update_schedule`` keeps exactly one timing;
* the CHECK refuses a row with both timings, neither, an interval with no
  anchor, and a non-positive interval -- each by its constraint's name -- and
  the admin verb refuses the same by name before writing;
* two schedulers on two threads (each its own loop and pool), poll interval
  thirty seconds, fire a one-second schedule once per tick: one job per tick,
  every tick on the grid, no duplicate ever reached the pending key, and the
  successes the two counted are exactly the jobs;
* an embedded queue whose housekeeping pass runs every sixty seconds fires a
  one-second schedule on its ticks: four ticks fired whose instants span less
  than one pass interval, which a pass-per-interval scheduler cannot do;
* a schedule's tenant is carried into the job it fires, and the job runs in
  it;
* after a pause, ``backfill_limit`` fires the due tick and the newest N missed
  ticks, records the older ones as ONE summary skip whose count is the ticks
  between, and moves next_run_at to the first tick after the database clock.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.db import IntegrityError
from hyperdjango.jobs import Job
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.schedule_spec import ScheduleSpec
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.jobs.timing import EPOCH_ANCHOR, ScheduleTiming
from hyperdjango.tenantref import TenantKind, TenantRef, get_tenant
from hyperdjango.testkit import await_event
from hyperdjango.threadstart import platform_thread

HERE = "pyjobby_tests.test_interval_schedules"
SECOND = timedelta(seconds=1)


class Beat(Job):
    def task(self, label: str = "") -> str:
        return f"beat {label}"


class WhoAmI(Job):
    def task(self) -> int | None:
        tenant = get_tenant()
        return None if tenant is None else tenant.tenant_id


def _on_grid(moment: datetime, anchor: datetime, step: timedelta) -> bool:
    return (moment - anchor) % step == timedelta(0)


# ── tick geometry ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "seconds", [0.25, 1.0, 90.0, 7 * 3600.0, 2 * 86400.0, 7 * 3600.0 + 0.5]
)
@pytest.mark.parametrize(
    "anchor", [EPOCH_ANCHOR, datetime(2026, 3, 8, 2, 30, 15, 250000, tzinfo=UTC)]
)
def test_uneven_ticks_are_the_anchors_grid(seconds, anchor):
    timing = ScheduleTiming.from_every(seconds, anchor)
    step = timedelta(seconds=seconds)
    after = datetime(2026, 11, 6, 13, 37, 11, 123456, tzinfo=UTC)
    tick = timing.next_after(after)
    assert tick > after and tick - step <= after
    assert _on_grid(tick, anchor, step)
    assert timing.next_after(tick) == tick + step, "strictly after a tick"

    # The missed window, against a walk of the grid.
    until = tick + 9 * step + step / 2
    walked = [tick + i * step for i in range(10)]
    missed = timing.missed(after=after, until=until, keep=3)
    assert missed.kept == tuple(walked[-3:])
    assert missed.dropped == 7
    assert missed.dropped_window == (walked[0], walked[6])
    nothing = timing.missed(after=after, until=after, keep=3)
    assert nothing.kept == () and nothing.dropped == 0


def test_every_process_reads_the_same_timing_from_the_row():
    anchor = datetime(2026, 1, 1, 2, tzinfo=UTC)
    one = ScheduleTiming.of(None, "UTC", 25200.0, anchor)
    two = ScheduleTiming.of(None, "UTC", 25200.0, anchor.astimezone())
    assert one == two
    after = datetime(2026, 11, 6, tzinfo=UTC)
    assert one.next_after(after) == two.next_after(after)


def test_a_timing_that_is_neither_or_both_is_refused_by_name():
    with pytest.raises(ValueError, match="cron expression or an interval"):
        ScheduleTiming.of(None, "UTC", None, None)
    with pytest.raises(ValueError, match="not both"):
        ScheduleTiming.of("* * * * *", "UTC", 60.0, EPOCH_ANCHOR)
    with pytest.raises(ValueError, match="anchor"):
        ScheduleTiming.of(None, "UTC", 60.0, None)


# ── the row ───────────────────────────────────────────────────────────────


async def test_create_writes_a_first_tick_on_the_grid(database, unique_queue):
    api = AdminAPI(database)
    anchor = datetime(2026, 1, 1, 2, tzinfo=UTC)
    row = await api.create_schedule(
        ScheduleSpec(
            name=f"{unique_queue}:7h",
            job_name=f"{HERE}.Beat",
            queue=unique_queue,
            every_seconds=7 * 3600,
            anchor=anchor,
        ),
        created_by=SYSTEM_ACTOR,
    )
    now = await database.query_val("SELECT now()")
    step = timedelta(hours=7)
    assert row["cron"] is None and row["every_seconds"] == 7 * 3600
    assert row["anchor"] == anchor
    assert row["next_run_at"] > now >= row["next_run_at"] - step
    assert _on_grid(row["next_run_at"], anchor, step)

    # an operator moves it to a cron, and back to an uneven interval
    moved = await api.update_schedule(row["name"], cron="0 3 * * *")
    assert moved["every_seconds"] is None and moved["anchor"] is None
    back = await api.update_schedule(row["name"], every_seconds=90)
    assert back["cron"] is None and back["anchor"] == EPOCH_ANCHOR
    assert _on_grid(back["next_run_at"], EPOCH_ANCHOR, timedelta(seconds=90))


async def test_the_spec_refuses_a_timing_by_name(database, unique_queue):
    """A schedule's timing is refused where it is declared (ScheduleSpec),
    before any surface reaches the create verb: neither or both forms, a
    non-positive interval, an anchor on a cron schedule."""
    common = {"job_name": f"{HERE}.Beat", "queue": unique_queue}
    with pytest.raises(ValueError, match="exactly one"):
        ScheduleSpec(name=f"{unique_queue}:none", **common)
    with pytest.raises(ValueError, match="exactly one"):
        ScheduleSpec(
            name=f"{unique_queue}:both",
            cron="* * * * *",
            every_seconds=60,
            **common,
        )
    with pytest.raises(ValueError, match="positive"):
        ScheduleSpec(name=f"{unique_queue}:zero", every_seconds=0, **common)
    with pytest.raises(ValueError, match="cron has none"):
        ScheduleSpec(
            name=f"{unique_queue}:anchored-cron",
            cron="* * * * *",
            anchor=EPOCH_ANCHOR,
            **common,
        )
    count = await database.query_val("SELECT count(*) FROM jorb_schedule")
    assert count == 0, "nothing refused was written"


@pytest.mark.parametrize(
    ("columns", "constraint"),
    [
        ("'* * * * *', 60, now()", "jorb_schedule_one_timing"),
        ("NULL, NULL, NULL", "jorb_schedule_one_timing"),
        ("NULL, 60, NULL", "jorb_schedule_one_timing"),
        ("'* * * * *', NULL, now()", "jorb_schedule_one_timing"),
        ("NULL, 0, now()", "jorb_schedule_every_positive"),
        ("NULL, -1, now()", "jorb_schedule_every_positive"),
    ],
)
async def test_the_check_holds_exactly_one_timing(database, columns, constraint):
    with pytest.raises(IntegrityError) as refused:
        await database.execute(
            "INSERT INTO jorb_schedule "
            "(name, job_name, cron, every_seconds, anchor, next_run_at) "
            f"VALUES ('raw', 'x.Y', {columns}, now())"
        )
    assert refused.value.constraint_name == constraint


# ── firing ────────────────────────────────────────────────────────────────


async def _jobs(database, schedule_id: int) -> list[dict]:
    return await database.query(
        "SELECT id, scheduled_at, tenant_kind, tenant_id FROM jorb "
        "WHERE schedule_id = $1 ORDER BY scheduled_at",
        schedule_id,
    )


async def _wait_for_jobs(database, schedule_id: int, count: int, budget: float):
    """The schedule's jobs once it has fired ``count`` of them -- a condition
    read from PostgreSQL; ``budget`` only bounds a failure."""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        jobs = await _jobs(database, schedule_id)
        if len(jobs) >= count:
            return jobs
        await asyncio.sleep(0.05)
    jobs = await _jobs(database, schedule_id)
    raise AssertionError(f"{len(jobs)} of {count} ticks fired within {budget}s")


def _scheduler_thread(
    url: str, stop: threading.Event, successes: list[int], started: threading.Event
) -> None:
    """One more scheduler -- a loop, a pool and a Scheduler of its own,
    as a second process has -- polling every thirty seconds: whatever it
    fires sooner, it fires on the early wake for the next tick."""

    async def run() -> None:
        db = await pjdb.open_database(url, min_size=1, max_size=2)
        worker = Scheduler(db, scheduler_interval_seconds=30)
        loop_task = asyncio.create_task(worker.run())
        started.set()
        try:
            await asyncio.to_thread(stop.wait)
        finally:
            worker.stop()
            await loop_task
            await db.disconnect()
        successes.append(worker.fired_total)

    asyncio.run(run())


async def test_two_schedulers_fire_a_one_second_interval_once_per_tick(
    database, installed_schema, unique_queue
):
    api = AdminAPI(database)
    row = await api.create_schedule(
        ScheduleSpec(
            name=f"{unique_queue}:1s",
            job_name=f"{HERE}.Beat",
            queue=unique_queue,
            every_seconds=1,
            max_active_runs=1000,
            backpressure_threshold=None,
        ),
        created_by=SYSTEM_ACTOR,
    )
    schedule_id = int(row["id"])
    stop = threading.Event()
    successes: list[int] = []
    starts = [threading.Event(), threading.Event()]

    def scheduler_of(started: threading.Event) -> Callable[[], None]:
        def run() -> None:
            _scheduler_thread(installed_schema, stop, successes, started)

        return run

    threads = [
        platform_thread(scheduler_of(started), name=f"scheduler-{i}")
        for i, started in enumerate(starts)
    ]
    for thread in threads:
        thread.start()
    try:
        for started, thread in zip(starts, threads, strict=True):
            await asyncio.to_thread(
                await_event, started, "a scheduler thread started", producer=thread
            )
        await _wait_for_jobs(database, schedule_id, 4, budget=60)
    finally:
        stop.set()
        for thread in threads:
            await asyncio.to_thread(thread.join, 30)
    jobs = await _jobs(database, schedule_id)
    ticks = [job["scheduled_at"] for job in jobs]
    assert len(ticks) == len(set(ticks)), f"a tick fired twice: {ticks}"
    assert all(_on_grid(t, EPOCH_ANCHOR, SECOND) for t in ticks), ticks
    assert len(successes) == 2, "both schedulers ran until told to stop"
    assert sum(successes) == len(jobs), (successes, len(jobs))
    duplicates = await database.query_val(
        "SELECT count(*) FROM jorb_schedule_log "
        "WHERE schedule_id = $1 AND skip_reason = 'duplicate'",
        schedule_id,
    )
    assert duplicates == 0, "the row lock alone kept each tick to one firing"


async def test_the_housekeeping_thread_fires_a_sub_minute_schedule_on_its_ticks(
    database, installed_schema, unique_queue
):
    pass_interval = 60.0
    queue = JobQueue(
        database,
        name=unique_queue,
        workers=1,
        poll_interval_seconds=0.1,
        scheduler_interval_seconds=pass_interval,
    )
    name = queue.schedule(Beat, every_seconds=1, max_active_runs=50)
    await queue.sync_schedules()
    schedule_id = int(
        await database.query_val("SELECT id FROM jorb_schedule WHERE name = $1", name)
    )
    queue.start()
    try:
        jobs = await _wait_for_jobs(database, schedule_id, 4, budget=90)
    finally:
        await asyncio.to_thread(queue.stop, 15)
    ticks = sorted({job["scheduled_at"] for job in jobs})
    assert len(ticks) == len(jobs), "each tick fired once"
    assert all(_on_grid(t, EPOCH_ANCHOR, SECOND) for t in ticks), ticks
    # Ticks are instants of the schedule, not measurements: four of them a
    # pass-per-interval scheduler fires at least an interval apart, so four
    # inside one interval are four early wakes.
    assert ticks[3] - ticks[0] < timedelta(seconds=pass_interval), ticks


async def test_a_tick_due_since_the_pass_judged_is_woken_for_at_once(
    database, unique_queue
):
    """The next tick is measured after the instant the pass judged what was
    due, not after the read's own clock. A tick that came due between the
    two was neither due to the pass nor "ahead" of now(), so the loop slept
    a whole pass interval past it (the housekeeping thread's first tick of a
    one-second schedule fired a minute late). A row already due when the
    pass judged is still left out (retried at the interval, never spun on)."""
    api = AdminAPI(database)
    row = await api.create_schedule(
        ScheduleSpec(
            name=f"{unique_queue}:judged",
            job_name=f"{HERE}.Beat",
            queue=unique_queue,
            every_seconds=3600,
        ),
        created_by=SYSTEM_ACTOR,
    )
    schedule_id = int(row["id"])
    # Only this row is enabled, so the earliest tick is its own.
    await database.execute(
        "UPDATE jorb_schedule SET enabled = false WHERE id <> $1", schedule_id
    )
    due = await database.query_val(
        "UPDATE jorb_schedule SET next_run_at = now() - interval '1 second' "
        "WHERE id = $1 RETURNING next_run_at",
        schedule_id,
    )
    scheduler = Scheduler(database)

    scheduler.due_judged_at = due - SECOND
    assert await scheduler.seconds_to_next_tick() == 0.0, "came due since: now"

    scheduler.due_judged_at = due
    assert await scheduler.seconds_to_next_tick() is None, "due when judged: left out"

    await scheduler.fire_due()
    assert scheduler.due_judged_at is not None and scheduler.due_judged_at >= due
    after = await scheduler.seconds_to_next_tick()
    assert after is not None and 0 < after <= 3600, "fired: the next tick is ahead"


async def test_a_schedules_tenant_is_the_fired_jobs(database, unique_queue):
    tenant = TenantRef(41, (7,), TenantKind.ORGANIZATION, "acme")
    queue = JobQueue(
        database,
        name=unique_queue,
        workers=1,
        poll_interval_seconds=0.1,
        scheduler_interval_seconds=None,
    )
    name = queue.schedule(WhoAmI, every_seconds=3600, tenant=tenant)
    await queue.sync_schedules()
    row = await database.query_one("SELECT * FROM jorb_schedule WHERE name = $1", name)
    assert (row["tenant_kind"], row["tenant_id"]) == ("org", 41)
    assert list(row["tenant_hierarchy"]) == [7] and row["tenant_slug"] == "acme"
    queue.start()
    try:
        job_id = await queue.fire_schedule(name)
        job = await database.query_one(
            "SELECT tenant_kind, tenant_id, tenant_slug FROM jorb WHERE id = $1",
            job_id,
        )
        assert (job["tenant_kind"], job["tenant_id"], job["tenant_slug"]) == (
            "org",
            41,
            "acme",
        )
        assert await queue.client.wait_for_result(job_id, timeout=30) == 41, (
            "the job ran inside the schedule's tenant"
        )
    finally:
        await asyncio.to_thread(queue.stop, 15)


async def test_backfill_limit_after_a_pause(database, unique_queue):
    api = AdminAPI(database)
    row = await api.create_schedule(
        ScheduleSpec(
            name=f"{unique_queue}:paused",
            job_name=f"{HERE}.Beat",
            queue=unique_queue,
            every_seconds=1,
            backfill_limit=2,
            max_active_runs=10,
            backpressure_threshold=None,
        ),
        created_by=SYSTEM_ACTOR,
    )
    schedule_id = int(row["id"])
    # Paused, and its ticks went by: next_run_at is still the tick it was due
    # for twelve seconds ago (on the grid) when it is enabled again.
    await api.disable_schedule(f"{unique_queue}:paused")
    due = await database.query_val(
        "UPDATE jorb_schedule SET next_run_at = next_run_at - interval '12 seconds' "
        "WHERE id = $1 RETURNING next_run_at",
        schedule_id,
    )
    await api.enable_schedule(f"{unique_queue}:paused")

    await Scheduler(database).fire_due()

    jobs = await _jobs(database, schedule_id)
    ticks = [job["scheduled_at"] for job in jobs]
    assert len(ticks) == 3, f"the due tick and the two newest missed: {ticks}"
    assert ticks[0] == due
    newest = ticks[2]
    assert ticks[1] == newest - SECOND, "the two kept are the newest, adjacent"
    summary = await database.query_one(
        "SELECT * FROM jorb_schedule_log "
        "WHERE schedule_id = $1 AND skip_reason = 'backfill_limit'",
        schedule_id,
    )
    between = round((newest - due) / SECOND) - 2
    assert summary["error_message"].startswith(f"{between} older missed tick(s)"), (
        summary["error_message"]
    )
    assert summary["scheduled_at"] == due + SECOND, "the oldest dropped tick"
    after = await database.query_val(
        "SELECT next_run_at FROM jorb_schedule WHERE id = $1", schedule_id
    )
    assert after == newest + SECOND, "on to the first tick after the database clock"
