"""Retry delays are seconds, fractional, and the exponential backoff's
multiplier is the job's own (``jorb.retry_delay_seconds`` /
``max_retry_delay_seconds`` DOUBLE PRECISION, ``jorb.retry_backoff``).

What this file pins:

* **Stored as given**: ``retry_delay_seconds=0.05`` is 0.05 in the row -- on
  every enqueue surface -- never rounded to a whole second; the columns are
  DOUBLE PRECISION.
* **Scheduled that far out**: a failed attempt of such a job is requeued with
  ``run_at`` 0.05 s (plus the strategy's jitter, at most 10 %) after the
  failure instant, both read off the row the retry statement wrote --
  ``run_at`` and ``updated_at`` are the same statement's ``now()`` -- so
  the check is the database clock's, not elapsed wall time.
* **The multiplier**: ``retry_backoff=3.0`` makes the third attempt's retry
  wait ``0.05 * 3**2`` = 0.45 s -- in the worker's failure path and in the
  monitor's timeout sweep alike; a job enqueued without it stores NULL, which
  the worker resolves to 2.0 (no class declaring one) and waits what it
  always did.
* **Refused by name**: a negative, NaN or infinite delay, a backoff below 1
  or not finite, a bool where seconds go -- at enqueue, writing nothing; and
  the table's CHECK constraints refuse the same values from any other writer.
  Above: a delay over a year, a backoff over RETRY_BACKOFF_CEILING, a
  max_attempts outside [0, MAX_ATTEMPTS_CEILING].
* **Saturating**: no attempt number and no row -- including one written by
  hand past the enqueue's checks -- makes the delay calculation raise; the
  worker's failure path and the monitor's timeout sweep record a retry
  either way, and a class whose own rescheduleBackoff raises is retried on
  the row's policy instead of ending the worker's loop.

Measured peak RSS: 220 MB (one Database, one job at a time).
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.monitor import sweep_timed_out_jobs
from hyperdjango.jobs.pj import Worker
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.retry_strategies import (
    DEFAULT_RETRY_BACKOFF,
    MAX_ATTEMPTS_CEILING,
    RETRY_BACKOFF_CEILING,
    RETRY_DELAY_CEILING_SECONDS,
    calculate_retry_delay,
    calculate_retry_from_job,
    check_retry_policy,
)

from .dxe_jobs import FailJob
from .utils.claims import claim_once

pytestmark = pytest.mark.asyncio

FAIL = "pyjobby_tests.dxe_jobs.FailJob"

#: calculate_retry_delay's jitter: uniform(0, min(delay * 0.1, 5)).
JITTER = 0.1

#: The wait the retry statement wrote, on the database clock: run_at and
#: updated_at are both that statement's now().
_SCHEDULED_WAIT_SQL = """
    SELECT state, error_count,
           EXTRACT(EPOCH FROM (run_at - updated_at))::float8 AS wait
      FROM jorb WHERE id = $1
"""


@pytest_asyncio.fixture
async def worker(
    database: Database, installed_schema: str, worker_params: dict[str, Any]
) -> AsyncIterator[Worker]:
    """A Worker on the test's Database with no claim loop: the test hands
    it one claimed row at a time (``_process``), as the run loop would."""
    system = Worker(database_url=installed_schema, database=database, **worker_params)
    try:
        yield system
    finally:
        system.stop = True
        if system._threads is not None:
            system._threads.shutdown(wait=True)


async def fail_once(worker: Worker, client: JobClient, queue: str, job_id: int):
    """Claim ``job_id`` and drive its (failing) attempt through the worker."""
    claimed = await claim_once(client.db, queue)
    assert claimed is not None and claimed["id"] == job_id
    await worker._process(dict(claimed))


def within_jitter(wait: float, base: float) -> bool:
    return base <= wait <= base * (1 + JITTER) + 1e-6


class TestStoredAsGiven:
    async def test_the_columns_are_double_precision(self, db_pool):
        rows = await db_pool.query(
            """SELECT column_name, data_type FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'jorb'
                  AND column_name IN ('retry_delay_seconds', 'max_retry_delay_seconds',
                                      'retry_backoff')"""
        )
        assert {r["column_name"]: r["data_type"] for r in rows} == {
            "retry_delay_seconds": "double precision",
            "max_retry_delay_seconds": "double precision",
            "retry_backoff": "double precision",
        }

    async def test_every_surface_stores_the_fraction(
        self, database: Database, job_client: JobClient, unique_queue
    ):
        queue = JobQueue(database, name=unique_queue)
        ids = [
            await job_client.enqueue(
                FAIL,
                queue=unique_queue,
                retry_delay_seconds=0.05,
                max_retry_delay_seconds=2.5,
                retry_backoff=1.5,
            ),
            *await job_client.enqueue_batch(
                [(FAIL, {})],
                queue=unique_queue,
                retry_delay_seconds=0.05,
                max_retry_delay_seconds=2.5,
                retry_backoff=1.5,
            ),
            await queue.enqueue(FailJob, retry_delay_seconds=0.05, retry_backoff=1.5),
            *await queue.enqueue_many(
                FailJob, [{}], retry_delay_seconds=0.05, retry_backoff=1.5
            ),
        ]
        rows = await database.query(
            "SELECT id, retry_delay_seconds, max_retry_delay_seconds, retry_backoff "
            "FROM jorb WHERE id = ANY($1::bigint[]) ORDER BY id",
            ids,
        )
        assert [r["retry_delay_seconds"] for r in rows] == [0.05] * 4
        assert [r["retry_backoff"] for r in rows] == [1.5] * 4
        assert [r["max_retry_delay_seconds"] for r in rows[:2]] == [2.5, 2.5]

    async def test_an_enqueue_without_them_keeps_the_old_policy(
        self, worker: Worker, job_client: JobClient, db_pool, unique_queue
    ):
        """Unnamed, the columns stay NULL at enqueue (the class has none
        declared either), and the worker that runs the job resolves them to
        the engine defaults -- stamped on the row as the attempt starts."""
        job_id = await job_client.enqueue(FAIL, queue=unique_queue)
        sql = (
            "SELECT retry_delay_seconds, max_retry_delay_seconds, retry_backoff "
            "FROM jorb WHERE id = $1"
        )
        assert dict(await db_pool.query_one(sql, job_id)) == {
            "retry_delay_seconds": None,
            "max_retry_delay_seconds": None,
            "retry_backoff": None,
        }
        await fail_once(worker, job_client, unique_queue, job_id)
        assert dict(await db_pool.query_one(sql, job_id)) == {
            "retry_delay_seconds": 1.0,
            "max_retry_delay_seconds": 3600.0,
            "retry_backoff": DEFAULT_RETRY_BACKOFF,
        }
        assert DEFAULT_RETRY_BACKOFF == 2.0


class TestScheduledThatFarOut:
    async def test_a_50ms_retry_is_scheduled_50ms_after_the_failure(
        self, worker: Worker, job_client: JobClient, db_pool, unique_queue
    ):
        job_id = await job_client.enqueue(
            FAIL, queue=unique_queue, max_attempts=3, retry_delay_seconds=0.05
        )
        await fail_once(worker, job_client, unique_queue, job_id)
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 1)
        assert within_jitter(row["wait"], 0.05), row["wait"]

    async def test_the_backoff_multiplier_grows_the_wait(
        self, worker: Worker, job_client: JobClient, db_pool, unique_queue
    ):
        job_id = await job_client.enqueue(
            FAIL,
            queue=unique_queue,
            max_attempts=6,
            retry_delay_seconds=0.05,
            retry_backoff=3.0,
        )
        # Two failures already spent: this attempt is the third, whose retry
        # waits initial * backoff ** 2.
        await db_pool.execute("UPDATE jorb SET error_count = 2 WHERE id = $1", job_id)
        await fail_once(worker, job_client, unique_queue, job_id)
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 3)
        assert within_jitter(row["wait"], 0.05 * 3.0**2), row["wait"]

    async def test_the_monitors_timeout_retry_reads_the_multiplier(
        self, job_client: JobClient, db_pool, unique_queue
    ):
        job_id = await job_client.enqueue(
            FAIL,
            queue=unique_queue,
            max_attempts=6,
            retry_delay_seconds=0.05,
            retry_backoff=3.0,
            timeout_seconds=1,
        )
        claimed = await claim_once(db_pool, unique_queue)
        assert claimed is not None and claimed["id"] == job_id
        await db_pool.execute(
            "UPDATE jorb SET state = 'running', error_count = 2, "
            "timeout_at = now() - interval '1 second' WHERE id = $1",
            job_id,
        )
        assert await sweep_timed_out_jobs(db_pool) == 1
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 3)
        assert within_jitter(row["wait"], 0.05 * 3.0**2), row["wait"]

    async def test_the_strategies_compute_from_the_row(self):
        row = {
            "retry_strategy": "exponential",
            "retry_delay_seconds": 0.05,
            "max_retry_delay_seconds": 3600.0,
            "retry_backoff": 3.0,
        }
        assert within_jitter(calculate_retry_from_job(row, 3).total_seconds(), 0.45)
        # A row without the column (a projection) is the default multiplier.
        legacy = {k: v for k, v in row.items() if k != "retry_backoff"}
        assert within_jitter(calculate_retry_from_job(legacy, 3).total_seconds(), 0.2)
        # The other strategies do not read it.
        linear = {**row, "retry_strategy": "linear"}
        assert within_jitter(calculate_retry_from_job(linear, 3).total_seconds(), 0.15)


#: (option, value, error class, words the refusal must carry)
_REFUSED: tuple[tuple[str, float | bool, type[Exception], str], ...] = (
    ("retry_delay_seconds", -0.5, ValueError, "retry_delay_seconds"),
    ("retry_delay_seconds", math.nan, ValueError, "retry_delay_seconds"),
    ("retry_delay_seconds", math.inf, ValueError, "retry_delay_seconds"),
    ("retry_delay_seconds", True, TypeError, "retry_delay_seconds"),
    ("max_retry_delay_seconds", -1.0, ValueError, "max_retry_delay_seconds"),
    ("max_retry_delay_seconds", math.inf, ValueError, "max_retry_delay_seconds"),
    ("retry_backoff", 0.5, ValueError, "retry_backoff"),
    ("retry_backoff", math.nan, ValueError, "retry_backoff"),
    ("retry_backoff", math.inf, ValueError, "retry_backoff"),
    # above the ceilings: each of these once reached a retry and raised
    # OverflowError there -- in the worker's failure path, or the monitor's
    # timeout sweep -- instead of here
    ("retry_delay_seconds", 1e15, ValueError, "retry_delay_seconds"),
    ("retry_delay_seconds", 10**400, ValueError, "retry_delay_seconds"),
    ("max_retry_delay_seconds", 1e15, ValueError, "max_retry_delay_seconds"),
    ("retry_backoff", 1e200, ValueError, "retry_backoff"),
    ("retry_backoff", 10**400, ValueError, "retry_backoff"),
    ("max_attempts", -1, ValueError, "max_attempts"),
    ("max_attempts", MAX_ATTEMPTS_CEILING + 1, ValueError, "max_attempts"),
    ("max_attempts", True, TypeError, "max_attempts"),
)


class TestRefusedByName:
    @pytest.mark.parametrize(("option", "value", "error", "named"), _REFUSED)
    async def test_enqueue_refuses_and_writes_nothing(
        self, job_client: JobClient, db_pool, unique_queue, option, value, error, named
    ):
        with pytest.raises(error, match=named):
            await job_client.enqueue(FAIL, queue=unique_queue, **{option: value})
        with pytest.raises(error, match=named):
            await job_client.enqueue_batch(
                [(FAIL, {})], queue=unique_queue, **{option: value}
            )
        written: int = await db_pool.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
        )
        assert written == 0

    async def test_the_bounds_themselves(self):
        assert check_retry_policy(0, 0, 1).retry_delay_seconds == 0.0
        assert check_retry_policy(0.05, 2, 1).retry_backoff == 1.0
        at_ceiling = check_retry_policy(
            RETRY_DELAY_CEILING_SECONDS,
            RETRY_DELAY_CEILING_SECONDS,
            RETRY_BACKOFF_CEILING,
        )
        assert at_ceiling.max_retry_delay_seconds == RETRY_DELAY_CEILING_SECONDS
        assert at_ceiling.retry_backoff == RETRY_BACKOFF_CEILING

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("retry_delay_seconds", -1.0),
            ("max_retry_delay_seconds", -1.0),
            ("retry_backoff", 0.5),
        ],
    )
    async def test_the_table_refuses_any_other_writer(
        self, db_pool, unique_queue, column, value
    ):
        with pytest.raises(IntegrityError):
            await db_pool.execute(
                f"INSERT INTO jorb (job_name, kwargs, queue, {column}) "
                "VALUES ($1, '{}'::jsonb, $2, $3)",
                FAIL,
                unique_queue,
                value,
            )


#: A row an enqueue would refuse, written by hand: the table's CHECKs hold
#: only the lower bounds, so the worker and the monitor must survive it.
_HAND_WRITTEN_POLICY_SQL = """
    UPDATE jorb SET retry_delay_seconds = 1e15, max_retry_delay_seconds = 1e15,
                    retry_backoff = 1e200
     WHERE id = $1
"""


class TestSaturating:
    async def test_no_attempt_number_overflows_the_calculation(self):
        """2.0 ** 1024 overflows a float: the default backoff with a budget
        past 1024 once raised OverflowError at attempt 1025."""
        for strategy in ("exponential", "fibonacci", "quadratic", "linear", "fixed"):
            delay = calculate_retry_delay(
                1025, strategy=strategy, initial_delay=1.0, max_delay=3600.0
            )
            assert 0 < delay.total_seconds() <= 3600.0, strategy
        huge = calculate_retry_delay(10**9, "fibonacci", 1.0, 3600.0)
        assert huge.total_seconds() == 3600.0

    async def test_a_hand_written_row_saturates_at_the_ceiling(self):
        """No policy a row can hold makes timedelta raise: a delay past a
        year waits a year, a NaN backoff waits the ceiling."""
        row = {
            "retry_strategy": "exponential",
            "retry_delay_seconds": 1e15,
            "max_retry_delay_seconds": 1e15,
            "retry_backoff": 1e200,
        }
        for attempt in (1, 3, 2000):
            seconds = calculate_retry_from_job(row, attempt).total_seconds()
            assert seconds == RETRY_DELAY_CEILING_SECONDS
        nan_backoff = {**row, "retry_delay_seconds": 1.0, "retry_backoff": math.nan}
        assert (
            calculate_retry_from_job(nan_backoff, 3).total_seconds()
            == RETRY_DELAY_CEILING_SECONDS
        )

    async def test_the_worker_retries_a_row_whose_policy_was_written_by_hand(
        self, worker: Worker, job_client: JobClient, db_pool, unique_queue
    ):
        """The failure path once raised OverflowError out of Worker.run,
        killing the worker thread with the row left running."""
        job_id = await job_client.enqueue(FAIL, queue=unique_queue, max_attempts=5)
        await db_pool.execute(_HAND_WRITTEN_POLICY_SQL, job_id)
        await db_pool.execute("UPDATE jorb SET error_count = 2 WHERE id = $1", job_id)
        await fail_once(worker, job_client, unique_queue, job_id)
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 3)
        assert row["wait"] == pytest.approx(RETRY_DELAY_CEILING_SECONDS, rel=1e-6)

    async def test_the_monitor_retries_a_row_whose_policy_was_written_by_hand(
        self, job_client: JobClient, db_pool, unique_queue
    ):
        """The timeout handler raised the same OverflowError, rolling back
        the sweep's whole batch on every cycle."""
        job_id = await job_client.enqueue(
            FAIL, queue=unique_queue, max_attempts=5, timeout_seconds=1
        )
        claimed = await claim_once(db_pool, unique_queue)
        assert claimed is not None and claimed["id"] == job_id
        await db_pool.execute(_HAND_WRITTEN_POLICY_SQL, job_id)
        await db_pool.execute(
            "UPDATE jorb SET state = 'running', error_count = 2, "
            "timeout_at = now() - interval '1 second' WHERE id = $1",
            job_id,
        )
        assert await sweep_timed_out_jobs(db_pool) == 1
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 3)

    async def test_a_raising_backoff_override_still_records_the_retry(
        self, worker: Worker, job_client: JobClient, db_pool, unique_queue
    ):
        """A class's own rescheduleBackoff that raises is replaced by the
        row's policy; the worker records the retry and lives on."""
        job_id = await job_client.enqueue(
            "pyjobby_tests.dxe_jobs.BrokenBackoffJob",
            queue=unique_queue,
            max_attempts=3,
            retry_delay_seconds=0.05,
        )
        await fail_once(worker, job_client, unique_queue, job_id)
        row = await db_pool.query_one(_SCHEDULED_WAIT_SQL, job_id)
        assert (row["state"], row["error_count"]) == ("queued", 1)
        assert within_jitter(row["wait"], 0.05), row["wait"]
