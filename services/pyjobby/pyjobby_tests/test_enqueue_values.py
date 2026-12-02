"""What an enqueue's job arguments and deferral may be.

- A job's arguments are JSONB and come back as themselves: an integer wider
  than 64 bits included, in the stored row AND in the task, and so is its
  result: the digits are kept, so the value is.
- Job arguments are keyword arguments; a positional one is refused.
- ``run_in_seconds`` defers by seconds from now, refused by name when it is not a
  finite number >= 0 or comes with ``run_at``; the typed ``@job`` enqueue
  takes it, and ``tenant``, like the client's.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest
from hyperdjango.jobs import Job, job
from hyperdjango.tenancy import TenantColumns, TenantKind, TenantRef

from .conftest import wait_for_job_state

OK = "pyjobby_tests.dxe_jobs.OkJob"


def wide() -> dict[str, int | list[int] | dict[str, int]]:
    """Integers past 64 bits, at the top level, in a list and in an object."""
    return {"n": 2**70, "m": [-(2**64), 2**63], "d": {"k": 10**30}}


type Wide = int | list[int] | dict[str, int]


class EchoesItsArguments(Job):
    def task(self, **kwargs: Wide) -> dict[str, Wide]:
        return kwargs


@job
class TypedJob(Job):
    def task(self, x: int) -> int:
        return x


async def test_a_wide_integer_round_trips_through_the_row_and_the_task(
    client, live_worker, unique_queue
):
    await live_worker()
    job_id = await client.enqueue(
        "pyjobby_tests.test_enqueue_values.EchoesItsArguments",
        queue=unique_queue,
        job_kwargs=wide(),
    )
    row = await wait_for_job_state(client.db, job_id, ("finished",))
    assert row["kwargs"] == wide()
    assert row["result"] == wide()
    assert type(row["result"]["n"]) is int


async def test_a_positional_job_argument_is_refused(client, unique_queue):
    with pytest.raises(TypeError):
        await client.enqueue(OK, 1, queue=unique_queue)


async def test_run_in_defers_from_now(client, unique_queue):
    job_id = await client.enqueue(OK, queue=unique_queue, run_in_seconds=3600)
    deferred = await client.db.query_val(
        "SELECT extract(epoch FROM run_at - now()) FROM jorb WHERE id = $1",
        job_id,
    )
    assert 3500 < float(deferred) <= 3600


@pytest.mark.parametrize(
    ("run_in_seconds", "error"),
    [
        (-1, ValueError),
        (math.nan, ValueError),
        (math.inf, ValueError),
        (1e300, ValueError),
        (True, TypeError),
        ("60", TypeError),
    ],
)
async def test_a_bad_run_in_is_refused_by_name(
    client, unique_queue, run_in_seconds, error
):
    with pytest.raises(error, match="run_in_seconds"):
        await client.enqueue(OK, queue=unique_queue, run_in_seconds=run_in_seconds)


async def test_run_in_with_run_at_is_refused(client, unique_queue):
    with pytest.raises(ValueError, match="pass one"):
        await client.enqueue(
            OK, queue=unique_queue, run_in_seconds=5, run_at=datetime.now(UTC)
        )


async def test_the_typed_enqueue_takes_run_in_and_in_tenant(client, unique_queue):
    ref = TenantRef(5, (), TenantKind.TEAM, "t")
    job_id = await TypedJob.enqueue(
        client, queue=unique_queue, x=1, run_in_seconds=600, tenant=ref
    )
    row = await client.db.query_one(
        "SELECT tenant_kind, tenant_id, tenant_hierarchy, tenant_slug,"
        " extract(epoch FROM run_at - now()) AS d FROM jorb WHERE id = $1",
        job_id,
    )
    stored = TenantColumns.stored(
        row["tenant_kind"],
        row["tenant_id"],
        row["tenant_hierarchy"],
        row["tenant_slug"],
    )
    assert stored.ref() == ref
    assert 500 < float(row["d"]) <= 600
