"""What an application declares in code: schedules, kept in ``jorb_schedule``,
and DAGs, kept in ``jorb_dag_definition``.

``queue.dag(nightly)`` declares a DAG (``@dag``, :mod:`hyperdjango.jobs.dags`)
on a queue; when the queue starts each declaration is written to
``jorb_dag_definition`` by its name (:func:`sync_dag_definitions`): created
when absent, brought to the declaration when its graph, queue, description
or limits differ, left alone when it matches -- one statement per DAG, so
replicas booting together converge on one row. A definition whose limits
grew admits the runs its new room allows.

``queue.schedule(RetentionSweep, every_seconds=3600)`` declares a recurring job; when
the queue's workers start (``JobQueue.install`` / ``sync_schedules``), each
declaration is written to ``jorb_schedule`` by its name: created when absent,
brought to the declaration when it differs (the job, its arguments, its
tenant, its queue, its timing and its safety knobs), left alone when it
matches. The code is the source of truth for what it declares, and only for
that: a schedule an operator added (``hyper jobs schedules add``) is never
touched, and whether a declared schedule is ENABLED is operational state (an
operator disabling it, the engine disabling it at its ``disable_after_failures``),
so a sync never re-enables one.

A declaration's timing is a cron expression (``cron=``: five fields, or six
with seconds) or an interval (``every_seconds=``: any positive number of seconds,
ticking at ``anchor + k * every_seconds`` -- ``hyperdjango.jobs.timing``).

Fired by the engine's scheduler -- the embedded fleet's housekeeping thread,
or a ``hyper jobs scheduler`` process -- once per tick across every
process, as a job: retried, dead-lettered, visible in the admin.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.database import Database
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger

from .admin_api import AdminAPI, ScheduleNameTaken
from .dags import DeclaredDag
from .schedule_spec import ScheduleSpec


@dataclass(frozen=True, slots=True)
class SyncReport:
    """What one sync did, by schedule name."""

    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()


#: The advisory-lock namespace a declared schedule's sync is serialised
#: under, by schedule name (``hyperdjango.locks.locked_key``).
DECLARED_SYNC_LOCK_NAMESPACE: Final = "jorb_schedule_declared"


async def sync_declared(
    db: Database, schedules: Sequence[ScheduleSpec], *, priority_ceiling: int
) -> SyncReport:
    """Bring each declared schedule's row to its declaration (see the module
    docstring), through the admin verbs -- the one place a schedule is
    created or changed, with their checks.

    SAFE BESIDE ITSELF IN ANY NUMBER OF PROCESSES: replicas of one
    application boot together and every one of them syncs the same
    declarations. Each schedule's read-compare-write runs in one transaction
    holding a lock on the schedule's NAME (``locked_key``), so the second
    replica waits for the first to commit and then reads the row it wrote --
    unchanged, nothing to do -- rather than both finding it absent and the
    second's INSERT raising ``ScheduleNameTaken`` out of its startup. A name
    taken by a writer that does not take the lock (an operator's
    ``schedules add`` racing the boot) is the same answer: the create's
    savepoint takes the violation back and the row it lost to is read and
    compared like any other."""
    api = AdminAPI(db, priority_ceiling=priority_ceiling)
    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    for declared in schedules:
        async with db.transaction():
            await locked_key(db, DECLARED_SYNC_LOCK_NAMESPACE, declared.name)
            outcome = await _sync_one(api, declared)
        if outcome == "created":
            created.append(declared.name)
        elif outcome == "updated":
            updated.append(declared.name)
        else:
            unchanged.append(declared.name)
    if created or updated:
        logger.info(
            "declared schedules: {created} created, {updated} brought to their "
            "declaration",
            created=created,
            updated=updated,
        )
    return SyncReport(tuple(created), tuple(updated), tuple(unchanged))


async def _sync_one(api: AdminAPI, declared: ScheduleSpec) -> str:
    """Create, update or leave one declared schedule, inside the caller's
    transaction (which holds its name's lock); which of the three it did."""
    row = await api.get_schedule(declared.name)
    if row is None:
        try:
            # a savepoint: a lost race on the name takes only this INSERT back
            async with api.db.transaction():
                await api.create_schedule(declared, created_by=SYSTEM_ACTOR)
            return "created"
        except ScheduleNameTaken:
            row = await api.get_schedule(declared.name)
            if row is None:
                # taken and gone again between the two statements: whoever
                # deleted it decided, and this boot leaves it to them
                return "unchanged"
    changes = {k: v for k, v in declared.fields().items() if row[k] != v}
    if not changes:
        return "unchanged"
    await api.update_schedule(declared.name, **changes)
    return "updated"


#: One declared DAG written to its definition row: inserted when absent,
#: updated only when something it owns differs (the WHERE makes an unchanged
#: row return nothing and write nothing), in ONE statement -- so replicas
#: syncing together converge without a lock. ``created`` tells an insert
#: from an update.
SYNC_DAG_DEFINITION_SQL: Final = """
    INSERT INTO jorb_dag_definition (
        name, queue, description, spec, spec_hash, max_active_runs,
        max_active_jobs, params_schema, sla_seconds, sla_anchor,
        run_timeout_seconds, on_finished, on_failed, on_sla_miss,
        on_update_assets, on_update_mode, result_store
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15,
              $16, $17)
    ON CONFLICT (name) DO UPDATE
       SET queue = EXCLUDED.queue,
           description = EXCLUDED.description,
           spec = EXCLUDED.spec,
           spec_hash = EXCLUDED.spec_hash,
           max_active_runs = EXCLUDED.max_active_runs,
           max_active_jobs = EXCLUDED.max_active_jobs,
           params_schema = EXCLUDED.params_schema,
           sla_seconds = EXCLUDED.sla_seconds,
           sla_anchor = EXCLUDED.sla_anchor,
           run_timeout_seconds = EXCLUDED.run_timeout_seconds,
           on_finished = EXCLUDED.on_finished,
           on_failed = EXCLUDED.on_failed,
           on_sla_miss = EXCLUDED.on_sla_miss,
           on_update_assets = EXCLUDED.on_update_assets,
           on_update_mode = EXCLUDED.on_update_mode,
           result_store = EXCLUDED.result_store,
           updated_at = now()
     WHERE (jorb_dag_definition.queue, jorb_dag_definition.description,
            jorb_dag_definition.spec_hash, jorb_dag_definition.max_active_runs,
            jorb_dag_definition.max_active_jobs, jorb_dag_definition.params_schema,
            jorb_dag_definition.sla_seconds, jorb_dag_definition.sla_anchor,
            jorb_dag_definition.run_timeout_seconds, jorb_dag_definition.on_finished,
            jorb_dag_definition.on_failed, jorb_dag_definition.on_sla_miss,
            jorb_dag_definition.on_update_assets, jorb_dag_definition.on_update_mode,
            jorb_dag_definition.result_store)
           IS DISTINCT FROM
           (EXCLUDED.queue, EXCLUDED.description, EXCLUDED.spec_hash,
            EXCLUDED.max_active_runs, EXCLUDED.max_active_jobs,
            EXCLUDED.params_schema, EXCLUDED.sla_seconds, EXCLUDED.sla_anchor,
            EXCLUDED.run_timeout_seconds, EXCLUDED.on_finished,
            EXCLUDED.on_failed, EXCLUDED.on_sla_miss, EXCLUDED.on_update_assets,
            EXCLUDED.on_update_mode, EXCLUDED.result_store)
    RETURNING id, (xmax = 0) AS created
"""


async def sync_dag_definitions(
    db: Database, dags: Sequence[DeclaredDag], *, queue: str
) -> SyncReport:
    """Write each DAG declared on ``queue`` to ``jorb_dag_definition`` (see
    the module docstring): created, brought to its declaration, or left
    alone. An updated definition's limits may have grown, so the runs its
    new room allows are admitted (``jorb_admit_dag_runs``)."""
    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    for declared in dags:
        row = await db.query_one(
            SYNC_DAG_DEFINITION_SQL,
            declared.name,
            queue,
            declared.description,
            declared.spec.to_json(),
            declared.spec_hash,
            declared.max_active_runs,
            declared.max_active_jobs,
            declared.params_schema,
            declared.sla_seconds,
            declared.sla_anchor.value,
            declared.run_timeout_seconds,
            declared.on_finished,
            declared.on_failed,
            declared.on_sla_miss,
            None if declared.on_update is None else list(declared.on_update.assets),
            None if declared.on_update is None else declared.on_update.mode.value,
            None if declared.result_store is None else declared.result_store.name,
        )
        if row is None:
            unchanged.append(declared.name)
        elif row["created"]:
            created.append(declared.name)
        else:
            updated.append(declared.name)
            await db.query_val("SELECT jorb_admit_dag_runs($1)", row["id"])
    if created or updated:
        logger.info(
            "declared DAGs: {created} created, {updated} brought to their declaration",
            created=created,
            updated=updated,
        )
    return SyncReport(tuple(created), tuple(updated), tuple(unchanged))


__all__ = [
    "SyncReport",
    "sync_dag_definitions",
    "sync_declared",
]
