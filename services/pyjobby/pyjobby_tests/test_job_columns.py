"""Every fact the engine acts on is written to its own column, on every path.

The tenant a job runs inside, the trace it continues, and the result, retry
and timeout policy the worker and the monitor read are typed columns of
``jorb`` (see ``hyperdjango/jobs/models.py`` Job), never keys of
``admin_data``, which is the caller's free-form annotations and nothing else.
These tests hold that for each way a row comes to exist -- a plain enqueue,
one inside the caller's transaction, an identified one, a debounced one, a
batch, a fork and a schedule's firing -- so a writer that forgot a column, or
put a fact back into the json, fails here by name.

Peak RSS: about 200 MB (the pyjobby fixture stack); every input is one row.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import db
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.telemetry.context import set as set_span
from hyperdjango.telemetry.w3c import parse_traceparent
from hyperdjango.tenancy import TenantColumns, TenantKind, TenantRef, tenant_context

pytestmark = pytest.mark.asyncio

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
TRACE_ID = TRACEPARENT.split("-")[1]

#: The tenant every enqueue below runs under.
TENANT = TenantRef(42, (7, 9), TenantKind.ORGANIZATION, "acme")

#: The policy every client enqueue below asks for, by option name -- each one
#: a non-default value, so a writer that dropped it is caught.
POLICY: frozendict[str, str | int | bool] = frozendict(
    {
        "save_result": False,
        "retry_strategy": "linear",
        "max_attempts": 4,
        "retry_delay_seconds": 3,
        "max_retry_delay_seconds": 90,
        "timeout_seconds": 45,
        "on_timeout": "fail",
    }
)

#: The caller's annotations, which must come back exactly as given.
ANNOTATIONS: frozendict[str, str] = frozendict({"note": "the caller's own"})

COLUMNS_SQL = """
    SELECT tenant_kind, tenant_id, tenant_hierarchy, tenant_slug, trace,
           save_result, use_result_from, retry_strategy, max_attempts,
           retry_delay_seconds, max_retry_delay_seconds, timeout_seconds, on_timeout,
           idempotent, schedule_id, scheduled_at, admin_data
      FROM jorb WHERE id = $1
"""


async def _columns(database: Database, job_id: int) -> dict[str, Any]:
    row = await database.query_one(COLUMNS_SQL, job_id)
    assert row is not None, f"job {job_id} was not written"
    return dict(row)


def _assert_tenant_and_trace(row: dict[str, Any]) -> None:
    stored = TenantColumns.stored(
        row["tenant_kind"],
        row["tenant_id"],
        row["tenant_hierarchy"],
        row["tenant_slug"],
    )
    assert stored.ref() == TENANT, row
    assert row["trace"] is not None and row["trace"].split("-")[1] == TRACE_ID, row


def _assert_policy(row: dict[str, Any], upstream: int) -> None:
    for name, value in POLICY.items():
        assert row[name] == value, (name, row)
    assert row["use_result_from"] == upstream, row
    assert row["idempotent"] is True, row
    assert row["admin_data"] == dict(ANNOTATIONS), row


@contextmanager
def _in_tenant_and_span() -> Iterator[None]:
    """The tenant and the span every enqueue below is made inside."""
    parent = parse_traceparent(TRACEPARENT)
    assert parent is not None
    token = set_span(parent)
    try:
        with tenant_context(
            TENANT.tenant_id, TENANT.hierarchy, TENANT.kind, TENANT.slug
        ):
            yield
    finally:
        token.var.reset(token)


async def _upstream(client: JobClient, queue: str) -> int:
    return await client.enqueue("x.Upstream", queue=queue, tenant=None)


async def test_a_plain_enqueue_writes_every_column(client, unique_queue):
    upstream = await _upstream(client, unique_queue)
    with _in_tenant_and_span():
        job_id = await client.enqueue(
            "x.Plain",
            queue=unique_queue,
            use_result_from=upstream,
            admin_data=dict(ANNOTATIONS),
            **POLICY,
        )
    row = await _columns(client.db, job_id)
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)


async def test_an_enqueue_in_the_callers_transaction_writes_every_column(
    client, unique_queue
):
    upstream = await _upstream(client, unique_queue)
    with _in_tenant_and_span():
        async with client.db.transaction():
            job_id = await client.enqueue(
                "x.Outbox",
                queue=unique_queue,
                use_result_from=upstream,
                admin_data=dict(ANNOTATIONS),
                **POLICY,
            )
    row = await _columns(client.db, job_id)
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)


async def test_an_identified_enqueue_writes_every_column(client, unique_queue):
    upstream = await _upstream(client, unique_queue)
    with _in_tenant_and_span():
        job_id, created = await client.enqueue_identified(
            "x.Identified",
            idempotency_key=f"columns:{unique_queue}",
            queue=unique_queue,
            use_result_from=upstream,
            admin_data=dict(ANNOTATIONS),
            **POLICY,
        )
    assert created
    row = await _columns(client.db, job_id)
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)


async def test_a_debounced_enqueue_writes_every_column(client, unique_queue):
    upstream = await _upstream(client, unique_queue)
    with _in_tenant_and_span():
        job_id, created = await client.debounce(
            "x.Debounced",
            key=f"columns:{unique_queue}",
            period_seconds=600,
            queue=unique_queue,
            use_result_from=upstream,
            admin_data=dict(ANNOTATIONS),
            **POLICY,
        )
    assert created
    row = await _columns(client.db, job_id)
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)


async def test_a_batch_writes_every_column_of_every_row(client, unique_queue):
    """The batch binds one array per column, and the tenant hierarchy is an
    array per row -- the one column the batch spells differently -- so rows
    with different hierarchies are the case that matters."""
    upstream = await _upstream(client, unique_queue)
    other = TenantRef(5, (), TenantKind.TEAM, "")
    with _in_tenant_and_span():
        first, second = await client.enqueue_batch(
            [
                ("x.BatchA", {"n": 1}),
                ("x.BatchB", {"n": 2}, {"tenant": other}),
            ],
            queue=unique_queue,
            use_result_from=upstream,
            admin_data=dict(ANNOTATIONS),
            **POLICY,
        )
    row = await _columns(client.db, first)
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)
    row = await _columns(client.db, second)
    assert (
        TenantColumns.stored(
            row["tenant_kind"],
            row["tenant_id"],
            row["tenant_hierarchy"],
            row["tenant_slug"],
        ).ref()
        == other
    )
    _assert_policy(row, upstream)


async def test_a_fork_carries_every_column(client, unique_queue):
    upstream = await _upstream(client, unique_queue)
    with _in_tenant_and_span():
        source = await client.enqueue(
            "x.Forked",
            queue=unique_queue,
            use_result_from=upstream,
            admin_data=dict(ANNOTATIONS),
            **POLICY,
        )
    fork = await db.fork_job(client.db, source)
    row = await _columns(client.db, fork["job_id"])
    _assert_tenant_and_trace(row)
    _assert_policy(row, upstream)
    origin = await client.db.query_one(
        "SELECT fork_from_step, fork_steps_copied FROM jorb WHERE id = $1",
        fork["job_id"],
    )
    assert (origin["fork_from_step"], origin["fork_steps_copied"]) == (1, 0)


async def test_a_schedules_firing_writes_the_columns(db_pool):
    """A schedule names no retry or result policy of its own, so its job gets
    the platform's -- written to the columns, not left to a reader's default
    -- the trace of the context that fired it, and the SCHEDULE's tenant:
    never whatever tenant the firing thread happens to be in (here, another
    one)."""
    kind, tenant_id, hierarchy, slug = TenantColumns.of(TENANT).as_params()
    schedule_id = await db_pool.query_val(
        """INSERT INTO jorb_schedule
               (name, job_name, cron, next_run_at,
                tenant_kind, tenant_id, tenant_hierarchy, tenant_slug)
           VALUES ($1, 'x.Scheduled', '* * * * *', now(), $2, $3, $4, $5)
           RETURNING id""",
        f"columns-{datetime.now(UTC).timestamp()}",
        kind,
        tenant_id,
        hierarchy,
        slug,
    )
    schedule = await db_pool.query_one(
        "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
    )
    worker = Scheduler(db_pool, scheduler_interval_seconds=0.05)
    parent = parse_traceparent(TRACEPARENT)
    assert parent is not None
    token = set_span(parent)
    try:
        with tenant_context(TENANT.tenant_id + 1000, (), TENANT.kind, "elsewhere"):
            job_id = await worker.create_scheduled_job(
                dict(schedule), datetime.now(UTC), jitter_seconds=0
            )
    finally:
        token.var.reset(token)
    assert job_id is not None
    row = await _columns(db_pool, job_id)
    _assert_tenant_and_trace(row)
    assert (
        row["save_result"],
        row["use_result_from"],
        row["retry_strategy"],
        row["max_attempts"],
        row["retry_delay_seconds"],
        row["max_retry_delay_seconds"],
        row["timeout_seconds"],
        row["on_timeout"],
        # A schedule names no retry option: NULL, so the job class's declared
        # policy (else the worker's default) applies when it runs, as for any
        # enqueue that names none.
    ) == (True, None, None, None, None, None, None, "retry")
    # Which firing made it: the schedule and its tick, as columns; nothing
    # of the schedule's in admin_data.
    assert row["schedule_id"] == schedule["id"]
    assert row["scheduled_at"] is not None
    assert row["admin_data"] == {}


async def test_an_unscoped_enqueue_outside_a_span_writes_the_empty_columns(
    client, unique_queue
):
    job_id = await client.enqueue("x.Plain", queue=unique_queue, tenant=None)
    row = await _columns(client.db, job_id)
    assert (
        row["tenant_kind"],
        row["tenant_id"],
        row["tenant_hierarchy"],
        row["tenant_slug"],
        row["trace"],
        row["admin_data"],
    ) == (None, None, [], "", None, {})
