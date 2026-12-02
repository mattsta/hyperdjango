"""A job runs in the tenant and the trace it was enqueued under.

The enqueue records the enqueuing code's tenant (``get_tenant()``, or
``tenant=``) and its span's ``traceparent`` in the row's ``tenant_*``
and ``trace`` columns; the
worker runs the job in a context with that tenant active and that span as
its parent (``hyperdjango.jobs.pj._job_context``). Both job shapes are held -- an
async job (run on the worker's loop) and a sync one (run on a job thread,
which copies the task's context) -- because they reach the job's code by
different routes.
"""

from __future__ import annotations

import pytest
from hyperdjango.db import IntegrityError
from hyperdjango.jobs import Job
from hyperdjango.telemetry.context import current
from hyperdjango.telemetry.context import set as set_span
from hyperdjango.telemetry.w3c import parse_traceparent
from hyperdjango.tenancy import TenantKind, TenantRef, get_tenant, tenant_context

from .conftest import wait_for_job_state

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def _seen() -> dict[str, object]:
    tenant = get_tenant()
    span = current()
    return {
        "tenant": None if tenant is None else tenant.as_row(),
        "trace_id": None if span is None else span.trace_id_hex,
    }


class SeesItsContextAsync(Job):
    async def task(self) -> dict[str, object]:
        return _seen()


class SeesItsContextSync(Job):
    def task(self) -> dict[str, object]:
        return _seen()


JOBS = (
    "pyjobby_tests.test_job_context.SeesItsContextAsync",
    "pyjobby_tests.test_job_context.SeesItsContextSync",
)


TENANT_COLUMNS_SQL = (
    "SELECT tenant_kind, tenant_id, tenant_hierarchy, tenant_slug, trace,"
    " admin_data FROM jorb WHERE id = $1"
)


@pytest.mark.parametrize("job_name", JOBS)
async def test_a_job_runs_in_its_enqueuers_tenant_and_trace(
    client, live_worker, unique_queue, job_name
):
    await live_worker()
    ref = TenantRef(42, (7,), TenantKind.ORGANIZATION, "acme")
    parent = parse_traceparent(TRACEPARENT)
    assert parent is not None
    token = set_span(parent)
    try:
        with tenant_context(42, (7,), TenantKind.ORGANIZATION, "acme"):
            job_id = await client.enqueue(job_name, queue=unique_queue)
    finally:
        token.var.reset(token)

    row = await wait_for_job_state(client.db, job_id, ("finished",))
    stored = await client.db.query_one(TENANT_COLUMNS_SQL, job_id)
    assert (
        stored["tenant_kind"],
        stored["tenant_id"],
        stored["tenant_hierarchy"],
        stored["tenant_slug"],
    ) == ("org", 42, [7], "acme")
    assert stored["trace"].split("-")[1] == parent.trace_id_hex
    assert stored["admin_data"] == {}
    assert row["result"] == {"tenant": ref.as_row(), "trace_id": parent.trace_id_hex}


@pytest.mark.parametrize("job_name", JOBS)
async def test_tenant_none_runs_the_job_unscoped(
    client, live_worker, unique_queue, job_name
):
    await live_worker()
    with tenant_context(42):
        job_id = await client.enqueue(job_name, queue=unique_queue, tenant=None)
    row = await wait_for_job_state(client.db, job_id, ("finished",))
    stored = await client.db.query_one(TENANT_COLUMNS_SQL, job_id)
    assert (
        stored["tenant_kind"],
        stored["tenant_id"],
        stored["tenant_hierarchy"],
        stored["tenant_slug"],
        stored["trace"],
    ) == (None, None, [], "", None)
    assert row["result"] == {"tenant": None, "trace_id": None}


async def test_a_named_tenant_wins_over_the_enqueuers(
    client, live_worker, unique_queue
):
    await live_worker()
    named = TenantRef(9, (), TenantKind.TEAM, "blue")
    with tenant_context(42):
        job_id = await client.enqueue(JOBS[0], queue=unique_queue, tenant=named)
    row = await wait_for_job_state(client.db, job_id, ("finished",))
    assert row["result"]["tenant"] == named.as_row()


@pytest.mark.parametrize("job_name", JOBS)
async def test_the_worker_reads_the_tenant_and_trace_from_the_columns(
    client, live_worker, unique_queue, job_name
):
    """The columns are the whole contract: a row whose tenant and trace were
    written to them by another writer runs in exactly that tenant and under
    exactly that span, whatever its admin_data says."""
    ref = TenantRef(77, (1, 2), TenantKind.PROJECT, "p")
    job_id = await client.enqueue(
        job_name,
        queue=unique_queue,
        tenant=None,
        admin_data={"tenant": {"tenant_id": 5}, "trace": "not-a-traceparent"},
    )
    await client.db.execute(
        "UPDATE jorb SET tenant_kind = $2, tenant_id = $3, tenant_hierarchy = $4,"
        " tenant_slug = $5, trace = $6 WHERE id = $1",
        job_id,
        *ref.as_columns().as_params(),
        TRACEPARENT,
    )
    await live_worker()
    row = await wait_for_job_state(client.db, job_id, ("finished",))
    assert row["result"] == {
        "tenant": ref.as_row(),
        "trace_id": TRACEPARENT.split("-")[1],
    }


async def test_admin_data_is_the_callers_whatever_its_keys(client, unique_queue):
    """``tenant`` and ``trace`` are ordinary annotation keys now: stored as
    given, and nothing the enqueue derives from them."""
    annotations = {"tenant": 1, "trace": "x"}
    job_id = await client.enqueue(
        JOBS[0], queue=unique_queue, tenant=None, admin_data=annotations
    )
    stored = await client.db.query_one(TENANT_COLUMNS_SQL, job_id)
    assert stored["admin_data"] == annotations
    assert (stored["tenant_kind"], stored["tenant_id"], stored["trace"]) == (
        None,
        None,
        None,
    )
    with pytest.raises(TypeError, match="tenant= takes"):
        await client.enqueue(JOBS[0], queue=unique_queue, tenant=42)


@pytest.mark.parametrize(
    ("assignment", "values"),
    [
        ("tenant_kind = $2", ("org",)),
        ("tenant_id = $2", (42,)),
    ],
)
async def test_a_half_set_tenant_is_refused_by_the_table(
    client, unique_queue, assignment, values
):
    """A tenant is a kind AND an id or neither (jorb_tenant_pair): a row the
    worker could only guess a tenant for cannot be written, by any writer."""
    job_id = await client.enqueue(JOBS[0], queue=unique_queue, tenant=None)
    with pytest.raises(IntegrityError, match="jorb_tenant_pair"):
        await client.db.execute(
            f"UPDATE jorb SET {assignment} WHERE id = $1", job_id, *values
        )


async def test_an_unknown_tenant_kind_is_refused_by_the_table(client, unique_queue):
    """The kind column is held to TenantKind's values by its enum CHECK."""
    job_id = await client.enqueue(JOBS[0], queue=unique_queue, tenant=None)
    with pytest.raises(IntegrityError):
        await client.db.execute(
            "UPDATE jorb SET tenant_kind = 'galaxy', tenant_id = 1 WHERE id = $1",
            job_id,
        )


async def test_tenant_is_an_enqueue_option_not_a_job_argument(client, unique_queue):
    """``tenant=`` is the platform's one spelling for the tenant work runs
    inside (tasks take the same), so it is an enqueue option: a value that is
    not a TenantRef or None is refused by name, never handed to the job."""
    with pytest.raises(TypeError, match="tenant= takes"):
        await client.enqueue(JOBS[0], queue=unique_queue, tenant="acme")
