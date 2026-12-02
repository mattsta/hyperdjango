"""A durable step's started_at and finished_at are both the database's clock.

What was wrong: the worker stamped a step's ``started_at`` with its own clock
(``utc_now()`` when the step began) while the statement stamped
``finished_at`` with the database's ``now()``, so ``finished_at -
started_at`` -- the step's duration, as the admin and the step listing show
it -- subtracted across two clocks: off by the host's skew, by a whole moved
test clock, and, for a step inside ``transaction()``, finished at the
transaction's BEGIN, before the work it records.

What the fix is (``dxe`` STEP_STAMPS): the worker measures the span the step
ran on its monotonic clock and sends only that; the statement reads
``clock_timestamp()`` once, writes it as ``finished_at`` and the span before
it as ``started_at``.

Each test moves the platform's clock far forward or back, runs a real worker,
and proves both stamps sit between ``SELECT now()`` read before the enqueue
and after the finish, with the span the step really ran.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs.pj import Job
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock

from .conftest import wait_for_job_state

pytestmark = pytest.mark.asyncio

#: How far the platform's clock is moved: an instant written on it could never
#: be mistaken for one on the database's clock.
SHIFT = timedelta(days=30)

#: How long the second step blocks: its recorded span is at least this.
BLOCK_SECONDS = 0.2


class StampedStepsJob(Job):
    """Two durable steps, the second blocking for BLOCK_SECONDS."""

    async def task(self) -> dict[str, Any]:
        first = await self.step("first", lambda: {"n": 1})
        second = await self.step("second", self._block)
        return {"n": first["n"] + second["n"]}

    def _block(self) -> dict[str, Any]:
        time.sleep(BLOCK_SECONDS)
        return {"n": 2}


@contextmanager
def moved(direction: str) -> Iterator[ShiftedClock]:
    with shifted_wall_clock() as clock:
        if direction == "forward":
            clock.advance(SHIFT)
        else:
            clock.step_back(SHIFT)
        yield clock


async def db_now(database: Database) -> datetime:
    return await database.query_val("SELECT now()")


@pytest.mark.parametrize("direction", ["forward", "back"])
async def test_step_stamps_are_the_database_clock(
    direction, live_worker, unique_queue, db_pool
):
    await live_worker()
    before = await db_now(db_pool)
    with moved(direction):
        job_id = await db_pool.query_val(
            "INSERT INTO jorb (job_name, kwargs, queue) VALUES ($1, $2, $3) "
            "RETURNING id",
            "pyjobby_tests.test_step_stamps_database_clock.StampedStepsJob",
            {},
            unique_queue,
        )
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
    after = await db_now(db_pool)
    assert row["result"] == {"n": 3}

    steps = await db_pool.query(
        "SELECT name, started_at, finished_at FROM jorb_step "
        "WHERE job_id = $1 ORDER BY step_seq",
        job_id,
    )
    assert [s["name"] for s in steps] == ["first", "second"]
    for step in steps:
        assert before <= step["started_at"] <= step["finished_at"] <= after, (
            direction,
            before,
            step,
            after,
        )
    blocked = steps[1]["finished_at"] - steps[1]["started_at"]
    assert blocked >= timedelta(seconds=BLOCK_SECONDS), blocked
    assert steps[0]["finished_at"] <= steps[1]["started_at"]
