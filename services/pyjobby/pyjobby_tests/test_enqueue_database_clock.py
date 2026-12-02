"""An instant the database compares against its own now() is computed BY the
database.

What was wrong: an enqueue that named no ``run_at`` wrote the APPLICATION's
clock (``utc_now()``), and ``run_in_seconds`` was that clock plus the
deferral, while every claim (``jorb_claim``), the scheduler and the sweeps
judge ``run_at <= now()`` on the DATABASE's clock. An app host whose clock was
skewed from the database's wrote work into the database's future (never
claimed until the database caught up) or past (claimed early, ahead of a
deferral); a test that moved the platform's clock forward
(``testkit.clock.shifted_wall_clock``) parked every job it enqueued in the
database's future -- the HyperPager failover drill's message deliveries,
enqueued 77 minutes ahead, were never claimed by the real-clock workers. The
debounce wrote its period and its cap on the same app clock, and the
scheduler's execution log stamped ``fired_at`` with it beside ticks and a
retention sweep on the database's.

What the fix is: the enqueue statements (one generator,
``client._ENQUEUE_COLUMNS`` with ``on_db_clock``) write an omitted ``run_at`` as
the database's ``now()``, ``run_in_seconds`` as ``now()`` plus that interval,
and an explicit ``run_at`` as given; the debounce writes its period and cap as
deferrals the statements measure from ``now()``; the scheduler stamps
``fired_at`` with ``now()``.

Each test moves the platform's clock far forward or far back and proves the
written instant sits on the database's clock: bracketed by ``SELECT now()``
read just before and just after, and claimable at once by the worker's own
claim statement -- which never read the moved clock.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock

from pyjobby_tests.utils.claims import claim_once

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"

#: How far the platform's clock is moved: far enough that an instant written
#: on it could never be mistaken for one on the database's clock.
SHIFT = timedelta(days=30)

#: A deferral long enough that no test outlives it.
HOUR = 3600.0


@contextmanager
def moved(direction: str) -> Iterator[ShiftedClock]:
    """The platform's clock moved SHIFT forward or back for the block."""
    with shifted_wall_clock() as clock:
        if direction == "forward":
            clock.advance(SHIFT)
        else:
            clock.step_back(SHIFT)
        yield clock


async def db_now(database: Database) -> datetime:
    return await database.query_val("SELECT now()")


async def run_at_of(database: Database, job_id: int) -> datetime:
    return await database.query_val("SELECT run_at FROM jorb WHERE id = $1", job_id)


DIRECTIONS = pytest.mark.parametrize("direction", ["forward", "back"])


@DIRECTIONS
async def test_an_enqueue_without_run_at_is_due_at_once(
    db_pool, unique_queue, direction
):
    client = JobClient(db_pool)
    with moved(direction):
        before = await db_now(db_pool)
        job_id = await client.enqueue(OK, queue=unique_queue)
        after = await db_now(db_pool)
        written = await run_at_of(db_pool, job_id)
        claimed = await claim_once(db_pool, unique_queue)
    assert before <= written <= after, (written, before, after)
    assert claimed is not None and claimed["id"] == job_id


@DIRECTIONS
async def test_run_in_seconds_is_measured_from_the_database_clock(
    db_pool, unique_queue, direction
):
    client = JobClient(db_pool)
    with moved(direction):
        before = await db_now(db_pool)
        job_id = await client.enqueue(OK, queue=unique_queue, run_in_seconds=HOUR)
        after = await db_now(db_pool)
        written = await run_at_of(db_pool, job_id)
        claimed = await claim_once(db_pool, unique_queue)
    deferral = timedelta(seconds=HOUR)
    assert before + deferral <= written <= after + deferral, (written, before)
    assert claimed is None, "a job deferred an hour was claimed at once"


async def test_an_explicit_run_at_is_written_as_given(db_pool, unique_queue):
    """An absolute instant the caller chose is not re-measured."""
    client = JobClient(db_pool)
    chosen = datetime(2031, 5, 4, 3, 2, 1, tzinfo=UTC)
    with moved("forward"):
        job_id = await client.enqueue(OK, queue=unique_queue, run_at=chosen)
    assert await run_at_of(db_pool, job_id) == chosen


@DIRECTIONS
async def test_a_tagged_and_an_identified_enqueue_are_due_at_once(
    db_pool, unique_queue, direction
):
    """ENQUEUE_TAGGED_SQL and ENQUEUE_IDENTIFIED_SQL carry the same rule:
    their VALUES are spelled from the one generator."""
    client = JobClient(db_pool)
    with moved(direction):
        before = await db_now(db_pool)
        tagged = await client.enqueue(OK, queue=unique_queue, tags={"k": "v"})
        identified = await client.enqueue(
            OK, queue=unique_queue, idempotency_key=f"{unique_queue}:once"
        )
        after = await db_now(db_pool)
        written = [await run_at_of(db_pool, i) for i in (tagged, identified)]
        first = await claim_once(db_pool, unique_queue)
        second = await claim_once(db_pool, unique_queue)
    assert all(before <= w <= after for w in written), (written, before, after)
    assert {first["id"], second["id"]} == {tagged, identified}


@DIRECTIONS
async def test_a_batch_is_written_on_the_database_clock(
    db_pool, unique_queue, direction
):
    """ENQUEUE_BATCH_SQL: a row with no run_at is due at once, a row with
    run_in_seconds is that long after the database's now()."""
    client = JobClient(db_pool)
    with moved(direction):
        before = await db_now(db_pool)
        now_id, later_id = await client.enqueue_batch(
            [
                (OK, {}),
                (OK, {}, {"run_in_seconds": HOUR}),
            ],
            queue=unique_queue,
        )
        after = await db_now(db_pool)
        due = await run_at_of(db_pool, now_id)
        later = await run_at_of(db_pool, later_id)
        claimed = await claim_once(db_pool, unique_queue)
        again = await claim_once(db_pool, unique_queue)
    deferral = timedelta(seconds=HOUR)
    assert before <= due <= after, (due, before, after)
    assert before + deferral <= later <= after + deferral, (later, before)
    assert claimed is not None and claimed["id"] == now_id
    assert again is None


@DIRECTIONS
async def test_an_owned_enqueue_is_written_on_the_database_clock(
    db_pool, unique_queue, direction
):
    """ENQUEUE_OWNED_BATCH_SQL, the owned statement, carries it too."""
    client = JobClient(db_pool)
    with moved(direction):
        before = await db_now(db_pool)
        job_id = await client.enqueue(OK, queue=unique_queue, owner="hal")
        after = await db_now(db_pool)
        written = await run_at_of(db_pool, job_id)
        claimed = await claim_once(db_pool, unique_queue)
    assert before <= written <= after, (written, before, after)
    assert claimed is not None and claimed["id"] == job_id


@DIRECTIONS
async def test_a_debounce_parks_and_caps_on_the_database_clock(
    db_pool, unique_queue, direction
):
    """The insert writes run_at as now() + the period and the cap as now() +
    cap; a bounce moves run_at to its own now() + period, clamped to the cap
    -- all on the database's clock."""
    client = JobClient(db_pool)
    key = f"{unique_queue}:doc"
    with moved(direction):
        before = await db_now(db_pool)
        job_id, created = await client.debounce(
            OK, key=key, period_seconds=60.0, cap_seconds=HOUR, queue=unique_queue
        )
        after = await db_now(db_pool)
        parked = await db_pool.query_one(
            "SELECT run_at, debounce_deadline_at FROM jorb WHERE id = $1", job_id
        )
        bounced_before = await db_now(db_pool)
        same, joined = await client.debounce(
            OK, key=key, period_seconds=120.0, cap_seconds=HOUR, queue=unique_queue
        )
        bounced_after = await db_now(db_pool)
        bounced = await run_at_of(db_pool, job_id)
    assert created and not joined and same == job_id
    period = timedelta(seconds=60)
    cap = timedelta(seconds=HOUR)
    assert before + period <= parked["run_at"] <= after + period, parked
    assert before + cap <= parked["debounce_deadline_at"] <= after + cap, parked
    rebounce = timedelta(seconds=120)
    assert bounced_before + rebounce <= bounced <= bounced_after + rebounce


@DIRECTIONS
async def test_a_scheduled_fire_is_logged_and_claimable_on_the_database_clock(
    db_pool, unique_queue, direction
):
    """The scheduler's enqueue writes the tick it fired (an instant on the
    database's clock), and its execution log stamps fired_at with the
    database's now(), the clock the retention sweep judges it on."""
    schedule_id: int = await db_pool.query_val(
        """
        INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
        VALUES ($1, $2, '* * * * *', $3, now() - interval '5 minutes')
        RETURNING id
        """,
        f"{unique_queue}-tick",
        OK,
        unique_queue,
    )
    with moved(direction):
        before = await db_now(db_pool)
        fired = await Scheduler(db_pool).fire_schedule(schedule_id)
        after = await db_now(db_pool)
        logged = await db_pool.query_one(
            "SELECT fired_at FROM jorb_schedule_log WHERE schedule_id = $1",
            schedule_id,
        )
        claimed = await claim_once(db_pool, unique_queue)
    assert fired
    assert before <= logged["fired_at"] <= after, (logged, before, after)
    assert claimed is not None and claimed["schedule_id"] == schedule_id
