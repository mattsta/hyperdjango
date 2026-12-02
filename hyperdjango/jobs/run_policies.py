"""A DAG run's policies on the platform's deadline ledger: SLAs and run timeouts.

Both are :mod:`hyperdjango.deadlines` rows, written by :func:`schedule_run_deadlines`
in the transaction that creates the run (``dags.create_dag_run``), so a run and
its deadlines commit or roll back together, and fired exactly once by whatever
runs :func:`hyperdjango.deadlines.run_due` on the jobs database -- the monitor's
cycle (``hyper jobs monitor``, or an installed queue's housekeeping). A handler
runs inside the fire's transaction: what it writes commits with the row's FIRED.

* **SLA** (kind ``jobs.sla``): a DAG's ``sla_seconds`` -- and each node's --
  is when the run (the node) is expected to have FINISHED, counted from the
  DAG's ``sla_anchor``: the run's logical instant, or its start
  (``jorb_dag.started_at``). When the deadline fires the handler judges it:
  finished by the SLA instant is met and records nothing; anything else is a
  MISS, recorded once (``jorb_sla_miss``, unique per run and per node),
  counted in ``hyperdjango_jobs_sla_missed_total{dag}``, and handed to the
  DAG's ``on_sla_miss`` job, enqueued in the same transaction. Judged for runs
  a schedule or a manual trigger created: a backfill re-does instants whose SLA
  is long past, and a child run is measured by its parent node's SLA.

* **Run timeout** (kind ``jobs.run_timeout``): ``run_timeout_seconds`` after
  the run's start, a run still running is failed and its live jobs cancelled
  (``jorb_time_out_dag_run``: queued and waiting jobs cancelled, in-flight ones
  asked to cancel, child runs timed out with it), once; its ``on_failed``
  callback follows from its outcome (``jorb_release_dag``).

A deadline is scheduled when the run is created, which may be before it starts
(a run queued behind ``max_active_runs``): a deadline counting from the start
is scheduled at the earliest instant it could be due and, when it fires early,
re-armed at the instant it is really due (the next ``seq``) -- the handler
reads the run's state and never trusts the instant it was first given. The
deadlines module's own rule applies: the handler decides from the subject's
state, so nothing cancels a deadline when its run finishes in time; it fires,
finds the run finished, and records nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, TypedDict

from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    next_seq,
    register_deadline_kind,
    schedule,
)
from hyperdjango.logging import logger

from .db import (
    DAG_RUN_OUTCOMES,
    DEADLINE_RUNNER,
    DagRunState,
    DagRunTrigger,
    SlaAnchor,
)
from .metrics import DAG_RUNS_TIMED_OUT, SLA_MISSED

# The client enqueues an SLA miss's callback, and the client imports the DAG
# module that imports this one: deferred to the first miss.
lazy from .client import JobClient

#: The deadline kind of a run's and a node's SLA.
SLA_KIND: Final = "jobs.sla"
#: The deadline kind of a run's run timeout.
RUN_TIMEOUT_KIND: Final = "jobs.run_timeout"
#: A deadline's subject when it is a DAG run (``jorb_dag.id``).
RUN_SUBJECT: Final = "jobs.dag_run"
#: A deadline's subject when it is a node's job (``jorb.id``).
NODE_SUBJECT: Final = "jobs.dag_node"

#: The run triggers an SLA is judged for.
SLA_TRIGGERS: Final = frozenset({DagRunTrigger.SCHEDULE, DagRunTrigger.MANUAL})


@dataclass(frozen=True, slots=True)
class NodeSla:
    """One node of a run that declares an SLA: its job and its seconds."""

    job_id: int
    sla_seconds: int


async def schedule_run_deadlines(
    db: Database,
    *,
    dag_id: int,
    trigger: DagRunTrigger,
    logical_at: datetime,
    sla_seconds: int | None,
    sla_anchor: SlaAnchor,
    run_timeout_seconds: int | None,
    node_slas: Sequence[NodeSla],
) -> None:
    """Write run ``dag_id``'s deadlines on ``db`` (inside the caller's
    transaction: the one creating the run): its SLA and its nodes' when the
    trigger is one an SLA is judged for, and its run timeout."""
    now = utc_now()
    if trigger in SLA_TRIGGERS:
        if sla_seconds is not None:
            await schedule(
                SLA_KIND,
                EntityRef(RUN_SUBJECT, dag_id),
                _first_due(sla_anchor, logical_at, now, sla_seconds),
                db=db,
            )
        for node in node_slas:
            await schedule(
                SLA_KIND,
                EntityRef(NODE_SUBJECT, node.job_id),
                _first_due(sla_anchor, logical_at, now, node.sla_seconds),
                db=db,
            )
    if run_timeout_seconds is not None:
        await schedule(
            RUN_TIMEOUT_KIND,
            EntityRef(RUN_SUBJECT, dag_id),
            now + timedelta(seconds=run_timeout_seconds),
            db=db,
        )


async def rearm_run_timeout(db: Database, *, dag_id: int, seconds: int) -> None:
    """Arm run ``dag_id``'s run timeout again, ``seconds`` from now, as a new
    deadline (its subject's next ``seq``): what an operator's clear or rerun
    of a run that had reached its outcome does, so the run running again is
    bounded again -- counted from this start, as the first was from its own.
    Inside the caller's transaction (the clear's), which holds the run's
    row."""
    subject = EntityRef(RUN_SUBJECT, dag_id)
    await schedule(
        RUN_TIMEOUT_KIND,
        subject,
        utc_now() + timedelta(seconds=seconds),
        seq=await next_seq(RUN_TIMEOUT_KIND, subject, db=db),
        db=db,
    )


def _first_due(
    anchor: SlaAnchor, logical_at: datetime, now: datetime, seconds: int
) -> datetime:
    """When an SLA deadline is first due: the logical instant plus the SLA,
    or -- counting from a start that has not happened yet -- the earliest
    instant it could be (now plus the SLA), re-armed when it fires early."""
    if anchor is SlaAnchor.LOGICAL_AT:
        return logical_at + timedelta(seconds=seconds)
    return now + timedelta(seconds=seconds)


async def _rearm(kind: str, due: Due, at: datetime, db: Database) -> None:
    """Schedule the next deadline of ``due``'s subject (its next ``seq``) at
    ``at``: the instant it is really due."""
    await schedule(kind, due.subject, at, seq=due.seq + 1, db=db)


# =============================================================================
# SLA
# =============================================================================

#: The run an SLA deadline judges, with its DAG's queue (where its
#: on_sla_miss job is enqueued). ($1 run id)
SLA_RUN_SQL: Final = """
    SELECT r.id, r.name, r.state, r.logical_at, r.started_at, r.finished_at,
           r.sla_seconds, r.sla_anchor, r.on_sla_miss, r.spec, d.queue
      FROM jorb_dag r
      JOIN jorb_dag_definition d ON d.id = r.definition_id
     WHERE r.id = $1
"""

#: The node's job an SLA deadline judges. ($1 job id)
SLA_NODE_SQL: Final = """
    SELECT id, dag_id, dag_node, state, finished_at FROM jorb WHERE id = $1
"""

#: A run's SLA miss, once (jorb_sla_miss_run_idx): no row when one exists.
RECORD_RUN_MISS_SQL: Final = """
    INSERT INTO jorb_sla_miss
        (dag_id, dag_name, node, job_id, due_at, state, created_at, updated_at)
    VALUES ($1, $2, NULL, NULL, $3, $4, now(), now())
    ON CONFLICT (dag_id) WHERE node IS NULL DO NOTHING
    RETURNING id
"""

#: A node's SLA miss, once (jorb_sla_miss_node_idx).
RECORD_NODE_MISS_SQL: Final = """
    INSERT INTO jorb_sla_miss
        (dag_id, dag_name, node, job_id, due_at, state, created_at, updated_at)
    VALUES ($1, $2, $3, $4, $5, $6, now(), now())
    ON CONFLICT (dag_id, node) WHERE node IS NOT NULL DO NOTHING
    RETURNING id
"""

#: The callback job an SLA miss enqueued.
SET_MISS_CALLBACK_SQL: Final = """
    UPDATE jorb_sla_miss SET callback_job_id = $2, updated_at = now() WHERE id = $1
"""


def _node_sla_seconds(spec: Mapping[str, Any] | None, node: str) -> int | None:
    """Node ``node``'s SLA in the run's stored spec (read whole, never by a
    path in SQL: the spec is a document the database only stores)."""
    if spec is None:
        return None
    for entry in spec["nodes"]:
        if entry["name"] == node:
            seconds = entry["sla_seconds"]
            return None if seconds is None else int(seconds)
    return None


async def _on_sla(due: Due, db: Database) -> None:
    """Judge one SLA deadline: the run's (subject ``jobs.dag_run``) or a
    node's (``jobs.dag_node``). Met, or not due yet (re-armed): nothing.
    Missed: recorded once, counted, its on_sla_miss job enqueued -- all in
    this fire's transaction."""
    if due.subject.type == RUN_SUBJECT:
        run = await db.query_one(SLA_RUN_SQL, due.subject.int_id)
        if run is None or run["sla_seconds"] is None:
            return
        seconds: int = run["sla_seconds"]
        node: str | None = None
        job_id: int | None = None
        state: str = run["state"]
        finished_at: datetime | None = run["finished_at"]
        met = state == DagRunState.FINISHED
    else:
        job = await db.query_one(SLA_NODE_SQL, due.subject.int_id)
        if job is None or job["dag_id"] is None:
            return
        run = await db.query_one(SLA_RUN_SQL, job["dag_id"])
        if run is None:
            return
        node = job["dag_node"]
        node_seconds = _node_sla_seconds(run["spec"], node)
        if node_seconds is None:
            return
        seconds = node_seconds
        job_id = int(job["id"])
        state = job["state"]
        finished_at = job["finished_at"]
        met = state == "finished"
    anchor_at: datetime | None = (
        run["logical_at"]
        if SlaAnchor(run["sla_anchor"]) is SlaAnchor.LOGICAL_AT
        else run["started_at"]
    )
    if anchor_at is None:
        # Counting from a start that has not happened: not due yet.
        await _rearm(SLA_KIND, due, due.at + timedelta(seconds=seconds), db)
        return
    sla_at = anchor_at + timedelta(seconds=seconds)
    if sla_at > due.at:
        await _rearm(SLA_KIND, due, sla_at, db)
        return
    if met and finished_at is not None and finished_at <= sla_at:
        return
    if node is None:
        miss_id = await db.query_val(
            RECORD_RUN_MISS_SQL, run["id"], run["name"], sla_at, state
        )
    else:
        miss_id = await db.query_val(
            RECORD_NODE_MISS_SQL, run["id"], run["name"], node, job_id, sla_at, state
        )
    if miss_id is None:
        return
    SLA_MISSED.inc_tuple((run["name"],))
    logger.warning(
        "DAG {dag} run {run}{node}: SLA missed (due {due}, {state})",
        dag=run["name"],
        run=run["id"],
        node="" if node is None else f" node {node}",
        due=sla_at.isoformat(),
        state=state,
    )
    callback: str | None = run["on_sla_miss"]
    if callback is not None:
        callback_id = await JobClient(db).enqueue(
            callback,
            queue=run["queue"],
            dag_run_id=int(run["id"]),
            dag=run["name"],
            node=node,
            sla_miss_id=int(miss_id),
        )
        await db.execute(SET_MISS_CALLBACK_SQL, miss_id, callback_id)


# =============================================================================
# Run timeout
# =============================================================================

#: The run a run-timeout deadline judges. ($1 run id)
TIMEOUT_RUN_SQL: Final = """
    SELECT id, state, started_at, run_timeout_seconds, timed_out_at
      FROM jorb_dag WHERE id = $1
"""

#: Time the run out (and its child runs): see the function's declaration.
TIME_OUT_RUN_SQL: Final = "SELECT jorb_time_out_dag_run($1)"


async def _on_run_timeout(due: Due, db: Database) -> None:
    """Judge one run-timeout deadline: a run still running past its
    ``run_timeout_seconds`` after its start is timed out (failed, its live
    jobs cancelled), in this fire's transaction; one that reached its outcome
    is left alone; one not started yet, or started later than the deadline
    assumed, is re-armed at the instant it is really due."""
    run = await db.query_one(TIMEOUT_RUN_SQL, due.subject.int_id)
    if run is None or run["run_timeout_seconds"] is None:
        return
    if run["timed_out_at"] is not None or DagRunState(run["state"]) in DAG_RUN_OUTCOMES:
        return
    timeout = timedelta(seconds=run["run_timeout_seconds"])
    started_at: datetime | None = run["started_at"]
    if started_at is None:
        await _rearm(RUN_TIMEOUT_KIND, due, due.at + timeout, db)
        return
    if started_at + timeout > due.at:
        await _rearm(RUN_TIMEOUT_KIND, due, started_at + timeout, db)
        return
    touched = int(await db.query_val(TIME_OUT_RUN_SQL, run["id"]))
    DAG_RUNS_TIMED_OUT.inc()
    logger.warning(
        "DAG run {run} passed its run timeout of {seconds}s: failed, {touched} "
        "live job(s) cancelled or asked to cancel",
        run=run["id"],
        seconds=run["run_timeout_seconds"],
        touched=touched,
    )


register_deadline_kind(DeadlineKind(SLA_KIND, _on_sla, runner=DEADLINE_RUNNER))
register_deadline_kind(
    DeadlineKind(RUN_TIMEOUT_KIND, _on_run_timeout, runner=DEADLINE_RUNNER)
)


# =============================================================================
# Reading
# =============================================================================


class SlaMissJSON(TypedDict, closed=True):
    """One SLA miss as the CLI's --json and ``GET /api/sla-misses`` answer it."""

    id: int
    dag_id: int
    dag: str
    node: str | None
    job_id: int | None
    due_at: str
    state: str
    recorded_at: str
    callback_job_id: int | None
    run_state: str
    open: bool


@dataclass(frozen=True, slots=True)
class SlaMissRecord:
    """One SLA miss as an operator reads it."""

    id: int
    dag_id: int
    dag_name: str
    node: str | None
    job_id: int | None
    due_at: datetime
    state: str
    recorded_at: datetime
    callback_job_id: int | None
    #: The run's state now: a miss of a run still running is OPEN.
    run_state: DagRunState

    @property
    def open(self) -> bool:
        """The run is still going (queued or running): the miss is ongoing."""
        return self.run_state not in DAG_RUN_OUTCOMES

    def to_json(self) -> SlaMissJSON:
        return SlaMissJSON(
            id=self.id,
            dag_id=self.dag_id,
            dag=self.dag_name,
            node=self.node,
            job_id=self.job_id,
            due_at=self.due_at.isoformat(),
            state=self.state,
            recorded_at=self.recorded_at.isoformat(),
            callback_job_id=self.callback_job_id,
            run_state=self.run_state.value,
            open=self.open,
        )


#: SLA misses, newest first: one DAG's ($1, NULL for all), at most $2.
SLA_MISSES_SQL: Final = """
    SELECT m.id, m.dag_id, m.dag_name, m.node, m.job_id, m.due_at, m.state,
           m.created_at, m.callback_job_id, r.state AS run_state
      FROM jorb_sla_miss m
      JOIN jorb_dag r ON r.id = m.dag_id
     WHERE ($1::text IS NULL OR m.dag_name = $1)
     ORDER BY m.created_at DESC, m.id DESC
     LIMIT $2
"""


async def list_sla_misses(
    db: Database, *, dag_name: str | None = None, limit: int = 100
) -> list[SlaMissRecord]:
    """The SLA misses recorded, newest first -- DAG ``dag_name``'s when
    given -- at most ``limit``."""
    rows = await db.query(SLA_MISSES_SQL, dag_name, limit)
    return [
        SlaMissRecord(
            id=int(row["id"]),
            dag_id=int(row["dag_id"]),
            dag_name=row["dag_name"],
            node=row["node"],
            job_id=row["job_id"],
            due_at=row["due_at"],
            state=row["state"],
            recorded_at=row["created_at"],
            callback_job_id=row["callback_job_id"],
            run_state=DagRunState(row["run_state"]),
        )
        for row in rows
    ]


__all__ = [
    "NODE_SUBJECT",
    "RUN_SUBJECT",
    "RUN_TIMEOUT_KIND",
    "SLA_KIND",
    "SLA_TRIGGERS",
    "NodeSla",
    "SlaMissJSON",
    "SlaMissRecord",
    "list_sla_misses",
    "rearm_run_timeout",
    "schedule_run_deadlines",
]
