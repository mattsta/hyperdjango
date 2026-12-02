"""Backfills: a declared DAG's runs over a range of its schedule's ticks, or an
asset selection's materialization runs over its asset partitions.

``hyper jobs dags backfill NAME --start ... --end ...`` (or
:meth:`~hyperdjango.jobs.queue.JobQueue.backfill`, or the admin API) writes
ONE ``jorb_backfill`` row: the range, the timetable it walks (copied from the
DAG's schedule, so editing the schedule does not move the ticks under it),
the params its runs get and ``max_active_runs`` -- how many of its runs may
be live (queued or running) at once.

The row is the whole state. Runs are created INCREMENTALLY from its cursor
(``next_tick_at``), never all at once: every scheduler pass -- a
``hyper jobs scheduler`` process, or an embedded queue's housekeeping thread
-- tops each running backfill up to its ``max_active_runs``
(:func:`top_up_backfills`), under the backfill's row lock, so any number of
schedulers share the work and a restart resumes where the cursor stopped.
Each run is the DAG's run for its logical instant (one per instant), so a
tick that already has a run -- fired by the schedule, triggered by hand, made
by an earlier backfill -- is passed over and never repeated: a backfill over
a range is idempotent. A backfill finishes once its cursor has passed the
range and none of its runs is live; cancelling one stops the cursor and
cancels its live runs' jobs.

This is the bounded answer to "catch up": a scheduler that was down still
fires only ``backfill_limit`` missed ticks (unbounded catch-up stays
refused); a range an operator names is walked at the pace they set.

An ASSET backfill (``hyper jobs assets backfill KEY --start/--end`` or
``--partition``, :func:`create_asset_backfill`) is the same row with target
``asset``: the selection, the asset partitions it walks in order and its
cursor over them (``partitions_walked``), topped up by the same passes, one
materialization run per partition (``hyperdjango.jobs.asset_runs``), each keyed
``backfill:<id>:<partition>`` so a resumed pass never starts one twice; with
``missing_only`` only partitions never materialized, with ``stale_only`` only
those missing or stale.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from hyperdjango.audit import Actor
from hyperdjango.database import Database
from hyperdjango.logging import logger
from hyperdjango.types import JSONValue

from .asset_runs import (
    INSERT_ASSET_BACKFILL_SQL,
    MaterializationRefused,
    backfill_partitions,
    check_selection,
    top_up_asset_backfill,
)
from .asset_store import load_graph
from .client import JobClient
from .dags import (
    DagNotDeclared,
    check_aware,
    check_dag_name,
    check_run_limit,
    check_run_params,
    create_dag_run,
)
from .db import BackfillState, BackfillTarget, DagRunTrigger
from .lifecycle import LIVE_STATES_SQL
from .timing import ScheduleTiming

#: The most ticks one top-up pass walks for one backfill. A pass creates at
#: most max_active_runs runs, but a range whose ticks ALREADY have runs is
#: walked without creating any; this bounds that walk per transaction, so a
#: re-run backfill over a long, already-run range advances in bounded steps.
TICKS_PER_PASS: Final = 1000

#: The schedules that fire DAG ``$1``: where a backfill takes its timetable.
DAG_SCHEDULES_SQL: Final = """
    SELECT name, cron, timezone, every_seconds, anchor, kwargs
      FROM jorb_schedule
     WHERE dag_name = $1
     ORDER BY name
"""

#: The params type a DAG's runs are validated against ($1 the DAG's name).
DEFINITION_PARAMS_SQL: Final = """
    SELECT params_schema FROM jorb_dag_definition WHERE name = $1
"""

INSERT_BACKFILL_SQL: Final = """
    INSERT INTO jorb_backfill (
        definition_id, range_start, range_end, cron, timezone, every_seconds,
        anchor, max_active_runs, params, next_tick_at, total_ticks, created_by_id,
        created_by_via
    )
    SELECT d.id, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13
      FROM jorb_dag_definition d
     WHERE d.name = $1
    RETURNING id
"""

#: A running backfill, locked for its top-up; another scheduler holding it
#: is topping it up already (SKIP LOCKED).
LOCK_BACKFILL_SQL: Final = """
    SELECT b.*, d.name AS dag_name
      FROM jorb_backfill b
      LEFT JOIN jorb_dag_definition d ON d.id = b.definition_id
     WHERE b.id = $1 AND b.state = 'running'
       FOR UPDATE OF b SKIP LOCKED
"""

#: The backfill's runs still live: what max_active_runs holds.
LIVE_RUNS_SQL: Final = """
    SELECT count(*) FROM jorb_dag
     WHERE backfill_id = $1 AND state IN ('queued', 'running')
"""

ADVANCE_SQL: Final = """
    UPDATE jorb_backfill
       SET next_tick_at = $2,
           ticks_walked = ticks_walked + $3,
           runs_created = runs_created + $4,
           state = $5,
           finished_at = CASE WHEN $5 = 'running' THEN NULL ELSE now() END,
           updated_at = now()
     WHERE id = $1
"""

#: Every running backfill, served by jorb_backfill_running_idx.
RUNNING_BACKFILLS_SQL: Final = """
    SELECT id FROM jorb_backfill WHERE state = 'running' ORDER BY id
"""

#: One backfill with its DAG's name (NULL for an asset backfill) and its
#: runs' progress by state, and its progress as one pair whatever its target
#: (``walked`` of ``total``: ticks of a DAG's range, partitions of an asset
#: selection's).
BACKFILL_SQL: Final = """
    SELECT b.*, d.name AS dag_name,
           CASE WHEN b.target = 'asset' THEN b.partitions_walked
                ELSE b.ticks_walked END AS walked,
           CASE WHEN b.target = 'asset'
                THEN coalesce(cardinality(b.asset_partitions), 1)
                ELSE b.total_ticks END AS total,
           count(r.id) FILTER (WHERE r.state = 'queued') AS runs_queued,
           count(r.id) FILTER (WHERE r.state = 'running') AS runs_running,
           count(r.id) FILTER (WHERE r.state = 'finished') AS runs_finished,
           count(r.id) FILTER (WHERE r.state = 'failed') AS runs_failed,
           count(r.id) FILTER (WHERE r.state = 'cancelled') AS runs_cancelled
      FROM jorb_backfill b
      LEFT JOIN jorb_dag_definition d ON d.id = b.definition_id
      LEFT JOIN jorb_dag r ON r.backfill_id = b.id
     WHERE {where}
     GROUP BY b.id, d.name
     ORDER BY b.id DESC
     LIMIT {limit}
"""

#: Cancel a running backfill: its cursor stops for good.
CANCEL_BACKFILL_SQL: Final = """
    UPDATE jorb_backfill
       SET state = 'cancelled', next_tick_at = NULL, finished_at = now(),
           updated_at = now()
     WHERE id = $1 AND state = 'running'
    RETURNING id
"""

#: The live jobs of a backfill's live runs: what its cancel cancels.
LIVE_RUN_JOBS_SQL: Final = f"""
    SELECT j.id
      FROM jorb j
      JOIN jorb_dag r ON r.id = j.dag_id
     WHERE r.backfill_id = $1
       AND r.state IN ('queued', 'running')
       AND j.state IN ({LIVE_STATES_SQL})
"""


@dataclass(frozen=True, slots=True)
class BackfillTopUp:
    """What one top-up of one backfill did."""

    backfill_id: int
    runs_created: int
    ticks_walked: int
    state: BackfillState


def backfill_timing(row: Mapping[str, Any]) -> ScheduleTiming:
    """The timetable a backfill row walks."""
    return ScheduleTiming.of(
        row["cron"], row["timezone"], row["every_seconds"], row["anchor"]
    )


async def create_backfill(
    client: JobClient,
    dag_name: str,
    *,
    start: datetime,
    end: datetime,
    max_active_runs: int,
    schedule: str | None = None,
    params: Mapping[str, JSONValue] | None = None,
    created_by: Actor,
) -> int:
    """Write a backfill of DAG ``dag_name`` over the logical instants in
    ``[start, end]`` on its schedule's timetable, and top it up once (its
    first runs start now); its id.

    The timetable is the schedule named ``schedule``, else the one schedule
    that fires the DAG (none, or several and no name, is refused by name).
    ``params`` (default: that schedule's kwargs, the params its runs get) is
    every run's input, refused by name here (``DagParamsInvalid``) when it
    does not satisfy the DAG's declared params type -- not once per run. A
    range with no tick in it is refused."""
    check_dag_name(dag_name)
    check_aware("start", start)
    check_aware("end", end)
    if end < start:
        raise ValueError(f"a backfill's end ({end}) is before its start ({start})")
    limit = check_run_limit("max_active_runs", max_active_runs)
    if limit is None:
        raise ValueError("a backfill's max_active_runs is a whole number above 0")
    database = client.db
    schedules = await database.query(DAG_SCHEDULES_SQL, dag_name)
    if schedule is not None:
        schedules = [row for row in schedules if row["name"] == schedule]
        if not schedules:
            raise ValueError(f"no schedule named {schedule!r} fires DAG {dag_name!r}")
    if not schedules:
        raise ValueError(
            f"DAG {dag_name!r} has no schedule, so it has no ticks to backfill: "
            "schedule it (queue.schedule / hyper jobs schedules add --dag)"
        )
    if len(schedules) > 1:
        names = ", ".join(row["name"] for row in schedules)
        raise ValueError(
            f"DAG {dag_name!r} has {len(schedules)} schedules ({names}): name the "
            "one whose ticks to backfill (--schedule)"
        )
    source = schedules[0]
    timing = backfill_timing(source)
    total = timing.count_ticks(start=start, end=end)
    if total == 0:
        raise ValueError(
            f"no tick of {source['name']!r} ({timing.label()}) falls in "
            f"{start.isoformat()} .. {end.isoformat()}"
        )
    definition = await database.query_one(DEFINITION_PARAMS_SQL, dag_name)
    if definition is None:
        raise DagNotDeclared(dag_name)
    document = check_run_params(
        dag_name,
        definition["params_schema"],
        source["kwargs"] if params is None else params,
    )
    first = timing.next_at_or_after(start)
    backfill_id = await database.query_val(
        INSERT_BACKFILL_SQL,
        dag_name,
        start,
        end,
        timing.cron,
        timing.timezone,
        timing.every_seconds,
        timing.anchor,
        limit,
        document,
        first,
        total,
        created_by.id,
        created_by.via.value,
    )
    if backfill_id is None:
        raise DagNotDeclared(dag_name)
    logger.info(
        f"backfill {backfill_id} of DAG {dag_name!r}: {total} tick(s) "
        f"{start.isoformat()} .. {end.isoformat()}, {limit} live at most"
    )
    await top_up_backfill(client, int(backfill_id))
    return int(backfill_id)


async def create_asset_backfill(
    client: JobClient,
    keys: Sequence[str],
    *,
    max_active_runs: int,
    start: datetime | None = None,
    end: datetime | None = None,
    partitions: Sequence[str] | None = None,
    missing_only: bool = False,
    stale_only: bool = False,
    created_by: Actor,
) -> int:
    """Write a backfill materializing the asset selection ``keys`` over its
    partitions (``asset_runs.backfill_partitions``: ``partitions``, the time
    windows starting in ``[start, end]``, or all of them), at most
    ``max_active_runs`` runs live, only the missing (``missing_only``) or
    stale (``stale_only``) partitions when asked, and top it up once (its
    first runs start now); its id."""
    limit = check_run_limit("max_active_runs", max_active_runs)
    if limit is None:
        raise ValueError("a backfill's max_active_runs is a whole number above 0")
    if missing_only and stale_only:
        raise MaterializationRefused("give missing_only or stale_only, not both")
    database = client.db
    graph = await load_graph(database)
    selection = check_selection(graph, keys)
    now: datetime = await database.query_val("SELECT now()")
    walk = await backfill_partitions(
        database, selection, start=start, end=end, partitions=partitions, now=now
    )
    backfill_id: int = await database.query_val(
        INSERT_ASSET_BACKFILL_SQL,
        [row.key for row in selection.assets],
        walk,
        start,
        end,
        limit,
        missing_only,
        stale_only,
        created_by.id,
        created_by.via.value,
    )
    logger.info(
        "asset backfill {id} of {keys}: {count} partition(s), {limit} live at most",
        id=backfill_id,
        keys=[row.key for row in selection.assets],
        count=1 if walk is None else len(walk),
        limit=limit,
    )
    await top_up_backfill(client, int(backfill_id))
    return int(backfill_id)


async def top_up_backfill(client: JobClient, backfill_id: int) -> BackfillTopUp | None:
    """Create backfill ``backfill_id``'s next runs while fewer than its
    ``max_active_runs`` are live, advancing its cursor; finish it once the
    cursor has passed its range and nothing it made is live. None when it is
    not running, or another scheduler holds it. One transaction, holding the
    backfill's row lock."""
    database = client.db
    async with database.transaction():
        row = await database.query_one(LOCK_BACKFILL_SQL, backfill_id)
        if row is None:
            return None
        if row["target"] == BackfillTarget.ASSET:
            created, passed, done = await top_up_asset_backfill(client, row)
            return BackfillTopUp(backfill_id, created, passed, done)
        timing = backfill_timing(row)
        live = int(await database.query_val(LIVE_RUNS_SQL, backfill_id))
        tick: datetime | None = row["next_tick_at"]
        walked = 0
        created = 0
        while (
            tick is not None
            and live < row["max_active_runs"]
            and walked < TICKS_PER_PASS
        ):
            outcome = await create_dag_run(
                client,
                row["dag_name"],
                logical_at=tick,
                interval_start=timing.previous_before(tick),
                interval_end=tick,
                params=row["params"],
                trigger=DagRunTrigger.BACKFILL,
                backfill_id=backfill_id,
                tenant=None,
            )
            walked += 1
            if outcome.created:
                created += 1
                live += 1
            following = timing.next_after(tick)
            tick = following if following <= row["range_end"] else None
        state = (
            BackfillState.FINISHED
            if tick is None and live == 0
            else BackfillState.RUNNING
        )
        await database.execute(
            ADVANCE_SQL, backfill_id, tick, walked, created, state.value
        )
    if created or state is BackfillState.FINISHED:
        logger.info(
            f"backfill {backfill_id}: {created} run(s) created, {walked} tick(s) "
            f"walked, {state.value}"
        )
    return BackfillTopUp(backfill_id, created, walked, state)


async def top_up_backfills(client: JobClient) -> int:
    """Top up every running backfill (:func:`top_up_backfill`); how many runs
    they created. A backfill another scheduler holds is left to it."""
    created = 0
    for row in await client.db.query(RUNNING_BACKFILLS_SQL):
        outcome = await top_up_backfill(client, int(row["id"]))
        if outcome is not None:
            created += outcome.runs_created
    return created


async def list_backfills(
    db: Database,
    *,
    dag_name: str | None = None,
    asset_key: str | None = None,
    backfill_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Backfills, newest first, each with its DAG's name and its runs'
    counts by state (``runs_queued`` .. ``runs_cancelled``): one DAG's when
    ``dag_name`` is given, one backfill's when ``backfill_id`` is."""
    clauses: list[str] = []
    params: list[Any] = []
    if dag_name is not None:
        params.append(dag_name)
        clauses.append(f"d.name = ${len(params)}")
    if asset_key is not None:
        params.append(asset_key)
        clauses.append(f"${len(params)} = ANY(b.asset_keys)")
    if backfill_id is not None:
        params.append(backfill_id)
        clauses.append(f"b.id = ${len(params)}")
    params.append(limit)
    sql = BACKFILL_SQL.format(
        where=" AND ".join(clauses) or "TRUE", limit=f"${len(params)}"
    )
    rows: list[dict[str, Any]] = await db.query(sql, *params)
    return rows


async def cancel_backfill(db: Database, backfill_id: int) -> list[int]:
    """Cancel running backfill ``backfill_id``: its cursor stops, and every
    live job of its live runs is listed for the caller to cancel (the admin
    API's cancel verb, one place). LookupError when it is not running."""
    async with db.transaction():
        cancelled = await db.query_val(CANCEL_BACKFILL_SQL, backfill_id)
        if cancelled is None:
            raise LookupError(f"backfill {backfill_id} is not running")
        rows = await db.query(LIVE_RUN_JOBS_SQL, backfill_id)
    return [int(row["id"]) for row in rows]


__all__ = [
    "TICKS_PER_PASS",
    "create_asset_backfill",
    "BackfillTopUp",
    "backfill_timing",
    "cancel_backfill",
    "create_backfill",
    "list_backfills",
    "top_up_backfill",
    "top_up_backfills",
]
