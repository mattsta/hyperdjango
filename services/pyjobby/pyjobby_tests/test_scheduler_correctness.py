"""Regression tests for recurring-scheduler correctness.

Each test here pins a property the scheduler got wrong: an execution-log
timestamp that was off by the database server's UTC offset, a schedule whose
cron expression cannot be evaluated wedging the poll loop forever, and a
stop() that only took effect a whole poll interval later.

`TestBoundedBackfill` is the one section that is not about a past defect: it
pins the bound on `backfill_limit`, which exists so that catching up after an
outage can never become the defect -- an unbounded backfill floods a recovering
queue and records nothing about it.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as stdlib_datetime
import time
import uuid
from datetime import UTC, datetime, timedelta

import hyperdjango.jobs.cron as cron_module
import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.database import Database
from hyperdjango.db import OperationalError
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.procs import wait_until
from hyperdjango.jobs.schedule_spec import ScheduleSpec
from hyperdjango.jobs.scheduler import (
    ScheduleExecutionResult,
    ScheduleManager,
    Scheduler,
    ScheduleSafetyManager,
)
from hyperdjango.testkit import event_wait_ceiling

from pyjobby_tests.utils.faults import kill_backends, new_backends

pytestmark = pytest.mark.asyncio


async def _insert_schedule(
    conn,
    *,
    cron: str,
    timezone: str = "UTC",
    next_run_at: datetime | None = None,
    backfill_limit: int = 0,
    max_active_runs: int = 1,
    jitter_seconds: int = 0,
) -> int:
    """Insert a schedule row directly, bypassing validation.

    Schedules can reach this state through a hand-edited row or a cron
    expression that a newer croniter no longer accepts.

    `next_run_at` defaults to five minutes ago, which is all "it is due" takes.
    The backfill tests set it themselves, because how far in the past it sits
    is exactly what they are about.
    """
    schedule_id: int = await conn.query_val(
        """
        INSERT INTO jorb_schedule (name, job_name, cron, timezone, next_run_at,
                                   backfill_limit, max_active_runs,
                                   jitter_seconds)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        RETURNING id
        """,
        f"correctness-{uuid.uuid4().hex[:8]}",
        f"test.Job_{uuid.uuid4().hex[:8]}",
        cron,
        timezone,
        next_run_at
        if next_run_at is not None
        else datetime.now(UTC) - timedelta(minutes=5),
        backfill_limit,
        max_active_runs,
        jitter_seconds,
    )
    return schedule_id


async def _run_one_pass(worker: Scheduler) -> None:
    """Run the loop until one whole pass has finished, then stop it.

    The loop's first call after ``fire_due()`` returns is its next-tick look,
    so that call returning is the end of a pass. This slept 0.4 s and stopped
    the loop instead: on a slow host, before its first pass had finished."""
    passed = asyncio.Event()
    next_tick = worker.seconds_to_next_tick

    async def observed_next_tick() -> float | None:
        seconds = await next_tick()
        passed.set()
        return seconds

    # An instance attribute shadowing the method: the loop's own call is the
    # observation point, and Scheduler has no pass hook of its own.
    worker.seconds_to_next_tick = observed_next_tick
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(passed.wait(), event_wait_ceiling())
    finally:
        worker.stop()
        try:
            await asyncio.wait_for(task, event_wait_ceiling())
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


class TestExecutionLogTimestamps:
    async def test_fired_at_is_the_real_instant(self, db_connection):
        """fired_at is timestamptz, so it must be written aware.

        A NAIVE datetime bound to a timestamptz column is read in the
        SERVER's time zone (the old driver did exactly that; the platform's
        refuses it). datetime.utcnow() is naive, so every jorb_schedule_log
        row was displaced by the server's UTC offset -- invisible on a UTC
        server, hours wrong on any other.
        """
        # Pin a non-UTC server zone so the defect cannot hide behind the
        # local postgres configuration. SET LOCAL inside the test's own
        # transaction: the Database is a pool, and a transaction is what
        # pins one connection to this flow, so every statement below (the
        # worker's write included -- it joins the flow's transaction) runs
        # under the zone, and the zone is rolled back with the transaction.
        async with db_connection.transaction():
            await db_connection.execute("SET LOCAL TIME ZONE 'America/New_York'")

            schedule_id = await _insert_schedule(db_connection, cron="* * * * *")
            schedule = await db_connection.query_one(
                "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
            )

            worker = Scheduler(db_connection)
            await worker.log_execution(
                schedule,
                schedule["next_run_at"],
                ScheduleExecutionResult(result="fired", job_id=1),
            )

            row = await db_connection.query_one(
                "SELECT fired_at, now() AS server_now, "
                "current_setting('TimeZone') AS zone "
                "FROM jorb_schedule_log WHERE schedule_id = $1",
                schedule_id,
            )
        assert row["zone"] == "America/New_York"
        assert abs(row["fired_at"] - row["server_now"]) < timedelta(seconds=10)


class TestUnevaluatableSchedule:
    async def test_broken_cron_disables_the_schedule(self, db_pool):
        """A schedule whose cron cannot be evaluated must fail loudly, once.

        next_run_at was advanced at the END of the firing transaction, so an
        unevaluatable expression rolled the whole transaction back: no job,
        no log row, no failure counted, and next_run_at still in the past. The
        schedule was then re-selected and re-failed on every single poll,
        forever, without leaving a trace anywhere an operator would look.
        """
        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="not a cron")
        before = await conn.query_one(
            "SELECT next_run_at, run_count FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)
        await _run_one_pass(worker)

        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert after["enabled"] is False
        assert after["failed_count"] == 1
        assert after["consecutive_failures"] == 1
        assert after["run_count"] == before["run_count"] + 1
        assert after["next_run_at"] == before["next_run_at"]

        log = await conn.query(
            "SELECT * FROM jorb_schedule_log WHERE schedule_id = $1", schedule_id
        )
        assert len(log) == 1
        assert log[0]["result"] == "failed"
        assert "not a cron" in log[0]["error_message"]

    async def test_broken_timezone_disables_the_schedule(self, db_pool):
        """Same handling for a timezone the platform cannot resolve."""
        conn = db_pool
        schedule_id = await _insert_schedule(
            conn, cron="* * * * *", timezone="Mars/Olympus_Mons"
        )

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)
        await _run_one_pass(worker)

        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert after["enabled"] is False
        assert after["failed_count"] == 1

    async def test_working_schedule_still_advances(self, db_pool):
        """The guard must not disturb a schedule that evaluates fine."""
        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="* * * * *")

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)
        await _run_one_pass(worker)

        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert after["enabled"] is True
        assert after["fired_count"] >= 1
        assert after["next_run_at"] > datetime.now(UTC)
        expected = ScheduleManager.calculate_next_run_at("* * * * *", "UTC")
        assert after["next_run_at"] <= expected


class TestGracefulShutdown:
    async def test_stop_interrupts_the_poll_sleep(self, db_pool, monkeypatch):
        """stop() must cut the poll sleep short.

        The loop only re-read stop_requested after a full asyncio.sleep(
        scheduler_interval_seconds), so SIGTERM took up to a whole poll interval to take
        effect -- long enough for an orchestrator to escalate to SIGKILL
        while the scheduler was between polls.

        The poll interval is an hour, so a loop that sleeps it out cannot
        return inside this test at all: returning is the proof, with no
        reading of how quickly it came back.
        """
        conn = db_pool
        worker = Scheduler(conn, scheduler_interval_seconds=3600)

        # stop() has to land IN the poll sleep, not before the loop reaches
        # it. The pass's last look is the next tick; nothing the loop does
        # after it yields until it is waiting out the poll, so once that
        # look has returned this test next runs with the loop asleep.
        sleeping = asyncio.Event()
        next_tick = worker.seconds_to_next_tick

        async def observed_next_tick() -> float | None:
            seconds = await next_tick()
            sleeping.set()
            return seconds

        monkeypatch.setattr(worker, "seconds_to_next_tick", observed_next_tick)

        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(sleeping.wait(), event_wait_ceiling())
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            pytest.fail("run() never reached its poll sleep")

        worker.stop()
        try:
            await asyncio.wait_for(task, event_wait_ceiling())
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            pytest.fail("run() did not return after stop(): it slept out its poll")


class TestFireTimeCeiling:
    async def test_a_schedule_above_the_ceiling_is_skipped_not_disabled(
        self, db_connection
    ):
        """The scheduler mints a job per firing through the SHARED enqueue
        path, so a priority above its ceiling must not mint one nobody it
        knows of claims. But every scheduler fires every due schedule, and
        another deployment on the same database may claim higher (a
        `--priority-ceiling 5000` fleet beside an embedded queue at 1000): the
        firing is SKIPPED -- recorded, counted -- and the schedule stays
        enabled for the scheduler whose ceiling covers it. Disabling it
        used to let an embedded queue switch off another deployment's
        schedule."""
        schedule_id = await _insert_schedule(db_connection, cron="* * * * *")
        await db_connection.execute(
            "UPDATE jorb_schedule SET priority = 2000 WHERE id = $1", schedule_id
        )
        schedule = dict(
            await db_connection.query_one(
                "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
            )
        )

        result = await Scheduler(db_connection, priority_ceiling=1000).execute_schedule(
            schedule
        )

        assert (result.result, result.skip_reason) == ("skipped", "priority_ceiling")
        row = await db_connection.query_one(
            "SELECT enabled, failed_count, skipped_count, disabled_reason "
            "FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert row["enabled"] is True
        assert row["disabled_reason"] is None
        assert (row["failed_count"], row["skipped_count"]) == (0, 1)
        # and no unclaimable job escaped
        minted = await db_connection.query_val(
            "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
        )
        assert minted == 0

        # the deployment whose ceiling covers it fires it
        fired = await Scheduler(db_connection, priority_ceiling=5000).execute_schedule(
            schedule
        )
        assert fired.result == "fired"

    async def test_a_pass_records_the_skip_in_the_schedules_history(self, db_pool):
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        await db_pool.execute(
            "UPDATE jorb_schedule SET priority = 2000 WHERE id = $1", schedule_id
        )
        await Scheduler(db_pool, priority_ceiling=1000).fire_due()
        log = await db_pool.query(
            "SELECT result, skip_reason FROM jorb_schedule_log WHERE schedule_id = $1",
            schedule_id,
        )
        assert [(r["result"], r["skip_reason"]) for r in log] == [
            ("skipped", "priority_ceiling")
        ]
        enabled = await db_pool.query_val(
            "SELECT enabled FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert enabled is True

    async def test_fire_schedule_fires_only_its_own_row(self, db_pool):
        """Firing one schedule (JobQueue.fire_schedule's verb) used to run a
        whole pass, judging every other due schedule in the database against
        the one caller's ceiling."""
        mine = await _insert_schedule(db_pool, cron="* * * * *")
        other = await _insert_schedule(db_pool, cron="* * * * *")
        await db_pool.execute(
            "UPDATE jorb_schedule SET priority = 2000 WHERE id = $1", other
        )

        assert await Scheduler(db_pool, priority_ceiling=1000).fire_schedule(mine)

        rows = {
            r["id"]: r
            for r in await db_pool.query(
                "SELECT id, run_count, skipped_count, enabled FROM jorb_schedule "
                "WHERE id = ANY($1::bigint[])",
                [mine, other],
            )
        }
        assert rows[mine]["run_count"] == 1
        assert (rows[other]["run_count"], rows[other]["skipped_count"]) == (0, 0)
        assert rows[other]["enabled"] is True
        assert not await Scheduler(db_pool).fire_schedule(mine), (
            "fired once, then not due"
        )


class TestARefusedFiringCountsOnce:
    async def test_a_refused_firing_is_one_failure_and_says_why(self, db_pool):
        """The row builder's refusal disables the schedule; it used to be
        recorded twice (record_execution_failure, then disable_unevaluatable,
        each bumping run_count, failed_count and consecutive_failures)."""
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        # an unscoped tenant carrying a slug: TenantColumns.ref() refuses it
        await db_pool.execute(
            "UPDATE jorb_schedule SET tenant_slug = 'half' WHERE id = $1", schedule_id
        )

        await Scheduler(db_pool).fire_due()

        row = await db_pool.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert row["enabled"] is False
        assert (row["run_count"], row["failed_count"], row["consecutive_failures"]) == (
            1,
            1,
            1,
        )
        assert "slug" in (row["disabled_reason"] or "")


#: Dead-lettered jobs in a row that disable the schedule in these tests.
JOB_FAILURE_THRESHOLD = 3


async def _scheduled_job(db_pool, schedule_id: int) -> int:
    job_id: int = await db_pool.query_val(
        "INSERT INTO jorb (job_name, kwargs, queue, state, schedule_id) "
        "VALUES ('test.Job', '{}'::jsonb, 'default', 'running', $1) RETURNING id",
        schedule_id,
    )
    return job_id


async def _end(db_pool, job_id: int, state: str) -> None:
    await db_pool.execute("UPDATE jorb SET state = $2 WHERE id = $1", job_id, state)


class TestAScheduleWhoseJobsAlwaysCrashStops:
    """disable_after_failures counts the schedule's JOBS dead-lettering, not
    only its enqueues failing: a schedule whose jobs always crash used to
    fire forever (every successful enqueue reset the only counter there
    was), filling the dead letters on a timer."""

    async def test_dead_letters_count_and_the_next_firing_disables(self, db_pool):
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        await db_pool.execute(
            "UPDATE jorb_schedule SET disable_after_failures = $2 WHERE id = $1",
            schedule_id,
            JOB_FAILURE_THRESHOLD,
        )
        for _ in range(JOB_FAILURE_THRESHOLD):
            await _end(
                db_pool, await _scheduled_job(db_pool, schedule_id), "dead_lettered"
            )
        counted = await db_pool.query_val(
            "SELECT consecutive_job_failures FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert counted == JOB_FAILURE_THRESHOLD

        await Scheduler(db_pool).fire_due()

        row = await db_pool.query_one(
            "SELECT enabled, disabled_reason FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert row["enabled"] is False
        assert "dead-lettered in a row" in row["disabled_reason"]
        minted = await db_pool.query_val(
            "SELECT count(*) FROM jorb WHERE schedule_id = $1 AND state = 'queued'",
            schedule_id,
        )
        assert minted == 0, "the disabling firing minted no job"

    async def test_a_finished_job_resets_the_count(self, db_pool):
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        for state in ("dead_lettered", "dead_lettered", "finished", "dead_lettered"):
            await _end(db_pool, await _scheduled_job(db_pool, schedule_id), state)
        counted = await db_pool.query_val(
            "SELECT consecutive_job_failures FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert counted == 1

    async def test_cancelled_and_unscheduled_jobs_are_not_counted(self, db_pool):
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        await _end(db_pool, await _scheduled_job(db_pool, schedule_id), "cancelled")
        plain: int = await db_pool.query_val(
            "INSERT INTO jorb (job_name, kwargs, queue, state) "
            "VALUES ('test.Job', '{}'::jsonb, 'default', 'running') RETURNING id"
        )
        await _end(db_pool, plain, "dead_lettered")
        counted = await db_pool.query_val(
            "SELECT consecutive_job_failures FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert counted == 0

    async def test_enable_resets_both_counts_and_the_reason(self, db_pool):
        schedule_id = await _insert_schedule(db_pool, cron="* * * * *")
        await db_pool.execute(
            "UPDATE jorb_schedule SET enabled = false, consecutive_failures = 4, "
            "consecutive_job_failures = 5, disabled_reason = 'engine' WHERE id = $1",
            schedule_id,
        )
        name = await db_pool.query_val(
            "SELECT name FROM jorb_schedule WHERE id = $1", schedule_id
        )
        switched = await AdminAPI(db_pool).enable_schedule(name)
        assert switched.enabled is True
        row = await db_pool.query_one(
            "SELECT consecutive_failures, consecutive_job_failures, disabled_reason "
            "FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert (row["consecutive_failures"], row["consecutive_job_failures"]) == (0, 0)
        assert row["disabled_reason"] is None
        assert (await AdminAPI(db_pool).disable_schedule(name)).enabled is False
        assert (
            await db_pool.query_val(
                "SELECT disabled_reason FROM jorb_schedule WHERE id = $1", schedule_id
            )
            is None
        ), "an operator's disable has no engine reason"


async def _wait_for_a_fire(database: Database, schedule_id: int, timeout: float) -> int:
    """Poll until ``schedule_id`` has minted a job; returns how many it has.

    Bounded by ``timeout``, which covers the loop's own back-off after a lost
    connection (it waits 5 s before polling again)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        fired: int = await database.query_val(
            "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
        )
        if fired:
            return fired
        await asyncio.sleep(0.1)
    return 0


async def _insert_due_schedule(database: Database, prefix: str) -> int:
    schedule_id: int = await database.query_val(
        """
        INSERT INTO jorb_schedule (name, job_name, cron, next_run_at)
        VALUES ($1, 'test.Job', '* * * * *', $2)
        RETURNING id
        """,
        f"{prefix}-{uuid.uuid4().hex[:8]}",
        datetime.now(UTC) - timedelta(minutes=1),
    )
    return schedule_id


class TestConnectionRecovery:
    """A scheduler that stops firing after a database restart has failed at
    its one job. There is no connection of its own to rebuild -- the driver
    replaces a failed connection on the next statement -- so what the loop
    owes is to SURVIVE the error and poll again, and to fire once it does."""

    async def test_an_operational_error_is_survived_and_the_loop_polls_again(
        self, db_pool, monkeypatch
    ):
        """The loop's own contract, deterministically: the first poll fails
        with the class a lost connection raises (SQLSTATE class 08), and the
        loop neither dies nor stops firing -- it polls again and fires the
        schedule that was due all along."""
        worker = Scheduler(db_pool, scheduler_interval_seconds=0.05)
        real_find = worker.find_due_schedules
        polls = 0

        async def find_failing_once() -> list[dict[str, object]]:
            nonlocal polls
            polls += 1
            if polls == 1:
                raise OperationalError(
                    "server closed the connection unexpectedly", sqlstate="08006"
                )
            return await real_find()

        monkeypatch.setattr(worker, "find_due_schedules", find_failing_once)
        schedule_id = await _insert_due_schedule(db_pool, "survives-error")

        task = asyncio.create_task(worker.run())
        try:
            fired = await _wait_for_a_fire(db_pool, schedule_id, timeout=20.0)
            assert not task.done(), "the loop died on an OperationalError"
            assert polls >= 2, "the loop never polled again after the error"
            assert fired >= 1, "the loop survived the error but stopped firing"
        finally:
            worker.stop()
            await asyncio.wait_for(task, timeout=event_wait_ceiling())

    async def test_the_loop_survives_a_killed_connection(self, db_pool):
        """End to end: the scheduler's backends are terminated server-side
        (``pg_terminate_backend``, what a failover looks like from here), and
        the loop keeps polling instead of dying or spinning.

        The scheduler runs on a Database of its own (a different max_size is
        a different native pool), so the backends killed are exactly its own:
        they are the ones that appear while it connects."""
        async with new_backends(db_pool) as scheduler_backends:
            scheduler_db = await db.open_database(db_pool.url, min_size=1, max_size=3)
            assert await scheduler_db.query_val("SELECT 1") == 1
        assert scheduler_backends, "the scheduler's Database opened no backend"

        worker = Scheduler(scheduler_db, scheduler_interval_seconds=0.05)
        task = asyncio.create_task(worker.run())
        try:
            # let it poll at least once: a pass reads the database clock
            # first thing, so a recorded reading is a poll that happened
            async def polled() -> bool:
                return worker.due_judged_at is not None

            await wait_until(
                polled,
                timeout=event_wait_ceiling(),
                what="the scheduler's first poll",
            )
            assert await kill_backends(db_pool, scheduler_backends) == len(
                scheduler_backends
            )

            # A schedule that comes due only AFTER the connection dies:
            # surviving is necessary but not sufficient -- a loop that lives
            # on yet no longer fires is exactly the silent failure "survives"
            # must exclude, so the proof is a job this schedule could only
            # have created by firing post-recovery.
            schedule_id = await _insert_due_schedule(db_pool, "survives-kill")
            fired = await _wait_for_a_fire(db_pool, schedule_id, timeout=30.0)

            assert not task.done(), "the loop died when its connection was killed"
            assert fired >= 1, "the scheduler survived but stopped firing schedules"
        finally:
            worker.stop()
            await asyncio.wait_for(task, timeout=event_wait_ceiling())
            await scheduler_db.disconnect()


class TestConcurrencyLimitStillEnforces:
    """max_active_runs is a SAFETY limit, and it was made faster.

    The check moved from counting `admin_data->>'schedule_id'` -- which no
    index could serve, so it scanned the whole job table on every firing --
    to counting the `jorb.schedule_id` column through a partial index.
    tests/test_scale_plans.py asserts it got cheaper. These assert it still
    REFUSES, because a limit that has been optimised into never binding is a
    schedule outrunning its own job with nothing in the log to say so, which
    is the failure the limit exists to prevent.

    Both directions matter and neither implies the other: a check that always
    counted zero would pass "it fires", and a check that always counted
    infinity would pass "it refuses".
    """

    async def _schedule_at_limit(self, conn, *, limit: int) -> dict:
        """A schedule that is already due, with `limit` slots.

        Both tests fire it by calling execute_schedule() once rather than by
        running the poll loop, and that is not shorthand -- it is the only
        way these assertions are FACTS. The loop advances next_run_at to the top
        of the next minute, so a pass that happens to straddle a minute
        boundary fires the schedule a second time and the counters land on
        whatever the wall clock was doing. That is a test whose result
        depends on when it ran, which is worse than no test: it fails for a
        reason that has nothing to do with the limit.
        """
        row = await conn.query_one(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, next_run_at,
                                       max_active_runs)
            VALUES ($1, 'test.Job', '* * * * *', $2, $3)
            RETURNING *
            """,
            f"concurrency-{uuid.uuid4().hex[:8]}",
            datetime.now(UTC) - timedelta(minutes=5),
            limit,
        )
        return dict(row)

    async def test_a_schedule_at_its_limit_does_not_fire(self, db_pool):
        conn = db_pool
        schedule = await self._schedule_at_limit(conn, limit=2)
        for state in ("running", "queued"):
            await conn.execute(
                "INSERT INTO jorb (job_name, kwargs, state, schedule_id) "
                "VALUES ('test.Job', '{}', $1, $2)",
                state,
                schedule["id"],
            )

        result = await Scheduler(conn).execute_schedule(schedule)

        assert result.result == "skipped"
        assert result.skip_reason == "max_active_runs"
        assert result.concurrent_jobs == 2
        assert result.job_id is None
        assert (
            await conn.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule["id"]
            )
            == 2
        ), "the schedule created a third job while at max_active_runs 2"
        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule["id"]
        )
        assert after["skipped_count"] == 1
        assert after["fired_count"] == 0

    async def test_it_fires_again_once_a_job_finishes(self, db_pool):
        """The other direction: the refusal has to be temporary.

        A terminal job is outside the index predicate entirely, which is the
        whole reason the check reads only in-flight work -- so this also pins
        that leaving the index means leaving the count.
        """
        conn = db_pool
        schedule = await self._schedule_at_limit(conn, limit=1)
        blocker = await conn.query_val(
            "INSERT INTO jorb (job_name, kwargs, state, schedule_id) "
            "VALUES ('test.Job', '{}', 'running', $1) RETURNING id",
            schedule["id"],
        )
        worker = Scheduler(conn)

        blocked = await worker.execute_schedule(schedule)
        assert blocked.result == "skipped"
        assert blocked.skip_reason == "max_active_runs"

        await conn.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
            blocker,
        )

        freed = await worker.execute_schedule(schedule)

        assert freed.result == "fired", "the slot freed up and it still refused"
        assert freed.concurrent_jobs == 0, "a finished job still counted"
        created = await conn.query_one("SELECT * FROM jorb WHERE id = $1", freed.job_id)
        assert created["state"] == "queued"
        assert created["schedule_id"] == schedule["id"]
        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule["id"]
        )
        assert after["fired_count"] == 1
        assert after["skipped_count"] == 1


class TestScheduleProvenanceHasOneSource:
    """Which schedule made a job is the COLUMN, and only the column.

    It used to be `admin_data->>'schedule_id'` as well, and keeping both would
    have been the ordinary way to make this change safe -- which is exactly
    how two copies of one fact start disagreeing, silently, in the direction
    nobody checks. So the key is gone and the column is the whole answer: the
    scheduler writes it, the concurrency check reads it, and a job reads it
    off its own row as `self.job["schedule_id"]` rather than out of a jsonb
    blob as a string.
    """

    async def test_the_created_job_carries_the_column_and_not_the_json_key(
        self, db_pool
    ):
        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="* * * * *")
        schedule = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)
        job_id = await worker.create_scheduled_job(
            dict(schedule), datetime.now(UTC), jitter_seconds=0
        )

        job = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        assert job["schedule_id"] == schedule_id
        assert "schedule_id" not in job["admin_data"], (
            "the jsonb copy came back; two sources of one fact will disagree eventually"
        )
        # the tick it fired for is a column too, and nothing of the
        # schedule's is copied into admin_data
        assert job["scheduled_at"] is not None
        assert job["admin_data"] == {}

    async def test_the_concurrency_check_counts_what_the_scheduler_wrote(self, db_pool):
        """The two halves of the contract, joined.

        Writing the column and counting by it are separate lines of code, and
        a check that counted something the scheduler does not write would be
        a limit that never binds -- passing every test that only ever inserts
        its own fixture rows.
        """
        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="* * * * *")
        schedule = dict(
            await conn.query_one(
                "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
            )
        )
        safety = ScheduleSafetyManager(conn)
        worker = Scheduler(conn, scheduler_interval_seconds=0.05)

        assert await safety.check_concurrency(schedule_id, 3) == (True, 0)

        await worker.create_scheduled_job(schedule, datetime.now(UTC), jitter_seconds=0)
        assert await safety.check_concurrency(schedule_id, 3) == (True, 1)

        await worker.create_scheduled_job(
            schedule, datetime.now(UTC) + timedelta(minutes=1), jitter_seconds=0
        )
        await worker.create_scheduled_job(
            schedule, datetime.now(UTC) + timedelta(minutes=2), jitter_seconds=0
        )
        assert await safety.check_concurrency(schedule_id, 3) == (False, 3)


class TestBoundedBackfill:
    """`backfill_limit`: what a scheduler does about the ticks it missed.

    The default is 0 and the default is to miss them -- these tests pin that
    first, because the feature is opt-in and a schedule that never asked for
    catch-up must behave exactly as it did before the column existed.

    Above 0, the number is the BOUND as well as the opt-in. There is no way to
    ask for "all of them", and that is the design: the reference
    implementations this parallels flood a recovering queue with an outage's
    worth of jobs, and the outage is when the queue can least afford it. Both
    halves are tested, because neither implies the other -- a backfill that
    fired nothing would pass "it never floods", and one that recorded nothing
    would pass "it fires the recent ones" while hiding what it dropped.
    """

    async def _overdue(
        self, conn, *, hours: int = 10, **columns
    ) -> tuple[int, datetime]:
        """An HOURLY schedule due `hours` whole hours before the top of the
        current hour.

        Hour-aligned and hourly, so the window (next_run_at, top of the hour]
        holds exactly `hours` ticks. The scheduler measures the window's end
        on the DATABASE's clock (a pass hands it the now() it read; a direct
        recovery with no `until` reads it), so a test that must not depend
        on when the suite ran names `until` itself.
        """
        top_of_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        due = top_of_hour - timedelta(hours=hours)
        schedule_id = await _insert_schedule(
            conn, cron="0 * * * *", next_run_at=due, **columns
        )
        return schedule_id, due

    async def test_the_default_of_zero_fires_once_and_catches_up_on_nothing(
        self, db_pool
    ):
        """Today's behavior, pinned. Ten missed ticks, one job."""
        conn = db_pool
        schedule_id, due = await self._overdue(conn)

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        jobs = await conn.query(
            "SELECT * FROM jorb WHERE schedule_id = $1", schedule_id
        )
        assert len(jobs) == 1, "backfill_limit 0 must not catch up"
        assert jobs[0]["run_at"] == due, "the tick it was due for, not now"
        log = await conn.query(
            "SELECT * FROM jorb_schedule_log WHERE schedule_id = $1 ORDER BY id",
            schedule_id,
        )
        assert [(r["result"], r["scheduled_at"]) for r in log] == [("fired", due)]
        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert after["next_run_at"] > datetime.now(UTC), "next_run_at advances from now"
        assert (after["fired_count"], after["skipped_count"]) == (1, 0)

    async def test_a_limit_of_three_fires_the_three_freshest_and_records_the_seven(
        self, db_pool
    ):
        """The whole feature in one pass: 10 missed, 3 backfilled, 7 recorded.

        Note WHICH three. The freshest, because the value of a late fire
        decays: an hourly rollup wants the last three hours, not the three
        hours nine hours ago. And note the fourth job -- the tick the schedule
        was actually due for still fires, so raising backfill_limit only ever
        ADDS fires and never moves the one that was already guaranteed.
        """
        conn = db_pool
        schedule_id, due = await self._overdue(
            conn, backfill_limit=3, max_active_runs=10
        )
        top_of_hour = due + timedelta(hours=10)

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        fired = [
            r["run_at"]
            for r in await conn.query(
                "SELECT run_at FROM jorb WHERE schedule_id = $1 ORDER BY run_at",
                schedule_id,
            )
        ]
        assert fired == [
            due,
            top_of_hour - timedelta(hours=2),
            top_of_hour - timedelta(hours=1),
            top_of_hour,
        ], "the due tick plus the three most recent missed ones, and nothing else"

        log = await conn.query(
            "SELECT * FROM jorb_schedule_log WHERE schedule_id = $1 ORDER BY id",
            schedule_id,
        )
        successes = [r for r in log if r["result"] == "fired"]
        skips = [r for r in log if r["result"] == "skipped"]
        assert len(successes) == 4
        # ONE row for the seven dropped ticks, not seven rows: a per-second
        # schedule down for a day misses 86,400, and describing an outage
        # must not be its own denial of service.
        assert len(skips) == 1
        assert skips[0]["skip_reason"] == "backfill_limit"
        detail = skips[0]["error_message"]
        assert "7 older missed tick(s) not backfilled" in detail
        assert "backfill_limit=3" in detail
        # the window it stands for, named at both ends
        assert (due + timedelta(hours=1)).isoformat() in detail
        assert (due + timedelta(hours=7)).isoformat() in detail
        assert skips[0]["scheduled_at"] == due + timedelta(hours=1)

        # fired_at far ahead of scheduled_at is the ONLY marker that a
        # fire was a backfill, and the honest one -- rewriting
        # scheduled_at to the moment it really ran would erase the outage
        oldest_backfill = next(
            r
            for r in successes
            if r["scheduled_at"] == top_of_hour - timedelta(hours=2)
        )
        gap = oldest_backfill["fired_at"] - oldest_backfill["scheduled_at"]
        assert gap >= timedelta(hours=2)
        # fired_at is the DATABASE's clock in the firing transaction: the
        # on-time fire and its backfills share the one instant they fired at
        assert {r["fired_at"] for r in successes} == {oldest_backfill["fired_at"]}

        after = await conn.query_one(
            "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert (after["fired_count"], after["skipped_count"]) == (4, 1)
        assert after["next_run_at"] > datetime.now(UTC)

    async def test_fewer_missed_ticks_than_the_bound_fires_all_of_them(self, db_pool):
        """Under the bound there is nothing to drop, and therefore no summary
        row -- an empty summary on every ordinary recovery would train the
        operator to ignore the one that matters."""
        conn = db_pool
        schedule_id, due = await self._overdue(
            conn, hours=2, backfill_limit=10, max_active_runs=10
        )

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        fired = [
            r["run_at"]
            for r in await conn.query(
                "SELECT run_at FROM jorb WHERE schedule_id = $1 ORDER BY run_at",
                schedule_id,
            )
        ]
        assert fired == [due, due + timedelta(hours=1), due + timedelta(hours=2)]
        assert (
            await conn.query_val(
                "SELECT count(*) FROM jorb_schedule_log "
                "WHERE schedule_id = $1 AND result = 'skipped'",
                schedule_id,
            )
            == 0
        )

    async def test_jitter_is_not_applied_to_a_backfilled_tick(
        self, db_pool, monkeypatch
    ):
        """Jitter spreads a thundering herd of ON-TIME fires. A backfilled tick
        is already late, so delaying it further buys nothing and costs the
        operator the one thing they wanted: the work, now.

        Jitter is forced to its maximum here rather than sampled, so the
        assertion is a fact about the code path and not about a random draw
        that may have come up 0.
        """
        # the draw is int(jitter(jitter_seconds + 1)): width - 1 is its max
        monkeypatch.setattr(
            "hyperdjango.jobs.scheduler.jitter", lambda width: width - 1
        )
        conn = db_pool
        schedule_id, due = await self._overdue(
            conn,
            backfill_limit=2,
            max_active_runs=10,
            jitter_seconds=300,
        )
        top_of_hour = due + timedelta(hours=10)

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        log = {
            r["scheduled_at"]: r
            for r in await conn.query(
                "SELECT * FROM jorb_schedule_log WHERE schedule_id = $1 "
                "AND result = 'fired'",
                schedule_id,
            )
        }
        # the due tick got the whole 300s, so the column is live...
        assert log[due]["jitter_applied_seconds"] == 300
        # ...and the backfilled ones got none of it
        for tick in (top_of_hour - timedelta(hours=1), top_of_hour):
            assert log[tick]["jitter_applied_seconds"] == 0
        backfilled = await conn.query(
            "SELECT run_at FROM jorb WHERE schedule_id = $1 "
            "AND run_at >= $2 ORDER BY run_at",
            schedule_id,
            top_of_hour - timedelta(hours=1),
        )
        assert [r["run_at"] for r in backfilled] == [
            top_of_hour - timedelta(hours=1),
            top_of_hour,
        ], "a backfilled job runs at its tick, not 0-300s after it"

    async def test_max_active_runs_refuses_backfilled_fires_and_records_the_skips(
        self, db_pool
    ):
        """A recovery burst must not be a way around the safety limits.

        Otherwise `max_active_runs 1` -- the guard against a schedule
        outrunning its own job -- would be defeated by taking the scheduler
        down and bringing it back, which is not a threat model so much as a
        Tuesday.
        """
        conn = db_pool
        schedule_id, _due = await self._overdue(
            conn, backfill_limit=3, max_active_runs=2
        )

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        assert (
            await conn.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 2
        ), "the limit is 2, and a backfill does not get its own allowance"
        reasons = await conn.query(
            "SELECT skip_reason, count(*) AS n FROM jorb_schedule_log "
            "WHERE schedule_id = $1 AND result = 'skipped' "
            "GROUP BY skip_reason ORDER BY skip_reason",
            schedule_id,
        )
        assert [(r["skip_reason"], r["n"]) for r in reasons] == [
            ("backfill_limit", 1),  # the seven ticks dropped by the bound
            ("max_active_runs", 2),  # the two the limit refused, each recorded
        ]

    async def test_a_binding_concurrency_cap_sacrifices_the_OLDEST_ticks(self, db_pool):
        """Which of the kept ticks survives a refusal, and it is not arbitrary.

        The safety limits BIND -- ``max_active_runs`` defaults to 1 and the
        due tick already holds a slot -- so a backfill burst is usually refused
        partway through. Fired oldest-first (as it was), the budget was spent
        on the STALEST ticks and the freshest were the ones dropped: the exact
        inverse of the principle the feature is built on, and the reason it
        collects only the newest ``keep`` in the first place. Newest-first
        means a refusal costs the oldest tick, so whatever does fire is the
        most useful thing available.

        A cap of 2 leaves room for the due tick and exactly ONE backfill, which
        is what makes the assertion a statement about ORDER rather than about
        a count.
        """
        conn = db_pool
        schedule_id, due = await self._overdue(
            conn, backfill_limit=3, max_active_runs=2
        )
        top_of_hour = due + timedelta(hours=10)

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        fired = [
            r["run_at"]
            for r in await conn.query(
                "SELECT run_at FROM jorb WHERE schedule_id = $1 ORDER BY run_at",
                schedule_id,
            )
        ]
        assert fired == [due, top_of_hour], (
            "the one backfilled tick that fitted must be the NEWEST missed "
            "tick, not the oldest of the three the bound kept"
        )
        # the two the cap refused are recorded as the skips they are
        refused = await conn.query(
            "SELECT scheduled_at FROM jorb_schedule_log "
            "WHERE schedule_id = $1 AND skip_reason = 'max_active_runs' "
            "ORDER BY scheduled_at",
            schedule_id,
        )
        assert [r["scheduled_at"] for r in refused] == [
            top_of_hour - timedelta(hours=2),
            top_of_hour - timedelta(hours=1),
        ]

    async def test_the_dropped_summary_is_written_after_the_fires_it_describes(
        self, db_pool
    ):
        """Ordering, because a crash mid-burst used to re-inflate skipped_count.

        The summary was written BEFORE the fires. A scheduler that died partway
        through the burst therefore re-recorded it on the next recovery pass --
        and again on the next -- so ``skipped_count`` grew with the number of
        crashes instead of with the number of dropped ticks, which is the one
        thing it is read for. Written last, a crash mid-burst loses at most the
        summary row, and the fires it describes are missing from the log too,
        so the history stays consistent with itself.

        ``jorb_schedule_log.id`` is an identity column, so comparing ids IS
        comparing write order.
        """
        conn = db_pool
        schedule_id, _due = await self._overdue(
            conn, backfill_limit=3, max_active_runs=10
        )

        await _run_one_pass(Scheduler(conn, scheduler_interval_seconds=0.05))

        log = await conn.query(
            "SELECT id, result, skip_reason FROM jorb_schedule_log "
            "WHERE schedule_id = $1 ORDER BY id",
            schedule_id,
        )
        summaries = [r for r in log if r["skip_reason"] == "backfill_limit"]
        assert len(summaries) == 1, "one summary row, written exactly once"
        assert summaries[0]["id"] == log[-1]["id"], (
            "the summary must be the LAST row of the recovery, after every "
            "backfilled fire it stands beside"
        )
        after = await conn.query_one(
            "SELECT skipped_count FROM jorb_schedule WHERE id = $1", schedule_id
        )
        assert after["skipped_count"] == 1

    async def test_a_second_recovery_over_the_same_window_mints_nothing(self, db_pool):
        """Racing schedulers converge, through the machinery that already
        exists.

        In a fleet the loser of `FOR UPDATE SKIP LOCKED` never reaches the
        backfill at all; this is the backstop for the case where it does, and
        it is not a second mechanism -- a backfilled tick carries the same
        per-tick pending key an on-time fire carries, so the burst is
        idempotent for free. The duplicates are recorded rather than swallowed.
        """
        conn = db_pool
        schedule_id, _due = await self._overdue(
            conn, backfill_limit=3, max_active_runs=10
        )
        schedule = dict(
            await conn.query_one(
                "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
            )
        )
        worker = Scheduler(conn)

        await worker.backfill_missed_ticks(schedule)
        first_pass = await conn.query_val(
            "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
        )
        await worker.backfill_missed_ticks(schedule)

        assert first_pass == 3
        assert (
            await conn.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 3
        ), "the second recovery wrote a second copy of every backfilled tick"
        assert (
            await conn.query_val(
                "SELECT count(*) FROM jorb_schedule_log "
                "WHERE schedule_id = $1 AND skip_reason = 'duplicate'",
                schedule_id,
            )
            == 3
        )


class TestClockDomains:
    """Due-ness and the advance are decided on ONE clock: the database's.

    ``next_run_at <= NOW()`` is evaluated by the server. If the advance is
    computed from the scheduler HOST's clock instead, the two disagree by the
    host's skew -- and a host that lags advances ``next_run_at`` to an instant
    the database already considers due, so the very next poll fires the same
    cron tick again. The per-tick ``pending_key`` does not save it:
    ``jorb_pending_idx`` is partial on ``state = 'queued'``, so an ordinary
    worker claiming the job re-arms the key and the duplicate lands.

    The lag is shimmed on ``hyperdjango.jobs.cron``'s ``datetime``, which is the single
    place a process clock enters cron evaluation at all -- so the shim proves
    the fix rather than the test's own arithmetic.
    """

    @staticmethod
    def _lagging(skew: timedelta):

        class LaggingDatetime(stdlib_datetime.datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                # cron reads the instant in UTC and the wall clock through
                # civil.local_reading, so UTC is all this clock is asked for
                assert tz is UTC, tz
                return stdlib_datetime.datetime.now(UTC) - skew

        return LaggingDatetime

    async def test_a_lagging_scheduler_mints_one_job_per_tick(
        self, db_pool, monkeypatch
    ):
        """The reproduction: a 120s-lagging host, a minutely schedule, and a
        claimer as fast as any real worker. Every scheduled_at must hold
        exactly one job."""

        monkeypatch.setattr(
            cron_module, "datetime", self._lagging(timedelta(seconds=120))
        )

        conn = db_pool
        schedule_id = await _insert_schedule(
            conn,
            cron="* * * * *",
            next_run_at=datetime.now(UTC) - timedelta(seconds=1),
            max_active_runs=100,
        )

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)

        async def claim_everything() -> None:
            """A worker taking each minted job, which is what re-arms the
            per-tick pending key and lets a duplicate through."""
            claimer = db_pool
            while True:
                await claimer.execute(
                    "UPDATE jorb SET state = 'claimed', "
                    "attempts = attempts + 1, "
                    "run_epoch = run_epoch + 1, claimed_at = now(), "
                    "updated_at = now() "
                    "WHERE state = 'queued' AND schedule_id = $1",
                    schedule_id,
                )
                await asyncio.sleep(0.05)

        # The duplicate needs, in order: a firing, the claim that re-arms the
        # tick's pending key, and a later pass that judges the schedule again
        # (the bug fires it on the very next one). Each is waited for -- it
        # ran 1.5 s and stopped, which on a slow host could end before the
        # first firing and fail "never fired at all".
        passes = 0
        pass_done = asyncio.Condition()
        next_tick = worker.seconds_to_next_tick

        async def counted_next_tick() -> float | None:
            nonlocal passes
            seconds = await next_tick()
            async with pass_done:
                passes += 1
                pass_done.notify_all()
            return seconds

        # An instance attribute shadowing the method: the loop's own call
        # after each pass is the observation point.
        worker.seconds_to_next_tick = counted_next_tick

        async def claimed() -> bool:
            return await db_pool.query_val(
                "SELECT count(*) > 0 FROM jorb "
                "WHERE schedule_id = $1 AND state = 'claimed'",
                schedule_id,
            )

        claimer_task = asyncio.create_task(claim_everything())
        try:
            task = asyncio.create_task(worker.run())
            await wait_until(
                claimed,
                what="the schedule fired and its job was claimed",
                timeout=event_wait_ceiling(),
            )
            async with pass_done:
                after_claim = passes + 3
                await asyncio.wait_for(
                    pass_done.wait_for(lambda: passes >= after_claim),
                    event_wait_ceiling(),
                )
            worker.stop()
            await asyncio.wait_for(task, event_wait_ceiling())
        finally:
            claimer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await claimer_task

        ticks = await db_pool.query(
            "SELECT scheduled_at AS tick, count(*) AS jobs "
            "FROM jorb WHERE schedule_id = $1 GROUP BY 1",
            schedule_id,
        )
        assert ticks, "the schedule never fired at all"
        duplicated = [dict(t) for t in ticks if t["jobs"] > 1]
        assert not duplicated, (
            f"a cron tick was fired more than once: {duplicated}. The "
            f"advance was measured on the scheduler host's clock while "
            f"due-ness was measured on the database's."
        )

    async def test_the_advance_lands_ahead_of_the_database_clock(self, db_pool):
        """Whatever the host's clock says, the row this transaction writes is
        not due again the moment it commits."""
        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="* * * * *")

        worker = Scheduler(conn, scheduler_interval_seconds=0.05)
        await _run_one_pass(worker)

        still_due = await conn.query_val(
            "SELECT next_run_at <= now() FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert still_due is False, (
            "the schedule is still due after firing: it will fire the same "
            "tick again on the next poll"
        )

    async def test_update_schedule_never_leaves_a_schedule_already_due(
        self, db_pool, monkeypatch
    ):
        """The operator-race door onto the same mechanism.

        ``AdminAPI.update_schedule`` recomputes ``next_run_at`` when the cron or
        the timezone changes. Computed on a lagging admin host, the value it
        writes is one the database already considers due -- so the schedule
        fires immediately, for a tick it may have fired seconds earlier.
        """

        conn = db_pool
        schedule_id = await _insert_schedule(conn, cron="0 3 * * *")

        monkeypatch.setattr(cron_module, "datetime", self._lagging(timedelta(hours=2)))
        api = AdminAPI(conn)
        name = await conn.query_val(
            "SELECT name FROM jorb_schedule WHERE id = $1", schedule_id
        )
        updated = await api.update_schedule(name, cron="*/5 * * * *")

        assert updated["next_run_at"] > await conn.query_val("SELECT now()"), (
            "update_schedule wrote a next_run_at the database already considers due"
        )
        # ...and it did not refuse to move the schedule EARLIER, which is
        # what changing a daily cron to a five-minutely one asks for
        assert updated["next_run_at"] < await conn.query_val(
            "SELECT now()"
        ) + timedelta(minutes=6)

    async def test_create_schedule_never_writes_a_schedule_already_due(
        self, db_pool, monkeypatch
    ):
        """The third and last door onto the mechanism: creation.

        ``AdminAPI.create_schedule`` seeds the first ``next_run_at``. Computed on
        a lagging admin host, the seed is an instant the database already
        considers due, and the schedule fires the moment it is created --
        before its first real tick.
        """

        conn = db_pool
        monkeypatch.setattr(cron_module, "datetime", self._lagging(timedelta(hours=2)))
        api = AdminAPI(conn)
        created = await api.create_schedule(
            ScheduleSpec(
                name=f"clock_create_{uuid.uuid4().hex[:8]}",
                job_name="pyjobby_tests.dxe_jobs.OkJob",
                cron="*/5 * * * *",
            ),
            created_by=SYSTEM_ACTOR,
        )
        assert created["next_run_at"] > await conn.query_val("SELECT now()"), (
            "create_schedule seeded a next_run_at the database already considers due"
        )
