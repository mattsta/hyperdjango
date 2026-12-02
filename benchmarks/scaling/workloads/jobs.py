"""The job engine's per-job database paths: enqueue, claim, and the by-id
transitions a claimed job runs through.

``jobs_enqueue``
    16 enqueues, one statement and one transaction each, the way an
    application's request thread enqueues: ``JobClient.build_enqueue_row``,
    ``enqueue_statement`` (the bare INSERT for an untagged job) and the
    INSERT itself on this thread's connection

``jobs_claim``
    16 claims through the worker's own claim statement (``jorb_claim()``,
    ``FOR UPDATE SKIP LOCKED`` over the partial index of claimable rows), one
    at a time as a worker claims, after one statement seeds them

``jobs_transitions``
    16 jobs through the worker's lifecycle on the primary key: claim, then
    ``claimed -> running`` (``STMTS["run"]``) and ``running -> finished``
    (``STMTS["finished"]``, epoch-fenced, the result bound through
    ``dxe.nullable_jsonb``) -- the history trigger's row per transition
    included

Each thread enqueues into and claims from a queue of its own, so what the
curve watches is the per-job path through the engine and the driver rather
than claimers taking turns on one queue's rows -- the claim lock and the
commit lock under contention are ``hyper jobs bench claim`` /
``hyper jobs bench enqueue``'s. What threads share is what production shares:
one ``Database`` and its pool, and the statements' text.

The job tables are installed (``hyperdjango.jobs.schema.install``, idempotent)
in a schema of their own, ``scale_jobs``, in the database the runner is given;
each workload's teardown deletes the rows its queues hold.
"""

import asyncio
import os
from collections.abc import Callable

from hyperdjango._hyperdjango_native import _db_release_thread_conn

from benchmarks.scaling.core import at_thread_end
from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.database import Database
from hyperdjango.jobs import dxe, schema
from hyperdjango.jobs.client import JobClient, enqueue_statement
from hyperdjango.jobs.pj import STMTS

#: Jobs per call: enough that a call is mostly round trips, not the loop's
#: run_until_complete.
_BATCH = 16
_SCHEMA = "scale_jobs"
_QUEUE_PREFIX = "scale_jobs_"
_JOB_NAME = "benchmarks.scaling.jobs.Job"
_CAPABILITIES = ["bench"]

_ENQUEUE_COVERS = ("hyperdjango/jobs/client.py", "hyperdjango/database.py")
_CLAIM_COVERS = ("hyperdjango/jobs/pj.py", "hyperdjango/database.py")
_TRANSITION_COVERS = (
    "hyperdjango/jobs/pj.py",
    "hyperdjango/jobs/dxe.py",
    "hyperdjango/database.py",
)

#: ``_BATCH`` claimable jobs on one queue, in one statement.
_SEED_SQL = """
    INSERT INTO jorb (job_name, kwargs, queue, priority)
    SELECT $1, '{}'::jsonb, $2, 100 FROM generate_series(1, $3::int)
"""

#: The one Database every thread's work runs on, opened by ``_setup``.
_JOBS_DB: list[Database] = []


def _url() -> str:
    # env-boundary: a benchmark points at whatever database the operator
    # gives it; there is no suite locator here.
    return os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")


def _setup() -> None:
    """Open one pool wide enough for the whole curve (each measured thread
    pins a connection for its life) on the ``scale_jobs`` schema, and install
    the job tables there. Idempotent: the three workloads share it."""
    if _JOBS_DB:
        return

    async def run() -> None:
        plain = Database(_url(), max_size=2)
        await plain.connect()
        try:
            await plain.execute(f"CREATE SCHEMA IF NOT EXISTS {_SCHEMA}")
        finally:
            await plain.disconnect()
        db = Database(_url(), max_size=56, search_path=_SCHEMA)
        await db.connect()
        await schema.install(db)
        _JOBS_DB.append(db)

    asyncio.run(run())


def _teardown() -> None:
    """Delete what the workload's queues hold (their history follows by
    cascade); the tables stay for the next workload."""

    async def run() -> None:
        await _JOBS_DB[0].execute(
            "DELETE FROM jorb WHERE queue LIKE $1", f"{_QUEUE_PREFIX}%"
        )

    asyncio.run(run())


def _thread_loop(db: Database) -> asyncio.AbstractEventLoop:
    """This thread's own loop, and the connection the thread pins on its
    first statement handed back when its point ends -- a measured thread
    pins one for its life, and the threads of every point after this one
    would otherwise find the pool's connections all held by finished
    threads."""
    handle = db.pool_handle

    def release() -> None:
        _db_release_thread_conn(handle)

    at_thread_end(release)  # registered first, so run last: after the loop closes
    loop = asyncio.new_event_loop()
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    return loop


def make_jobs_enqueue(index: int) -> Callable[[int], None]:
    db = _JOBS_DB[0]
    loop = _thread_loop(db)
    queue = own_str(f"{_QUEUE_PREFIX}enqueue_{index}")
    name = own_str(_JOB_NAME)

    async def batch() -> None:
        for _ in range(_BATCH):
            sql, params = enqueue_statement(
                JobClient.build_enqueue_row(name, queue=queue)
            )
            await db.execute(sql, *params)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def _claim_args(index: int, queue: str) -> tuple[object, ...]:
    """The worker's claim arguments, in its own order (see ``STMTS["claim"]``):
    pid, host, queue, capabilities, priority ceiling, worker id, app version."""
    return (
        4000 + index,
        own_str("scaling-bench"),
        queue,
        list(_CAPABILITIES),
        1000,
        None,
        None,
    )


def make_jobs_claim(index: int) -> Callable[[int], None]:
    db = _JOBS_DB[0]
    loop = _thread_loop(db)
    queue = own_str(f"{_QUEUE_PREFIX}claim_{index}")
    name = own_str(_JOB_NAME)
    claim_sql = STMTS["claim"]
    args = _claim_args(index, queue)

    async def batch() -> None:
        await db.execute(_SEED_SQL, name, queue, _BATCH)
        for _ in range(_BATCH):
            claimed = await db.query(claim_sql, *args)
            assert claimed, f"nothing claimable on {queue}"

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_jobs_transitions(index: int) -> Callable[[int], None]:
    db = _JOBS_DB[0]
    loop = _thread_loop(db)
    queue = own_str(f"{_QUEUE_PREFIX}transitions_{index}")
    name = own_str(_JOB_NAME)
    claim_sql = STMTS["claim"]
    run_sql = STMTS["run"]
    finished_sql = STMTS["finished"]
    args = _claim_args(index, queue)

    async def batch() -> None:
        await db.execute(_SEED_SQL, name, queue, _BATCH)
        for n in range(_BATCH):
            claimed = await db.query(claim_sql, *args)
            job_id = claimed[0]["id"]
            epoch = claimed[0]["run_epoch"]
            started = await db.query_one(run_sql, job_id, epoch, None)
            assert started is not None, f"job {job_id} did not start"
            finished = await db.query_one(
                finished_sql, job_id, dxe.nullable_jsonb({"n": n}), epoch
            )
            assert finished is not None, f"job {job_id} did not finish"

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


@register
def _jobs_enqueue() -> ScalingWorkload:
    return ScalingWorkload(
        name="jobs_enqueue",
        area="jobs",
        make_work=make_jobs_enqueue,
        description=(
            "16 untagged enqueues, one transaction each: build_enqueue_row + "
            "enqueue_statement + the INSERT, on this thread's own queue"
        ),
        covers=_ENQUEUE_COVERS,
        ops_per_call=_BATCH,
        needs_database=True,
        setup=_setup,
        teardown=_teardown,
    )


@register
def _jobs_claim() -> ScalingWorkload:
    return ScalingWorkload(
        name="jobs_claim",
        area="jobs",
        make_work=make_jobs_claim,
        description=(
            "16 claims through the worker's jorb_claim() statement, one at a "
            "time, from this thread's own queue (one seeding INSERT per call)"
        ),
        covers=_CLAIM_COVERS,
        ops_per_call=_BATCH,
        needs_database=True,
        setup=_setup,
        teardown=_teardown,
    )


@register
def _jobs_transitions() -> ScalingWorkload:
    return ScalingWorkload(
        name="jobs_transitions",
        area="jobs",
        make_work=make_jobs_transitions,
        description=(
            "16 jobs claimed, then claimed->running and running->finished by "
            "id (epoch-fenced, result bound as jsonb), from this thread's own "
            "queue"
        ),
        covers=_TRANSITION_COVERS,
        ops_per_call=_BATCH,
        needs_database=True,
        setup=_setup,
        teardown=_teardown,
    )
