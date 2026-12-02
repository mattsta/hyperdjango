"""Running jobs, DAG runs and asset materializations inside a test, on its loop.

Dagster's ``execute_in_process`` / ``materialize`` and Airflow's ``dag.test()``,
with one difference that matters: nothing here is a stand-in. Every job is
enqueued with the engine's own statements, claimed by ``jorb_claim``, executed
by the worker's own ``_process`` (bindings, resources, stored results, the
attempt log, hooks) and recorded by its own outcome writes -- on the test's
database, on the CALLING event loop, with no worker thread, no registration and
no LISTEN (:meth:`~hyperdjango.jobs.pj.Worker.run_once`). The DAG gates,
mapping, branches, skips and child runs are the database's triggers, as in
production::

    from hyperdjango.jobs.testing import (
        drive_inline, materialize_inline, run_dag_inline, run_inline,
    )

    total = await run_inline(SumOrders, day="2026-11-01")
    run = await run_dag_inline(nightly, params={"full": True}, using=db)
    assert run.state is DagRunState.FINISHED and run.results["load"]["full"]
    (day,) = await materialize_inline(["orders_daily"], partitions=["2026-11-01"])
    tick = await drive_inline(await queue.fire_schedule(schedule_name), queue=queue)

A run the test did not start -- a schedule's firing, a backfill's top-up,
automation's -- is driven by its id (:func:`drive_inline`).

Each takes:

* ``using`` -- the Database (default: a ``queue``'s, else the process's
  default, ``get_db()``); the engine's schema must be installed on it;
* ``queue`` -- a :class:`~hyperdjango.jobs.queue.JobQueue` whose database,
  name and resources (``queue.provide``) the run uses, or a queue's name;
* ``resources`` -- ``{Type: instance}`` overriding the queue's providers for
  this run only (the test's fakes);

and drives what it started to its terminal state: a retry's backoff and a
rescheduled job's delay are not waited out (the row is made due now, a real
UPDATE); a durable sleep, a parked wait, a sensor that keeps answering False,
a run held by its DAG's ``max_active_runs`` or a job no inline worker can
claim (a paused queue, a priority above the ceiling) ends the drive with
:class:`InlineRunStalled`, naming each job still in flight and its state --
never a hang.

The inline workers claim from the queues the run's jobs are on: in a test's own
database those are the run's jobs; another job queued there is run too.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import uuid4

from hyperdjango.database import Database, get_db
from hyperdjango.types import JSONValue

from .asset_runs import materialize_assets
from .asset_store import sync_assets
from .assets import DeclaredAsset, asset_registry
from .client import (
    JobCancelledError,
    JobClient,
    JobError,
    JobFailedError,
    JobSkippedError,
)
from .dags import CHILD_RUN_JOB, DeclaredDag, dag_registry
from .db import DAG_RUN_OUTCOMES, DagRunState
from .declared import sync_dag_definitions
from .enqueue_rules import DEFAULT_PRIORITY_CEILING
from .lifecycle import TERMINAL_STATES_SQL
from .pj import Job, Worker
from .queue import JobQueue, job_name_of
from .resources import JobResources, Resource, refuse_resource_arguments
from .retry_strategies import DEFAULT_MAX_ATTEMPTS
from .stored_results import resolve_stored

#: The most jobs one drive runs before it calls itself stalled: a run that
#: keeps producing work (a job re-enqueueing itself forever) is a test bug,
#: and a bound says so instead of spinning.
MAX_INLINE_STEPS: Final = 10_000

#: The queue a lone :func:`run_inline` job is enqueued on when no queue is
#: named: a fresh one per call, so its claim sees that job and no other.
INLINE_QUEUE_PREFIX: Final = "inline."

#: The ``--max-attempts`` of :func:`run_inline`'s worker: a lone job's failure
#: is final unless its class declares a budget or the call names one (the
#: resolution order is the production worker's). A DAG run's or a
#: materialization's workers spend the engine default, as a real worker does.
INLINE_MAX_ATTEMPTS: Final = 1


class InlineRunStalled(RuntimeError):
    """The drive cannot move further without waiting for time or for
    something outside the run (a durable sleep, a parked wait, a sensor, a
    run held by its DAG's limit, a job no inline worker claims)."""


@dataclass(frozen=True, slots=True)
class InlineRun:
    """What :func:`run_dag_inline` (and each :func:`materialize_inline`
    partition) ended with: the run, its state, and each node's state and
    result (a stored result read back from its store)."""

    dag_id: int
    state: DagRunState
    #: node name -> its job's state (``finished``, ``skipped``, ...); a
    #: mapped node's children are not listed, the node itself is.
    node_states: Mapping[str, str]
    #: node name -> its result, for every node that finished.
    results: Mapping[str, JSONValue]

    def result(self, node: str) -> JSONValue:
        """Node ``node``'s result; ``KeyError`` naming its state when it did
        not finish."""
        if node not in self.results:
            raise KeyError(
                f"node {node!r} of run {self.dag_id} has no result: it is "
                f"{self.node_states.get(node, 'not in the run')!r}"
            )
        return self.results[node]


@dataclass(frozen=True, slots=True)
class _Target:
    """Where an inline drive runs: its database, its resources, the queue
    jobs and definitions are written to."""

    db: Database
    resources: JobResources
    queue: str


def _target(
    queue: JobQueue | str | None,
    using: Database | None,
    resources: Mapping[type, Resource] | None,
    default_queue: str,
) -> _Target:
    if isinstance(queue, JobQueue):
        db = using if using is not None else queue.db
        base = queue.resources
        name = queue.name
    else:
        db = using if using is not None else get_db()
        base = JobResources()
        name = default_queue if queue is None else queue
    # A factory the queue has not started and ``resources`` does not
    # replace is the worker's ResourceUnavailable at claim: the job is
    # dead-lettered naming it, as on a real worker.
    return _Target(db=db, resources=base.overlaid(dict(resources or {})), queue=name)


#: The jobs a drive is responsible for: those of the run tree (the run and
#: its child runs, recursively), the run callbacks those runs enqueued, and
#: any job named. ($1 run ids, $2 job ids)
_SCOPE_CTE: Final = """
    WITH RECURSIVE tree(id) AS (
        SELECT id FROM jorb_dag WHERE id = ANY($1::bigint[])
        UNION
        SELECT d.id FROM jorb_dag d JOIN tree t ON d.parent_dag_id = t.id
    ),
    scope(id) AS (
        SELECT j.id FROM jorb j WHERE j.dag_id IN (SELECT id FROM tree)
        UNION SELECT d.on_finished_job_id FROM jorb_dag d
               WHERE d.id IN (SELECT id FROM tree) AND d.on_finished_job_id IS NOT NULL
        UNION SELECT d.on_failed_job_id FROM jorb_dag d
               WHERE d.id IN (SELECT id FROM tree) AND d.on_failed_job_id IS NOT NULL
        UNION SELECT unnest($2::bigint[])
    )
"""

#: The scope's jobs still in flight: their queue, capability and whether
#: they are due now.
_LIVE_IN_SCOPE_SQL: Final = f"""
    {_SCOPE_CTE}
    SELECT j.id, j.job_name, j.dag_node, j.state, j.queue, j.capability,
           j.app_version, j.run_at, j.run_at <= now() AS due
      FROM jorb j
     WHERE j.id IN (SELECT id FROM scope)
       AND j.state NOT IN ({TERMINAL_STATES_SQL})
     ORDER BY j.id
"""

#: Make the scope's queued jobs due now -- a retry's backoff, a rescheduled
#: job's delay -- except a durable sleep (its newest checkpoint a sleep: the
#: job would only sleep the rest again). ($1 job ids)
_FAST_FORWARD_SQL: Final = """
    UPDATE jorb j
       SET run_at = now(), updated_at = now()
     WHERE j.id = ANY($1::bigint[])
       AND j.state = 'queued'
       AND j.run_at > now()
       AND NOT EXISTS (
           SELECT 1 FROM jorb_step s
            WHERE s.job_id = j.id
              AND s.name = 'dxe.sleep'
              AND s.step_seq = (SELECT max(step_seq) FROM jorb_step WHERE job_id = j.id)
       )
 RETURNING j.id
"""

_RUN_STATE_SQL: Final = "SELECT state FROM jorb_dag WHERE id = $1"

#: A run's named nodes: each node's own job (a mapped node's children carry
#: its name with a map_index, and are not the node).
_RUN_NODES_SQL: Final = """
    SELECT dag_node, state, result
      FROM jorb
     WHERE dag_id = $1 AND dag_node IS NOT NULL AND map_index IS NULL
     ORDER BY id
"""

_JOB_OUTCOME_SQL: Final = "SELECT state, result, error_message FROM jorb WHERE id = $1"


@dataclass(slots=True)
class _Drive:
    """One drive: the inline workers it built (one per queue and capability
    set), and the scope it moves."""

    target: _Target
    run_ids: list[int]
    job_ids: list[int]
    workers: dict[tuple[str, tuple[str, ...], str | None], Worker]
    #: Each inline worker's ``--max-attempts``: what a job whose enqueue and
    #: class name no budget spends.
    max_attempts: int

    def worker(
        self, queue: str, capabilities: tuple[str, ...], version: str | None
    ) -> Worker:
        key = (queue, capabilities, version)
        worker = self.workers.get(key)
        if worker is None:
            worker = Worker(
                database_url=self.target.db.url,
                qname=queue,
                capabilities=capabilities,
                fleet_index=0,
                database=self.target.db,
                priority_ceiling=DEFAULT_PRIORITY_CEILING,
                app_version=version,
                resources=self.target.resources,
                max_attempts=self.max_attempts,
            )
            self.workers[key] = worker
        return worker

    def close(self) -> None:
        for worker in self.workers.values():
            worker.close_job_threads()

    async def live(self) -> list[dict[str, JSONValue]]:
        return await self.target.db.query(
            _LIVE_IN_SCOPE_SQL, self.run_ids, self.job_ids
        )

    async def settled(self) -> bool:
        """Every run of the scope reached its outcome and no job of it is
        queued, claimed or running (a run that failed parks the nodes behind
        the failure in 'waiting', for a retry to revive: they are its
        outcome, not work left); with no run, every job named is terminal."""
        for dag_id in self.run_ids:
            state = await self.target.db.query_val(_RUN_STATE_SQL, dag_id)
            if state is None or DagRunState(state) not in DAG_RUN_OUTCOMES:
                return False
        live = await self.live()
        if self.run_ids:
            return not [row for row in live if row["state"] != "waiting"]
        return not live

    async def step(self) -> bool:
        """Run one job of the scope that is due; False when none is (after
        making delayed ones due)."""
        live = await self.live()
        due = [row for row in live if row["due"] and row["state"] == "queued"]
        if not due:
            delayed = [int(row["id"]) for row in live if row["state"] == "queued"]
            if not delayed:
                return False
            made_due = await self.target.db.query(_FAST_FORWARD_SQL, delayed)
            return len(made_due) > 0
        row = due[0]
        # Every capability the due jobs ask for: an inline worker stands in
        # for the whole fleet, so no job waits for a worker that has one.
        capabilities = tuple(
            sorted({str(r["capability"]) for r in due if r["capability"] is not None})
        )
        version = row["app_version"]
        worker = self.worker(
            str(row["queue"]),
            capabilities,
            None if version is None else str(version),
        )
        return await worker.run_once()

    async def run(self) -> None:
        try:
            for _ in range(MAX_INLINE_STEPS):
                if await self.settled():
                    return
                if not await self.step():
                    await self._stalled("nothing it can run is due")
            await self._stalled(f"it ran {MAX_INLINE_STEPS} jobs and is still going")
        finally:
            self.close()

    async def _stalled(self, why: str) -> None:
        live = await self.live()
        states = [
            f"job {row['id']} ({row['dag_node'] or row['job_name']}): {row['state']}"
            + (
                f", due {row['run_at']:%Y-%m-%dT%H:%M:%S%z}"
                if row["state"] == "queued"
                else ""
            )
            for row in live
        ]
        runs = []
        for dag_id in self.run_ids:
            runs.append(
                f"run {dag_id}: {await self.target.db.query_val(_RUN_STATE_SQL, dag_id)}"
            )
        raise InlineRunStalled(
            f"the inline drive stopped: {why} ({'; '.join(runs) or 'no run'}; "
            f"in flight: {'; '.join(states) or 'none'}). A durable sleep, a parked "
            "wait, a sensor still answering False, a run held by max_active_runs or "
            "a job no inline worker claims is not waited out"
        )


async def _job_outcome(db: Database, job_id: int) -> JSONValue:
    row = await db.query_one(_JOB_OUTCOME_SQL, job_id)
    if row is None:
        raise JobError(f"job {job_id} does not exist", job_id=job_id)
    state = row["state"]
    if state == "finished":
        return await resolve_stored(db, row["result"])
    if state == "dead_lettered":
        raise JobFailedError(job_id, row["error_message"])
    if state == "cancelled":
        raise JobCancelledError(job_id)
    if state == "skipped":
        raise JobSkippedError(job_id)
    raise InlineRunStalled(f"job {job_id} ended the drive {state!r}")


async def run_inline(
    job_class: type[Job],
    *,
    queue: JobQueue | str | None = None,
    using: Database | None = None,
    resources: Mapping[type, Resource] | None = None,
    max_attempts: int | None = None,
    **task_kwargs: JSONValue,
) -> JSONValue:
    """Enqueue ``job_class`` with ``task_kwargs`` and run it, on this loop,
    through one real claim / execute / record cycle per attempt, retries made
    due at once; its result -- a stored one read back -- or
    ``JobFailedError`` / ``JobCancelledError`` / ``JobSkippedError`` as
    ``wait_for_result`` raises them. The attempts are the enqueue's
    ``max_attempts`` when named, else the class's declared ``max_attempts``,
    else :data:`INLINE_MAX_ATTEMPTS` (one: a failure is final) -- the
    production order, with the inline worker's default. A resource argument
    is refused by name; its resource comes from ``queue``'s providers and
    ``resources``. With no ``queue`` the job goes on a fresh queue of its own
    (``inline.<hex>``), so the claim takes nothing else."""
    target = _target(
        queue, using, resources, f"{INLINE_QUEUE_PREFIX}{uuid4().hex[:12]}"
    )
    name = job_name_of(job_class)
    refuse_resource_arguments(name, job_class.typed_task(), task_kwargs)
    client = JobClient(target.db)
    job_id = await client.enqueue(
        name,
        queue=target.queue,
        max_attempts=max_attempts,
        after_commit=False,
        job_kwargs=dict(task_kwargs),
    )
    drive = _Drive(
        target,
        run_ids=[],
        job_ids=[job_id],
        workers={},
        max_attempts=INLINE_MAX_ATTEMPTS,
    )
    await drive.run()
    return await _job_outcome(target.db, job_id)


async def drive_inline(
    dag_id: int,
    *,
    queue: JobQueue | str | None = None,
    using: Database | None = None,
    resources: Mapping[type, Resource] | None = None,
) -> InlineRun:
    """Drive the DAG run ``dag_id`` -- one the test did not start: a
    schedule's firing (``queue.fire_schedule``), a backfill's top-up,
    automation's decision, ``queue.trigger`` -- on this loop, to its outcome,
    exactly as :func:`run_dag_inline` drives the run it starts, and read it
    back. Its definition (or, for a materialization run, its asset graph) is
    the one the run was created from: nothing is written first. A run id no
    run holds is ``LookupError``, by name."""
    target = _target(queue, using, resources, "default")
    if await target.db.query_val(_RUN_STATE_SQL, dag_id) is None:
        raise LookupError(f"there is no DAG run {dag_id} to drive")
    return await _inline_run(target, dag_id)


async def _inline_run(target: _Target, dag_id: int) -> InlineRun:
    """Drive run ``dag_id`` to its outcome and read it back."""
    await _Drive(
        target,
        run_ids=[dag_id],
        job_ids=[],
        workers={},
        max_attempts=DEFAULT_MAX_ATTEMPTS,
    ).run()
    state = DagRunState(await target.db.query_val(_RUN_STATE_SQL, dag_id))
    node_states: dict[str, str] = {}
    results: dict[str, JSONValue] = {}
    for row in await target.db.query(_RUN_NODES_SQL, dag_id):
        node = str(row["dag_node"])
        node_states[node] = str(row["state"])
        if row["state"] == "finished":
            results[node] = await resolve_stored(target.db, row["result"])
    return InlineRun(
        dag_id=dag_id, state=state, node_states=node_states, results=results
    )


def _with_children(dag: DeclaredDag) -> list[DeclaredDag]:
    """``dag`` and every declared DAG its child-run nodes start, recursively,
    each once: their definitions must exist for the child runs."""
    found: dict[str, DeclaredDag] = {}
    pending = [dag]
    while pending:
        current = pending.pop()
        if current.name in found:
            continue
        found[current.name] = current
        for node in current.spec.nodes:
            if node.job_name != CHILD_RUN_JOB:
                continue
            child = dag_registry.get(str(node.kwargs["dag"]))
            if child is not None:
                pending.append(child)
    return list(found.values())


async def run_dag_inline(
    dag: DeclaredDag,
    *,
    params: Mapping[str, JSONValue] | None = None,
    logical_at: datetime | None = None,
    queue: JobQueue | str | None = None,
    using: Database | None = None,
    resources: Mapping[type, Resource] | None = None,
) -> InlineRun:
    """Start a run of the declared DAG ``dag`` for ``logical_at`` (default
    now) with ``params`` -- its definition (and those of the DAGs its
    child-run nodes start) written first, on ``queue`` (default
    ``"default"``) -- and drive it, on this loop, to its outcome: every gate,
    trigger rule, branch, short-circuit, mapping and child run as the
    database decides them, and the run's ``on_finished`` / ``on_failed`` job.
    Params the DAG's type refuses are ``DagParamsInvalid``, by name."""
    target = _target(queue, using, resources, "default")
    await sync_dag_definitions(target.db, _with_children(dag), queue=target.queue)
    created = await JobClient(target.db).trigger_dag(
        dag.name,
        params=None if params is None else dict(params),
        logical_at=logical_at,
    )
    return await _inline_run(target, created.dag_id)


def _with_upstreams(keys: Sequence[str]) -> list[DeclaredAsset]:
    """The assets ``keys`` and every declared asset upstream of them, each
    once, upstream first."""
    ordered: dict[str, DeclaredAsset] = {}

    def visit(key: str) -> None:
        if key in ordered:
            return
        declared = asset_registry.get(key)
        if declared is None:
            raise LookupError(
                f"asset {key!r} is not declared in this process (@asset / "
                "external_asset in a module the test imported)"
            )
        for dep in declared.deps:
            visit(dep.key)
        ordered[key] = declared

    for key in keys:
        visit(key)
    return list(ordered.values())


async def materialize_inline(
    targets: Sequence[DeclaredAsset | str],
    *,
    partitions: Sequence[str] | None = None,
    queue: JobQueue | str | None = None,
    using: Database | None = None,
    resources: Mapping[type, Resource] | None = None,
) -> list[InlineRun]:
    """Materialize the assets ``targets`` (declared assets or their keys,
    with their checks) -- once per partition of ``partitions``, or once for
    an unpartitioned selection -- each run driven, on this loop, to its
    outcome; the runs, in order. The assets and every declared asset upstream
    of them are written first (``sync_assets``, on ``queue``, default
    ``"default"``), so the run is built from the graph as in production and
    each materialization is recorded by the statement that finishes its job."""
    target = _target(queue, using, resources, "default")
    keys = [t.key if isinstance(t, DeclaredAsset) else t for t in targets]
    declared = _with_upstreams(keys)
    checks = [
        check for asset in declared for check in asset_registry.checks_of(asset.key)
    ]
    await sync_assets(target.db, declared, checks, queue=target.queue)
    client = JobClient(target.db)
    runs: list[InlineRun] = []
    for partition in partitions if partitions is not None else [None]:
        created = await materialize_assets(client, keys, partition=partition)
        runs.append(await _inline_run(target, created.dag_id))
    return runs


__all__ = [
    "INLINE_MAX_ATTEMPTS",
    "INLINE_QUEUE_PREFIX",
    "MAX_INLINE_STEPS",
    "InlineRun",
    "InlineRunStalled",
    "drive_inline",
    "materialize_inline",
    "run_dag_inline",
    "run_inline",
]
