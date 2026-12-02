"""Operating DAG runs and jobs by hand: clear, rerun, mark, cancel a run.

Every verb here is an OPERATOR's act on work the engine is (or was) running,
and every one is ONE transaction that leaves the run's gate and its outcome as
the engine would: the run settles from what the verb did (``jorb_release_dag``),
exactly as it settles from a worker's outcome. Each is recorded in the jobs'
history (a transition as the state entered, a re-prioritise or re-pin as its
``priority_set`` / ``app_version_set`` edit, a fork or an operator's enqueue
on the new job's ``enqueued`` row) with the operator as its actor -- an
:class:`hyperdjango.audit.Actor`,
recorded as ``jorb_history.actor_id`` / ``actor_via`` from the
transaction-local ``jorb.actor_id`` / ``jorb.actor_via`` that :func:`acting`
sets; the reason, when given, is ``detail.reason`` -- and counted in
``hyperdjango_jobs_operator_actions_total``. :func:`acting` is the one
recorder: the job verbs (``AdminAPI.cancel_job`` / ``retry_job`` /
``rerun_job``, the dead-letter retry, the live feed's) run their statements
inside it too.

* :func:`clear_dag_run` -- put nodes of a run back to be released again by
  its gate: the named nodes and (``downstream``) every node after them, or
  every node of the run (:func:`rerun_dag_run`, the whole run in place). A
  cleared node is 'waiting' again with its attempt's outcome gone (result,
  errors and error budget, branch, skips, the parked wait), its DXE
  checkpoints and streams wiped unless it RESUMES, its history and its
  attempt logs kept, and its next attempt numbered after its last. The gate
  then releases it by its trigger rule over its upstreams as they are now --
  a finished upstream that was not cleared counts finished. A mapped node's
  children are its expansion: clearing it discards them (their rows, with
  their history) and the gate expands it again from its upstream's list. A
  node that started a child run is judged by its own upstreams again, and its
  next attempt reruns that child run in place (``pj.ChildDagRun``). A node a
  worker holds is refused by name unless ``cancel_running``: then its
  execution is asked to cancel (and fenced out) and the node is cleared with
  the rest. A run that had reached its outcome and has no failure left runs
  again: a declared DAG's run goes back through admission under
  ``max_active_runs`` (queued, then running), an anonymous one runs at once;
  one with a failure left keeps its outcome while its gate releases the
  cleared nodes (as for a retried job). A run past its run timeout is timed
  out no longer, and its run timeout is armed again from now.
* :func:`mark_job` / :func:`mark_dag_node` -- set a job's outcome by hand:
  finished (with the result given), dead-lettered, or skipped. Any state but
  claimed/running (a worker's: cancel it first) and the state it is already
  in. Its dependents follow as from a worker's outcome -- a dead letter
  marked finished releases its all_finished downstream -- and no job hook
  runs. A node with a child run still going, or a mapped node with children
  still to run, is refused (their outcome would overturn the mark).
* :func:`cancel_dag_run` -- cancel every live job of a run and of its child
  runs (the cancel verb's rules: a running one is asked to stop).
* One job: :func:`cancel_job`, :func:`retry_job`, :func:`rerun_job`,
  :func:`retry_dead_letter`, :func:`delete_job`, :func:`fork_job`,
  :func:`set_priority`, :func:`set_app_version` -- the shared statements of
  :mod:`hyperdjango.jobs.db` as operator verbs, each answering its outcome
  (``CancelOutcome``, ``RequeueOutcome``, ``DeleteOutcome``,
  ``ForkOutcome``, ``EditOutcome``). Over a list, :func:`cancel_jobs` and
  :func:`retry_jobs` are ONE statement each and :func:`many` runs a verb per
  id; both keep each refusal beside the outcomes (``ManyOutcome``). The
  application's client (``JobClient``) answers the same outcomes through
  the same verbs, with no actor (``actor=None``: nothing recorded, no
  transaction or setting added to the statement).

Every verb answers an outcome dataclass with ``.to_json()`` (what the web and
``--json`` print) and refuses by name: :class:`JobNotFound` /
:class:`DagRunNotFound` (404) and :class:`OperatingRefused` (400), mapped to
their status once, here.

The surfaces: ``hyper jobs dags clear|rerun|mark|cancel``, ``hyper jobs jobs
mark``, the ``AdminAPI`` methods of the same names, ``POST
/api/dag-runs/{id}/clear|rerun|cancel``, ``POST
/api/dag-runs/{id}/nodes/{node}/mark``, ``POST /api/jobs/{id}/mark``, and the
run page's buttons on the front.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

from hyperdjango.audit import Actor
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.types import JSONValue

from . import db as jobsdb
from .db import (
    CANCEL_MANY_SQL,
    DAG_RUN_OUTCOMES,
    REQUEUE_CLEARS_KEYS,
    WIPE_DURABLE_STATE_SQL,
    DagRunState,
    JobState,
)
from .dxe import nullable_jsonb
from .lifecycle import (
    IN_FLIGHT_STATES,
    IN_FLIGHT_STATES_SQL,
    JOB_STATES,
    LIVE_STATES_SQL,
    MARK_SOURCE_STATES_SQL,
    MARKABLE_STATES,
)
from .metrics import OPERATOR_ACTIONS
from .run_policies import rearm_run_timeout

# The waitfor wakes a marked job's dependents take are the worker's own
# statements (pj.STMTS); the worker module is loaded by the verb that marks.
lazy from .pj import STMTS

#: The transaction-local settings an operator's statements carry and
#: jorb_record_history reads: who acted (the Actor's account id and how it
#: was established), and why.
ACTOR_ID_SETTING: Final = "jorb.actor_id"
ACTOR_VIA_SETTING: Final = "jorb.actor_via"
REASON_SETTING: Final = "jorb.reason"
#: The settling of a run in progress (jorb_release_dag's own mark): the
#: transitions a verb makes while it is set do not each settle the run.
SETTLING_SETTING: Final = "jorb.settling_dag"

#: The longest reason kept in a history row.
MAX_REASON_LENGTH: Final = 1000


class OperatingRefused(ValueError):
    """An operator's verb refused, naming why: nothing was changed."""


class DagRunNotFound(LookupError):
    """No DAG run has this id."""

    def __init__(self, dag_id: int):
        super().__init__(f"DAG run {dag_id} not found")
        self.dag_id = dag_id


class JobNotFound(LookupError):
    """No job has this id."""

    def __init__(self, job_id: int):
        super().__init__(f"Job {job_id} not found")
        self.job_id = job_id


# Each refusal maps to its status ONCE, here: every surface (the front's
# routes, an application's) answers "no such" as the unified 404 and a refused
# act as the 400 naming why. The messages are written for the operator.
register_exception_status(OperatingRefused, 400, safe_detail=True)
register_exception_status(DagRunNotFound, 404, safe_detail=True)
register_exception_status(JobNotFound, 404, safe_detail=True)


def actor_text(actor_id: int | None, via: str | None) -> str:
    """A recorded actor as an operator reads it: ``session:42``,
    ``api_key:7``, ``cli``, ``system``; ``-`` for the engine's own move
    (no actor recorded)."""
    if via is None:
        return "-"
    return via if actor_id is None else f"{via}:{actor_id}"


def _checked_reason(reason: str | None) -> str:
    if reason is not None and len(reason) > MAX_REASON_LENGTH:
        raise OperatingRefused(
            f"a reason is at most {MAX_REASON_LENGTH} characters, got {len(reason)}"
        )
    return reason or ""


@asynccontextmanager
async def acting(
    db: Database, actor: Actor | None, reason: str | None
) -> AsyncIterator[None]:
    """The block's statements recorded as ``actor``'s, with ``reason``
    (jorb_record_history reads both); unset again after, so a caller's later
    statements in the same transaction are not attributed. Runs inside the
    caller's transaction (the settings are transaction-local). ``actor`` None
    is the engine's own act (the history's actor stays NULL): a reason may
    still be given."""
    why = _checked_reason(reason)
    await db.query_val(
        "SELECT set_config($1, $2, true), set_config($3, $4, true), "
        "set_config($5, $6, true)",
        ACTOR_ID_SETTING,
        "" if actor is None or actor.id is None else str(actor.id),
        ACTOR_VIA_SETTING,
        "" if actor is None else actor.via.value,
        REASON_SETTING,
        why,
    )
    try:
        yield
    finally:
        await db.query_val(
            "SELECT set_config($1, '', true), set_config($2, '', true), "
            "set_config($3, '', true)",
            ACTOR_ID_SETTING,
            ACTOR_VIA_SETTING,
            REASON_SETTING,
        )


@asynccontextmanager
async def operator_transaction(
    db: Database, actor: Actor | None, reason: str | None
) -> AsyncIterator[None]:
    """ONE transaction whose statements are ``actor``'s, with ``reason``:
    how a single-statement job verb (cancel, retry, rerun, a dead-letter
    retry, a re-prioritise, a fork) records who acted. ``actor`` None with no
    reason is an application's own call (``JobClient``): there is no one to
    record, so the block's statements run as they are -- no transaction
    opened and no setting written, the statement the verb would run without
    an operator (an enclosing ``acting`` block, if there is one, still names
    them)."""
    if actor is None and not reason:
        yield
        return
    async with db.transaction(), acting(db, actor, reason):
        yield


# =============================================================================
# Clear and rerun
# =============================================================================

RUN_SQL: Final = """
    SELECT id, name, state, definition_id, timed_out_at, run_timeout_seconds
      FROM jorb_dag WHERE id = $1
"""

LOCK_RUN_SQL: Final = RUN_SQL.rstrip() + " FOR NO KEY UPDATE"

#: A run's nodes by name (a mapped node's children share its name and are
#: not nodes of their own). ($1 run, $2 names)
NODES_BY_NAME_SQL: Final = """
    SELECT id, dag_node FROM jorb
     WHERE dag_id = $1 AND map_index IS NULL AND dag_node = ANY($2::text[])
"""

#: Every node of a run.
ALL_NODES_SQL: Final = """
    SELECT id FROM jorb WHERE dag_id = $1 AND map_index IS NULL
"""

#: The nodes $2 and every node after them in run $1, through the run's
#: edges (jorb_dependency: job_id waits on depends_on).
DOWNSTREAM_SQL: Final = """
    WITH RECURSIVE reached(id) AS (
        SELECT unnest($2::bigint[])
      UNION
        SELECT d.job_id
          FROM jorb_dependency d
          JOIN reached r ON d.depends_on = r.id
    )
    SELECT j.id FROM jorb j JOIN reached r ON r.id = j.id
     WHERE j.dag_id = $1 AND j.map_index IS NULL
"""

#: The selected jobs, locked in id order: every job row a verb moves is
#: taken BEFORE the run's row, the order a worker finishing a job takes them
#: in (its row, then the run's through jorb_dag_complete).
LOCK_JOBS_SQL: Final = """
    SELECT id, dag_node, state, map_over, map_index
      FROM jorb WHERE id = ANY($1::bigint[])
     ORDER BY id
       FOR UPDATE
"""

#: The children of run $1's mapped nodes named $2.
MAPPED_CHILDREN_SQL: Final = """
    SELECT id FROM jorb
     WHERE dag_id = $1 AND map_index IS NOT NULL AND dag_node = ANY($2::text[])
     ORDER BY id
"""

#: Ask the in-flight jobs among $1 to cancel (jorb_cancel reaches a running
#: one's worker at commit); the clear then fences their executions out.
CANCEL_REQUEST_SQL: Final = f"""
    UPDATE jorb SET cancel_requested = TRUE, updated_at = now()
     WHERE id = ANY($1::bigint[]) AND state IN ({IN_FLIGHT_STATES_SQL})
"""

DELETE_JOBS_SQL: Final = "DELETE FROM jorb WHERE id = ANY($1::bigint[])"

#: The states a clear may start from: every one (a claimed or running node
#: only after its execution was asked to cancel -- the verb refuses it
#: otherwise, before this statement runs).
CLEARABLE_STATES_SQL: Final = ", ".join(f"'{state}'" for state in JOB_STATES)

#: Put nodes back to 'waiting', their attempt's outcome gone, for the run's
#: gate to release again. started_at is cleared too: a child-run node is
#: judged by its child run only once it has started (jorb_dag_node_verdict).
#: attempts is kept, so the next attempt -- and its log -- is numbered after
#: the last.
CLEAR_NODES_SQL: Final = f"""UPDATE jorb
        SET state = 'waiting',
            run_epoch = run_epoch + 1,
            run_at = now(),
            error_count = 0,
            error_message = NULL,
            error_backtrace = NULL,
            result = NULL,
            started_at = NULL,
            finished_at = NULL,
            timeout_at = NULL,
            cancel_requested = FALSE,
            upstream_failed = FALSE,
            branch = NULL,
            skips_downstream = FALSE,
            map_count = NULL,
            wake_on = NULL,
            wake_target = NULL,
            wake_key = NULL,
            wake_at = NULL,
            {REQUEUE_CLEARS_KEYS}
            updated_at = now()
      WHERE id = ANY($1::bigint[])
        AND state IN ({CLEARABLE_STATES_SQL})
  RETURNING id"""

#: A declared DAG's run that had reached its outcome, back to 'queued' for
#: admission under max_active_runs (started_at cleared: admission stamps the
#: new start, which its run timeout counts from).
REQUEUE_RUN_SQL: Final = """
    UPDATE jorb_dag
       SET state = 'queued', started_at = NULL, finished_at = NULL,
           timed_out_at = NULL, updated_at = now()
     WHERE id = $1
"""

#: An anonymous run (no admission) running again at once.
RESTART_RUN_SQL: Final = """
    UPDATE jorb_dag
       SET state = 'running', started_at = now(), finished_at = NULL,
           timed_out_at = NULL, updated_at = now()
     WHERE id = $1
"""

#: A run past its run timeout, timed out no longer (a node of it cleared).
UNTIME_RUN_SQL: Final = """
    UPDATE jorb_dag SET timed_out_at = NULL, updated_at = now() WHERE id = $1
"""

#: Whether run $1 still has a dead-lettered or cancelled job: its outcome
#: stands while it does.
RUN_FAILURES_SQL: Final = """
    SELECT EXISTS (SELECT 1 FROM jorb WHERE dag_id = $1
                     AND state IN ('dead_lettered', 'cancelled'))
"""

ADMIT_SQL: Final = "SELECT jorb_admit_dag_runs($1)"
RELEASE_SQL: Final = "SELECT jorb_release_dag($1)"


@dataclass(frozen=True, slots=True)
class ClearOutcome:
    """What a clear did: the run, the nodes it put back (job ids, names),
    the mapped nodes' children it discarded, the in-flight jobs it asked to
    cancel, and the run's state after."""

    dag_id: int
    job_ids: tuple[int, ...]
    nodes: tuple[str, ...]
    discarded_children: int
    cancelled_running: tuple[int, ...]
    run_state: DagRunState

    def to_json(self) -> dict[str, Any]:
        return {
            "dag_id": self.dag_id,
            "job_ids": list(self.job_ids),
            "nodes": list(self.nodes),
            "discarded_children": self.discarded_children,
            "cancelled_running": list(self.cancelled_running),
            "state": self.run_state.value,
        }


async def _set_settling(db: Database, value: str) -> None:
    await db.query_val("SELECT set_config($1, $2, true)", SETTLING_SETTING, value)


async def clear_dag_run(
    db: Database,
    dag_id: int,
    *,
    nodes: Sequence[str] | None = None,
    downstream: bool = True,
    only_failed: bool = False,
    fresh: bool = True,
    cancel_running: bool = False,
    actor: Actor | None,
    reason: str | None = None,
) -> ClearOutcome:
    """Clear run ``dag_id``'s ``nodes`` (by name) -- and with ``downstream``
    every node after them -- or, ``nodes`` None, every node of the run (see
    the module docstring). ``only_failed`` keeps of those only the
    dead-lettered and cancelled ones (their parked downstream follows them as
    for a retry). ``fresh`` wipes the cleared nodes' DXE checkpoints and
    streams; False resumes from them. ONE transaction (a savepoint of the
    caller's): :class:`DagRunNotFound`, or :class:`OperatingRefused` naming
    an unknown node or a node a worker holds (without ``cancel_running``),
    changes nothing."""
    async with db.transaction():
        run = await db.query_one(RUN_SQL, dag_id)
        if run is None:
            raise DagRunNotFound(dag_id)
        if nodes is None:
            start = [int(r["id"]) for r in await db.query(ALL_NODES_SQL, dag_id)]
            reach = start
        else:
            names = list(dict.fromkeys(nodes))
            if not names:
                raise OperatingRefused("name at least one node to clear")
            found = {
                r["dag_node"]: int(r["id"])
                for r in await db.query(NODES_BY_NAME_SQL, dag_id, names)
            }
            missing = [name for name in names if name not in found]
            if missing:
                raise OperatingRefused(
                    f"DAG run {dag_id} has no node named {', '.join(map(repr, missing))}"
                )
            start = [found[name] for name in names]
            reach = (
                [int(r["id"]) for r in await db.query(DOWNSTREAM_SQL, dag_id, start)]
                if downstream
                else start
            )
        held = await db.query(LOCK_JOBS_SQL, sorted(set(reach)))
        selected = [
            row
            for row in held
            if not only_failed
            or row["state"] in (JobState.DEAD_LETTERED, JobState.CANCELLED)
        ]
        mapped = [row["dag_node"] for row in selected if row["map_over"] is not None]
        children = (
            [int(r["id"]) for r in await db.query(MAPPED_CHILDREN_SQL, dag_id, mapped)]
            if mapped
            else []
        )
        child_rows = await db.query(LOCK_JOBS_SQL, children) if children else []
        in_flight = [
            row for row in [*selected, *child_rows] if row["state"] in IN_FLIGHT_STATES
        ]
        if in_flight and not cancel_running:
            named = ", ".join(
                f"{row['dag_node'] or row['id']}"
                + ("" if row["map_index"] is None else f"[{row['map_index']}]")
                + f" ({row['state']})"
                for row in in_flight
            )
            raise OperatingRefused(
                f"DAG run {dag_id}: a worker holds {named}; cancel it first, or "
                "clear with cancel_running to ask it to stop and clear it anyway"
            )
        cancelled = [int(row["id"]) for row in in_flight]
        job_ids = [int(row["id"]) for row in selected]
        if cancelled:
            await db.execute(CANCEL_REQUEST_SQL, cancelled)

        run = await db.query_one(LOCK_RUN_SQL, dag_id)
        outer = await db.query_val("SELECT current_setting($1, true)", SETTLING_SETTING)
        revived = rearm = False
        async with acting(db, actor, reason):
            await _set_settling(db, str(dag_id))
            if children:
                await db.execute(DELETE_JOBS_SQL, children)
            if job_ids:
                await db.query(CLEAR_NODES_SQL, job_ids)
                if fresh:
                    for wipe in WIPE_DURABLE_STATE_SQL:
                        await db.execute(wipe, job_ids)
                # A run past its run timeout holds every job: one cleared
                # runs again, so the run is timed out no longer.
                if run["timed_out_at"] is not None:
                    await db.execute(UNTIME_RUN_SQL, dag_id)
                    rearm = True
                # A run that had reached its outcome and has no failure left
                # starts again: a declared DAG's through admission. One with
                # a failure left keeps its outcome, and its gate releases the
                # cleared nodes as it releases a retried one.
                if DagRunState(
                    run["state"]
                ) in DAG_RUN_OUTCOMES and not await db.query_val(
                    RUN_FAILURES_SQL, dag_id
                ):
                    revived = rearm = True
                    if run["definition_id"] is not None:
                        await db.execute(REQUEUE_RUN_SQL, dag_id)
                    else:
                        await db.execute(RESTART_RUN_SQL, dag_id)
            await _set_settling(db, outer or "")
        # The run settles once, from everything the clear did -- outside the
        # operator's statements: what its gate moves after (a node released,
        # one skipped) is the engine's, as after any outcome.
        if revived and run["definition_id"] is not None:
            await db.query_val(ADMIT_SQL, run["definition_id"])
        await db.query_val(RELEASE_SQL, dag_id)
        if rearm and run["run_timeout_seconds"] is not None:
            await rearm_run_timeout(
                db, dag_id=dag_id, seconds=int(run["run_timeout_seconds"])
            )
        state = DagRunState(
            await db.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)
        )
    if job_ids:
        OPERATOR_ACTIONS.inc_tuple(("clear" if nodes is not None else "rerun",))
    return ClearOutcome(
        dag_id=dag_id,
        job_ids=tuple(job_ids),
        nodes=tuple(row["dag_node"] or str(row["id"]) for row in selected),
        discarded_children=len(children),
        cancelled_running=tuple(cancelled),
        run_state=state,
    )


async def rerun_dag_run(
    db: Database,
    dag_id: int,
    *,
    only_failed: bool = False,
    fresh: bool = True,
    cancel_running: bool = False,
    actor: Actor | None,
    reason: str | None = None,
) -> ClearOutcome:
    """Run ``dag_id`` again IN PLACE: every node of it cleared (``only_failed``:
    its dead-lettered and cancelled ones), the run back through admission
    (:func:`clear_dag_run` with no nodes named). The run keeps its identity --
    one run per logical instant -- and its jobs keep their history."""
    return await clear_dag_run(
        db,
        dag_id,
        nodes=None,
        only_failed=only_failed,
        fresh=fresh,
        cancel_running=cancel_running,
        actor=actor,
        reason=reason,
    )


# =============================================================================
# Mark
# =============================================================================

#: The job a mark reads first: its state, its run, and what could overturn
#: a mark of it (a child run still going, children still to run).
MARK_TARGET_SQL: Final = f"""
    SELECT j.id, j.state, j.dag_id, j.dag_node, j.map_over, j.map_count,
           j.run_group,
           (SELECT k.id FROM jorb_dag k
             WHERE k.parent_job_id = j.id
               AND k.state IN ('queued', 'running')) AS live_child_run,
           (SELECT count(*) FROM jorb c
             WHERE j.map_over IS NOT NULL AND c.dag_id = j.dag_id
               AND c.dag_node = j.dag_node AND c.map_index IS NOT NULL
               AND c.state IN ({LIVE_STATES_SQL})) AS live_children
      FROM jorb j WHERE j.id = $1
"""

#: The mark itself: the outcome, and the attempt it replaces gone. ($1 job,
#: $2 state, $3 result (finished), $4 the dead letter's error)
MARK_SQL: Final = f"""UPDATE jorb
        SET state = $2::text,
            result = CASE WHEN $2::text = 'finished' THEN $3::jsonb END,
            error_message = CASE WHEN $2::text = 'dead_lettered' THEN $4::text END,
            error_backtrace = NULL,
            branch = NULL,
            skips_downstream = FALSE,
            upstream_failed = FALSE,
            cancel_requested = FALSE,
            timeout_at = NULL,
            wake_on = NULL,
            wake_target = NULL,
            wake_key = NULL,
            wake_at = NULL,
            run_epoch = run_epoch + 1,
            finished_at = now(),
            updated_at = now()
      WHERE id = $1
        AND state IN ({MARK_SOURCE_STATES_SQL})
        AND state <> $2::text
  RETURNING id, state, dag_id"""


@dataclass(frozen=True, slots=True)
class MarkOutcome:
    """What a mark did: the job, the state it left, the state it set, and
    its run's state after (None for a job of no run)."""

    job_id: int
    previous: JobState
    state: JobState
    dag_id: int | None
    run_state: DagRunState | None

    def to_json(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "previous": self.previous.value,
            "state": self.state.value,
            "dag_id": self.dag_id,
            "run_state": None if self.run_state is None else self.run_state.value,
        }


def markable_state(state: JobState | str) -> JobState:
    """``state`` when it is an outcome an operator may mark
    (:data:`~hyperdjango.jobs.lifecycle.MARKABLE_STATES`), else
    :class:`OperatingRefused` naming them."""
    value = state.value if isinstance(state, JobState) else state
    if value not in MARKABLE_STATES:
        raise OperatingRefused(
            f"a job is marked {', '.join(MARKABLE_STATES)}, not {value!r}"
        )
    return JobState(value)


async def mark_job(
    db: Database,
    job_id: int,
    state: JobState | str,
    *,
    result: JSONValue = None,
    actor: Actor | None,
    reason: str | None = None,
) -> MarkOutcome:
    """Set job ``job_id``'s outcome to ``state`` by hand (see the module
    docstring): ``result`` is a finished job's stored result (a JSON value,
    refused by name when it has none; only with finished), ``reason`` the
    dead letter's error and the history's reason. :class:`JobNotFound`, or
    :class:`OperatingRefused` naming why, changes nothing."""
    target = markable_state(state)
    if result is not None and target is not JobState.FINISHED:
        raise OperatingRefused("a result is only given when marking a job finished")
    try:
        stored = nullable_jsonb(result)
    except ValueError as refused:
        raise OperatingRefused(f"the result has no JSON form: {refused}") from refused
    async with db.transaction():
        row = await db.query_one(MARK_TARGET_SQL, job_id)
        if row is None:
            raise JobNotFound(job_id)
        current = JobState(row["state"])
        label = f"Job {job_id}" + (
            "" if row["dag_node"] is None else f" (node {row['dag_node']})"
        )
        if current.value in IN_FLIGHT_STATES:
            raise OperatingRefused(
                f"{label} is {current.value}: a worker holds it; cancel it first"
            )
        if current is target:
            raise OperatingRefused(f"{label} is already {target.value}")
        if row["live_child_run"] is not None:
            raise OperatingRefused(
                f"{label} follows child DAG run {row['live_child_run']}, which is "
                "still going: its outcome would overturn the mark (cancel it first)"
            )
        if row["live_children"]:
            raise OperatingRefused(
                f"{label} is a mapped node with {row['live_children']} child job(s) "
                "still to run: their outcome would overturn the mark (cancel or "
                "mark them, or clear the node)"
            )
        error = None
        if target is JobState.DEAD_LETTERED:
            error = (
                "marked dead_lettered by "
                + (
                    "the engine"
                    if actor is None
                    else actor_text(actor.id, actor.via.value)
                )
                + (f": {reason}" if reason else "")
            )
        dag_id: int | None = row["dag_id"]
        outer = await db.query_val("SELECT current_setting($1, true)", SETTLING_SETTING)
        async with acting(db, actor, reason):
            # The mark is the operator's; the run's gate settling after it is
            # the engine's (below), so the mark does not settle it itself.
            if dag_id is not None:
                await _set_settling(db, str(dag_id))
            marked = await db.query_one(MARK_SQL, job_id, target.value, stored, error)
            if dag_id is not None:
                await _set_settling(db, outer or "")
            if marked is None:
                raise OperatingRefused(f"{label} moved on before it could be marked")
        # Its dependents follow as from a worker's outcome: a run's nodes
        # through its gate, a job waiting on it (waitfor_job, its run group)
        # through the wakes the worker runs after a finish.
        if dag_id is not None:
            await db.query_val(RELEASE_SQL, dag_id)
        if target is JobState.FINISHED:
            await db.query(STMTS["enqueue-next-self-finished"], job_id)
            if row["run_group"] is not None:
                await db.query(
                    STMTS["enqueue-next-if-peer-group-is-finished"], row["run_group"]
                )
        run_state: DagRunState | None = None
        if dag_id is not None:
            run_state = DagRunState(
                await db.query_val(
                    "SELECT state FROM jorb_dag WHERE id = $1", row["dag_id"]
                )
            )
    OPERATOR_ACTIONS.inc_tuple(("mark",))
    return MarkOutcome(
        job_id=job_id,
        previous=current,
        state=target,
        dag_id=row["dag_id"],
        run_state=run_state,
    )


async def mark_dag_node(
    db: Database,
    dag_id: int,
    node: str,
    state: JobState | str,
    *,
    result: JSONValue = None,
    actor: Actor | None,
    reason: str | None = None,
) -> MarkOutcome:
    """:func:`mark_job` on run ``dag_id``'s node ``node`` (by name; a mapped
    node itself, never one of its children -- a child is marked by its job
    id)."""
    if await db.query_val("SELECT 1 FROM jorb_dag WHERE id = $1", dag_id) is None:
        raise DagRunNotFound(dag_id)
    found = await db.query(NODES_BY_NAME_SQL, dag_id, [node])
    if not found:
        raise OperatingRefused(f"DAG run {dag_id} has no node named {node!r}")
    return await mark_job(
        db, int(found[0]["id"]), state, result=result, actor=actor, reason=reason
    )


# =============================================================================
# Cancel a run
# =============================================================================

#: The live jobs of run $1 and of its child runs (transitively) still going.
RUN_LIVE_JOBS_SQL: Final = f"""
    WITH RECURSIVE runs(id) AS (
        SELECT $1::bigint
      UNION
        SELECT k.id FROM jorb_dag k JOIN runs r ON k.parent_dag_id = r.id
         WHERE k.state IN ('queued', 'running')
    )
    SELECT j.id FROM jorb j JOIN runs r ON j.dag_id = r.id
     WHERE j.state IN ({LIVE_STATES_SQL})
     ORDER BY j.id
"""


@dataclass(frozen=True, slots=True)
class CancelRunOutcome:
    """What a run's cancel did: the jobs it reached (cancelled outright, or
    asked to stop) and the run's state after."""

    dag_id: int
    job_ids: tuple[int, ...]
    reached: int
    run_state: DagRunState

    def to_json(self) -> dict[str, Any]:
        return {
            "dag_id": self.dag_id,
            "job_ids": list(self.job_ids),
            "reached": self.reached,
            "state": self.run_state.value,
        }


async def cancel_dag_run(
    db: Database, dag_id: int, *, actor: Actor | None, reason: str | None = None
) -> CancelRunOutcome:
    """Cancel every live job of run ``dag_id`` and of the child runs its
    nodes started (one statement, the cancel verb's: queued and waiting jobs
    cancelled, claimed and running ones asked to stop); the run's outcome
    follows from its jobs (cancelled). :class:`DagRunNotFound` for no such
    run; a run with nothing live is answered with nothing reached."""
    async with db.transaction():
        if await db.query_val("SELECT 1 FROM jorb_dag WHERE id = $1", dag_id) is None:
            raise DagRunNotFound(dag_id)
        live = [int(r["id"]) for r in await db.query(RUN_LIVE_JOBS_SQL, dag_id)]
        reached = 0
        if live:
            async with acting(db, actor, reason):
                reached = len(await db.query(CANCEL_MANY_SQL, live))
        state = DagRunState(
            await db.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)
        )
    if reached:
        OPERATOR_ACTIONS.inc_tuple(("cancel_run",))
    return CancelRunOutcome(
        dag_id=dag_id, job_ids=tuple(live), reached=reached, run_state=state
    )


# =============================================================================
# One job: cancel, retry, rerun, delete, re-prioritise, re-pin
# =============================================================================
#
# Each verb is the shared statement (hyperdjango.jobs.db's -- the same one the
# client and the live feed run) inside the operator's transaction, answered
# as an outcome; a job that does not exist is JobNotFound and a state the verb
# will not touch is OperatingRefused naming the state the job is in NOW (read
# after the statement declined, so the refusal never quotes a snapshot from
# before a concurrent operator moved it).

JOB_STATE_SQL: Final = "SELECT state FROM jorb WHERE id = $1"

#: The states of the jobs among $1 that exist (a verb over many reads them
#: once, after its one statement).
JOB_STATES_SQL: Final = "SELECT id, state FROM jorb WHERE id = ANY($1::bigint[])"

#: Delete one job, answering the state it was in (its history, steps and logs
#: cascade with it).
DELETE_JOB_SQL: Final = "DELETE FROM jorb WHERE id = $1 RETURNING state"

#: Delete the jobs among $1, answering each deleted one's id and state.
DELETE_JOBS_SQL: Final = (
    "DELETE FROM jorb WHERE id = ANY($1::bigint[]) RETURNING id, state"
)

#: Why a cancel declined: the job is past every live state.
CANCEL_REFUSED: Final = "it already has its outcome"
#: Why a retry declined.
RETRY_REFUSED: Final = f"only a {' or '.join(jobsdb.RETRYABLE_STATES)} job is retried"
#: Why a rerun declined.
RERUN_REFUSED: Final = f"only a {', '.join(jobsdb.RERUNNABLE_STATES)} job is rerun"
#: Why a dead-letter retry declined.
DEAD_LETTER_REFUSED: Final = "only a dead_lettered job is a dead letter to retry"
#: Why a delete over many left an id that exists (it was not there: JobNotFound).
DELETE_REFUSED: Final = "it was not deleted"


def _refused(job_id: int, state: str | None, wanted: str) -> Exception:
    """:class:`JobNotFound` for a job with no state (none), else
    :class:`OperatingRefused` naming its state and ``wanted`` (the states the
    verb takes)."""
    if state is None:
        return JobNotFound(job_id)
    return OperatingRefused(f"Job {job_id} is {state}: {wanted}")


async def _refusal(db: Database, job_id: int, wanted: str) -> Exception:
    """Why job ``job_id`` was not moved, read now (:func:`_refused`)."""
    return _refused(job_id, await db.query_val(JOB_STATE_SQL, job_id), wanted)


@dataclass(frozen=True, slots=True)
class CancelOutcome:
    """What a job's cancel did: the job, its state after, and whether a
    cancellation was REQUESTED of the worker holding it (a claimed or running
    job stops at its next await point; a queued or waiting one is cancelled
    outright)."""

    job_id: int
    state: JobState
    cancel_requested: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "state": self.state.value,
            "cancel_requested": self.cancel_requested,
        }


@dataclass(frozen=True, slots=True)
class RequeueOutcome:
    """What a job's retry or rerun did: the job (it keeps its id), the state
    it was requeued into (queued, or waiting for a job it still waits on),
    and whether its DXE checkpoints and streams were wiped (``fresh``: a
    rerun's default; a retry keeps them)."""

    job_id: int
    state: JobState
    fresh: bool

    def to_json(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "state": self.state.value, "fresh": self.fresh}


@dataclass(frozen=True, slots=True)
class DeleteOutcome:
    """What a job's delete did: the job, gone with its history, and the
    state it was in."""

    job_id: int
    state: JobState

    def to_json(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "state": self.state.value, "deleted": True}


@dataclass(frozen=True, slots=True)
class EditOutcome:
    """What a re-prioritise or a re-pin did: the job and the claim gates it
    now carries (a queued or waiting job's priority and app version)."""

    job_id: int
    priority: int
    app_version: str | None

    def to_json(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "priority": self.priority,
            "app_version": self.app_version,
        }


@dataclass(frozen=True, slots=True)
class ForkOutcome:
    """What a fork made: the NEW job, the job it was forked from, the step
    it executes first, how many checkpoints it was given (they fast-forward),
    and the queue and priority it runs at."""

    job_id: int
    source_job_id: int
    from_step: int
    steps_copied: int
    queue: str
    priority: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "job_id": self.job_id,
            "source_job_id": self.source_job_id,
            "from_step": self.from_step,
            "steps_copied": self.steps_copied,
            "queue": self.queue,
            "priority": self.priority,
        }


#: One job's outcome among a verb over many.
type JobOutcome = CancelOutcome | RequeueOutcome | DeleteOutcome | EditOutcome


@dataclass(frozen=True, slots=True)
class ManyOutcome:
    """A verb over many jobs: each one's outcome, in the order asked, and the
    ids it refused with why (a refusal does not stop the rest)."""

    outcomes: tuple[JobOutcome, ...]
    refused: tuple[tuple[int, str], ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "outcomes": [outcome.to_json() for outcome in self.outcomes],
            "refused": [
                {"job_id": job_id, "detail": detail} for job_id, detail in self.refused
            ],
        }


async def cancel_job(
    db: Database, job_id: int, *, actor: Actor | None, reason: str | None = None
) -> CancelOutcome:
    """Cancel job ``job_id`` wherever it is in its life (``db.CANCEL_SQL``,
    the one cancel statement): a queued or waiting job cancelled, a claimed
    or running one asked to stop. :class:`JobNotFound`, or
    :class:`OperatingRefused` for a job that already has its outcome.
    ``actor`` None: an application's own call, no one recorded."""
    async with operator_transaction(db, actor, reason):
        row = await db.query_one(jobsdb.CANCEL_SQL, job_id)
        if row is None:
            raise await _refusal(db, job_id, CANCEL_REFUSED)
    return CancelOutcome(
        job_id=job_id,
        state=JobState(row["state"]),
        cancel_requested=bool(row["cancel_requested"]),
    )


async def cancel_jobs(
    db: Database,
    job_ids: Sequence[int],
    *,
    actor: Actor | None,
    reason: str | None = None,
) -> ManyOutcome:
    """:func:`cancel_job` over ``job_ids`` as ONE statement
    (``db.CANCEL_MANY_SQL``, the same guard and CASE): each job's outcome in
    the order asked (an id asked twice answers once), and each refused id
    with why -- read once, after the statement."""
    asked = list(dict.fromkeys(job_ids))
    if not asked:
        return ManyOutcome(outcomes=(), refused=())
    async with operator_transaction(db, actor, reason):
        rows = await db.query(jobsdb.CANCEL_MANY_SQL, asked)
    moved: dict[int, JobOutcome] = {
        int(row["id"]): CancelOutcome(
            job_id=int(row["id"]),
            state=JobState(row["state"]),
            cancel_requested=bool(row["cancel_requested"]),
        )
        for row in rows
    }
    return await _many(db, asked, moved, CANCEL_REFUSED)


async def retry_job(
    db: Database, job_id: int, *, actor: Actor | None, reason: str | None = None
) -> RequeueOutcome:
    """Requeue job ``job_id`` that did not succeed -- dead-lettered or
    cancelled -- with a fresh error budget and its checkpoints kept
    (``db.retry_job``). A finished job is not retried: its rerun is asked for
    by name (:func:`rerun_job`)."""
    async with operator_transaction(db, actor, reason):
        requeued = await jobsdb.retry_job(db, job_id)
        if requeued is None:
            raise await _refusal(db, job_id, RETRY_REFUSED)
        state = JobState(await db.query_val(JOB_STATE_SQL, job_id))
    return RequeueOutcome(job_id=job_id, state=state, fresh=False)


async def retry_jobs(
    db: Database,
    job_ids: Sequence[int],
    *,
    actor: Actor | None,
    reason: str | None = None,
) -> ManyOutcome:
    """:func:`retry_job` over ``job_ids`` as ONE statement
    (``db.retry_jobs``, the same guarded requeue): each job's outcome in the
    order asked, and each refused id with why."""
    asked = list(dict.fromkeys(job_ids))
    if not asked:
        return ManyOutcome(outcomes=(), refused=())
    async with operator_transaction(db, actor, reason):
        requeued = set(await jobsdb.retry_jobs(db, asked))
    states = {
        int(row["id"]): str(row["state"])
        for row in await db.query(JOB_STATES_SQL, asked)
    }
    outcomes: list[RequeueOutcome] = []
    refused: list[tuple[int, str]] = []
    for job_id in asked:
        if job_id in requeued:
            outcomes.append(
                RequeueOutcome(
                    job_id=job_id, state=JobState(states[job_id]), fresh=False
                )
            )
        else:
            refused.append(
                (job_id, str(_refused(job_id, states.get(job_id), RETRY_REFUSED)))
            )
    return ManyOutcome(outcomes=tuple(outcomes), refused=tuple(refused))


async def retry_dead_letter(
    db: Database, job_id: int, *, actor: Actor, reason: str | None = None
) -> RequeueOutcome:
    """Requeue dead-lettered job ``job_id`` -- one dead letter, by id
    (``db.requeue_dead_letters`` over a one-id selection: a cancelled job is
    not a dead letter, so it is refused here where :func:`retry_job` takes
    it). :class:`JobNotFound`, or :class:`OperatingRefused` naming its
    state."""
    async with operator_transaction(db, actor, reason):
        requeued = await jobsdb.requeue_dead_letters(
            db, jobsdb.DeadLetterSelection(job_ids=(job_id,))
        )
        if not requeued:
            raise await _refusal(db, job_id, DEAD_LETTER_REFUSED)
        state = JobState(await db.query_val(JOB_STATE_SQL, job_id))
    return RequeueOutcome(job_id=job_id, state=state, fresh=False)


async def rerun_job(
    db: Database,
    job_id: int,
    *,
    fresh: bool = True,
    actor: Actor | None,
    reason: str | None = None,
) -> RequeueOutcome:
    """RUN job ``job_id`` AGAIN, a finished one included -- its side effects
    repeated (``db.rerun_job``): ``fresh`` wipes its DXE checkpoints and
    durable streams so it re-executes from step 1; False resumes from them."""
    async with operator_transaction(db, actor, reason):
        requeued = await jobsdb.rerun_job(db, job_id, reset_errors=True, fresh=fresh)
        if requeued is None:
            raise await _refusal(db, job_id, RERUN_REFUSED)
        state = JobState(await db.query_val(JOB_STATE_SQL, job_id))
    return RequeueOutcome(job_id=job_id, state=state, fresh=fresh)


async def delete_job(db: Database, job_id: int) -> DeleteOutcome:
    """Delete job ``job_id`` for good, with its history (no one is recorded:
    the history goes with it). :class:`JobNotFound` when there is none."""
    state = await db.query_val(DELETE_JOB_SQL, job_id)
    if state is None:
        raise JobNotFound(job_id)
    return DeleteOutcome(job_id=job_id, state=JobState(state))


async def delete_jobs(db: Database, job_ids: Sequence[int]) -> ManyOutcome:
    """:func:`delete_job` over ``job_ids`` as ONE statement: each deleted
    job's outcome in the order asked, and each id that was not there refused
    as :class:`JobNotFound` (no one is recorded: the history goes too)."""
    asked = list(dict.fromkeys(job_ids))
    if not asked:
        return ManyOutcome(outcomes=(), refused=())
    rows = await db.query(DELETE_JOBS_SQL, asked)
    moved: dict[int, JobOutcome] = {
        int(row["id"]): DeleteOutcome(
            job_id=int(row["id"]), state=JobState(row["state"])
        )
        for row in rows
    }
    return await _many(db, asked, moved, DELETE_REFUSED)


async def fork_job(
    db: Database,
    job_id: int,
    *,
    from_step: int = 1,
    from_failure: bool = False,
    queue: str | None = None,
    priority: int | None = None,
    kwargs_override: dict[str, JSONValue] | None = None,
    app_version: str | None = None,
    actor: Actor | None,
    reason: str | None = None,
) -> ForkOutcome:
    """Fork job ``job_id`` into a NEW job (``db.fork_job``, the one fork
    statement): from ``from_step``, or with ``from_failure`` from its first
    failed step. The caller checked ``priority`` against its deployment's
    ceiling. The fork's ``enqueued`` history row names ``actor`` (and
    ``reason``). :class:`JobNotFound` for no such job (read after the fork
    declined); ``db.ForkRefused`` names every other refusal (a step past the
    recorded ones, no failure to fork from)."""
    try:
        async with operator_transaction(db, actor, reason):
            if from_failure:
                forked = await jobsdb.fork_job_from_failure(
                    db,
                    job_id,
                    queue=queue,
                    priority=priority,
                    kwargs_override=kwargs_override,
                    app_version=app_version,
                )
            else:
                forked = await jobsdb.fork_job(
                    db,
                    job_id,
                    from_step=from_step,
                    queue=queue,
                    priority=priority,
                    kwargs_override=kwargs_override,
                    app_version=app_version,
                )
    except jobsdb.ForkRefused as refused:
        if await db.query_val(JOB_STATE_SQL, job_id) is None:
            raise JobNotFound(job_id) from refused
        raise
    return ForkOutcome(
        job_id=int(forked["job_id"]),
        source_job_id=job_id,
        from_step=int(forked["from_step"]),
        steps_copied=int(forked["steps_copied"]),
        queue=str(forked["queue"]),
        priority=int(forked["priority"]),
    )


#: A claim gate is edited only while the job waits for a claim.
PRE_CLAIM: Final = "only a queued or waiting job's claim gates are edited"
#: The job's claim gates after an edit.
CLAIM_GATES_SQL: Final = "SELECT priority, app_version FROM jorb WHERE id = $1"


async def _edited(db: Database, job_id: int, moved: int) -> EditOutcome:
    if moved == 0:
        raise await _refusal(db, job_id, PRE_CLAIM)
    row = await db.query_one(CLAIM_GATES_SQL, job_id)
    return EditOutcome(
        job_id=job_id, priority=int(row["priority"]), app_version=row["app_version"]
    )


async def set_priority(
    db: Database,
    job_id: int,
    priority: int,
    *,
    actor: Actor | None,
    reason: str | None = None,
) -> EditOutcome:
    """Re-prioritise queued or waiting job ``job_id`` (``db.UPDATE_PRIORITY_SQL``,
    the shared state guard); the caller checked ``priority`` against its
    deployment's ceiling. Recorded in the job's history as a
    ``priority_set`` edit (before and after) naming ``actor``. Refused for
    any other state, by name."""
    async with operator_transaction(db, actor, reason):
        moved = await db.execute(jobsdb.UPDATE_PRIORITY_SQL, job_id, priority)
        return await _edited(db, job_id, moved)


async def set_app_version(
    db: Database,
    job_id: int,
    app_version: str | None,
    *,
    actor: Actor | None,
    reason: str | None = None,
) -> EditOutcome:
    """Re-pin (``None``: unpin) queued or waiting job ``job_id``
    (``db.update_job_app_version``, the shared verb and its validator: a
    version an enqueue would refuse is its ValueError, as malformed input).
    Recorded in the job's history as an ``app_version_set`` edit naming
    ``actor``."""
    async with operator_transaction(db, actor, reason):
        moved = await jobsdb.update_job_app_version(db, job_id, app_version)
        return await _edited(db, job_id, 1 if moved else 0)


async def set_priorities(
    db: Database,
    job_ids: Sequence[int],
    priority: int,
    *,
    actor: Actor | None,
    reason: str | None = None,
) -> ManyOutcome:
    """:func:`set_priority` over ``job_ids`` as ONE statement
    (``db.UPDATE_PRIORITY_MANY_SQL``, the same state guard and the same
    ``priority_set`` history edit naming ``actor``): each edited job's
    :class:`EditOutcome` in the order asked, and each id refused with why
    (no such job, already claimed). The caller checked ``priority`` against
    its deployment's ceiling."""
    asked = list(dict.fromkeys(job_ids))
    if not asked:
        return ManyOutcome(outcomes=(), refused=())
    async with operator_transaction(db, actor, reason):
        rows = await db.query(jobsdb.UPDATE_PRIORITY_MANY_SQL, asked, priority)
    moved: dict[int, JobOutcome] = {
        int(row["id"]): EditOutcome(
            job_id=int(row["id"]),
            priority=int(row["priority"]),
            app_version=row["app_version"],
        )
        for row in rows
    }
    return await _many(db, asked, moved, PRE_CLAIM)


async def _many(
    db: Database, asked: list[int], moved: dict[int, JobOutcome], wanted: str
) -> ManyOutcome:
    """The :class:`ManyOutcome` of one statement over ``asked``: ``moved``'s
    outcomes in the order asked, and why each other id was not moved (its
    state read once, now)."""
    left = [job_id for job_id in asked if job_id not in moved]
    states = (
        {
            int(row["id"]): str(row["state"])
            for row in await db.query(JOB_STATES_SQL, left)
        }
        if left
        else {}
    )
    return ManyOutcome(
        outcomes=tuple(moved[job_id] for job_id in asked if job_id in moved),
        refused=tuple(
            (job_id, str(_refused(job_id, states.get(job_id), wanted)))
            for job_id in left
        ),
    )


async def many[T: (CancelOutcome, RequeueOutcome, DeleteOutcome)](
    job_ids: Sequence[int], verb: Callable[[int], Awaitable[T]]
) -> ManyOutcome:
    """``verb`` over ``job_ids`` in order, each refusal (no such job, a state
    the verb will not touch) kept beside the outcomes rather than stopping
    the rest."""
    outcomes: list[T] = []
    refused: list[tuple[int, str]] = []
    for job_id in job_ids:
        try:
            outcomes.append(await verb(job_id))
        except (JobNotFound, OperatingRefused) as no:
            refused.append((job_id, str(no)))
    return ManyOutcome(outcomes=tuple(outcomes), refused=tuple(refused))


__all__ = [
    "ACTOR_ID_SETTING",
    "ACTOR_VIA_SETTING",
    "MAX_REASON_LENGTH",
    "REASON_SETTING",
    "CancelOutcome",
    "CancelRunOutcome",
    "ClearOutcome",
    "DagRunNotFound",
    "DeleteOutcome",
    "EditOutcome",
    "ForkOutcome",
    "JobNotFound",
    "JobOutcome",
    "ManyOutcome",
    "MarkOutcome",
    "OperatingRefused",
    "RequeueOutcome",
    "cancel_dag_run",
    "cancel_job",
    "cancel_jobs",
    "clear_dag_run",
    "delete_job",
    "delete_jobs",
    "fork_job",
    "many",
    "rerun_job",
    "retry_dead_letter",
    "retry_job",
    "retry_jobs",
    "set_app_version",
    "set_priority",
    "set_priorities",
    "acting",
    "actor_text",
    "operator_transaction",
    "mark_dag_node",
    "mark_job",
    "markable_state",
    "rerun_dag_run",
]
