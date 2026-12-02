"""Data-aware scheduling: assets materialized, and DAGs run, when their data moves.

Every scheduler pass -- a ``hyper jobs scheduler`` process, or an installed
queue's housekeeping thread -- evaluates each CONSUMER once
(:func:`evaluate_automations`):

* an asset declaring ``automation=``:

  - ``Automation.eager()`` -- a partition is materialized once an upstream
    partition it reads has an event newer than the version its latest
    materialization read (an upstream whose blocking checks failed never
    counts; one whose checks are still pending is waited for). A
    time-window asset fed by an unpartitioned or ALL-mapped upstream
    materializes its newest partition, not its whole history;
  - ``Automation.on_cron(cron, all_upstreams_updated=)`` -- on each tick (the
    newest one: missed ticks are not caught up), its newest partition (a
    time-window asset), the one (unpartitioned), or each of its partitions
    (static / dynamic), optionally only once every upstream updated since its
    own last materialization;
  - ``Automation.missing()`` -- partitions never materialized, newest first;
  - ``Automation.stale()`` -- partitions whose latest materialization is stale
    (its code version changed, or an upstream it read has another data
    version now), once per stale materialization.

* a declared DAG with ``@dag(on_update=OnUpdate(...))`` (Airflow's datasets):
  one run (trigger ``automation``, its logical instant the newest event's)
  once ANY / ALL of its assets have a new event since its last such run.

A consumer is evaluated in ONE transaction holding its cursor row
(``jorb_automation_cursor``, ``FOR UPDATE SKIP LOCKED``: another scheduler
evaluating it is left to it). Each decision -- fired, or held with its reason
(a failed blocking check upstream, a missing upstream) -- is written once to
``jorb_automation_decision`` under its decision key
``automation:<consumer>:<partition>:<what it decided on>``, the run it starts
carries the same key (``jorb_dag.run_key``), and the cursor advances in the
same commit: N schedulers converge on one run per decision. A partition whose
materialization is already in flight, or whose upstream's blocking checks are
still pending, holds the cursor so the next pass decides it again. At most
:data:`MAX_RUNS_PER_CONSUMER_PASS` runs start per consumer per pass.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from hyperdjango.database import Database
from hyperdjango.logging import logger

from .asset_partitions import (
    MappingKind,
    PartitionSpace,
    TimeWindowPartitions,
)
from .asset_runs import materialize_assets
from .asset_store import (
    AssetGraph,
    AssetRow,
    Edge,
    load_graph,
    partition_space,
    partition_staleness,
)
from .client import JobClient
from .dags import DagParamsInvalid, create_dag_run
from .db import (
    AssetCheckStatus,
    AutomationCondition,
    AutomationConsumer,
    DagRunTrigger,
    UpdateMode,
)
from .metrics import AUTOMATION_DECISIONS
from .timing import ScheduleTiming

#: The most runs one consumer starts in one pass; the rest wait for the next.
MAX_RUNS_PER_CONSUMER_PASS: Final = 100

#: The most new upstream events one consumer reads in one pass.
EVENTS_PER_PASS: Final = 1000

#: The condition name a DAG's on_update decision is recorded under.
ON_UPDATE: Final = "on_update"


@dataclass(frozen=True, slots=True)
class AutomationPass:
    """What one pass did: runs started and decisions recorded."""

    runs_started: int
    decisions: int


@dataclass(slots=True)
class _Consumer:
    """One consumer's evaluation in progress: its decisions, runs and the
    cursor it may advance to."""

    kind: AutomationConsumer
    name: str
    runs: int = 0
    decisions: int = 0


# =============================================================================
# Statements
# =============================================================================

ENSURE_CURSOR_SQL: Final = """
    INSERT INTO jorb_automation_cursor (consumer_kind, consumer_name)
    VALUES ($1, $2) ON CONFLICT DO NOTHING
"""

LOCK_CURSOR_SQL: Final = """
    SELECT last_event_id, last_tick_at FROM jorb_automation_cursor
     WHERE consumer_kind = $1 AND consumer_name = $2
       FOR UPDATE SKIP LOCKED
"""

ADVANCE_CURSOR_SQL: Final = """
    UPDATE jorb_automation_cursor
       SET last_event_id = $3, last_tick_at = $4, updated_at = now()
     WHERE consumer_kind = $1 AND consumer_name = $2
"""

RECORD_DECISION_SQL: Final = """
    INSERT INTO jorb_automation_decision (
        consumer_kind, consumer_name, asset_partition, condition, fired, reason,
        decision_key)
    VALUES ($1, $2, $3, $4, $5, $6, $7)
    ON CONFLICT (decision_key) DO NOTHING
    RETURNING id
"""

SET_DECISION_RUN_SQL: Final = (
    "UPDATE jorb_automation_decision SET dag_run_id = $2, updated_at = now() "
    "WHERE id = $1"
)

#: A decision to fire whose run was refused: kept, not fired, with why.
REFUSED_DECISION_SQL: Final = (
    "UPDATE jorb_automation_decision SET fired = FALSE, reason = $2, "
    "updated_at = now() WHERE id = $1"
)

AUTOMATED_ASSETS_SQL: Final = (
    "SELECT key FROM jorb_asset WHERE automation IS NOT NULL ORDER BY key"
)

ON_UPDATE_DAGS_SQL: Final = """
    SELECT name, on_update_assets, on_update_mode FROM jorb_dag_definition
     WHERE on_update_assets IS NOT NULL ORDER BY name
"""

#: New events of the consumer's upstreams after its cursor, oldest first.
NEW_EVENTS_SQL: Final = """
    SELECT id, asset_key, asset_partition, check_status, created_at
      FROM jorb_asset_event
     WHERE asset_key = ANY($1::text[]) AND id > $2
     ORDER BY id
     LIMIT $3
"""

#: The newest version of each upstream a partition's latest materialization
#: read: an event at or below it is already in.
READ_VERSIONS_SQL: Final = """
    SELECT i.upstream_key, max(i.upstream_event_id) AS read
      FROM jorb_asset_latest l
      JOIN jorb_asset_event_input i ON i.event_id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition = $2
     GROUP BY i.upstream_key
    UNION ALL
    SELECT i.upstream_key, max(i.upstream_event_id) AS read
      FROM jorb_asset_latest l
      JOIN jorb_asset_event_input i ON i.event_id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition IS NULL AND $2::text IS NULL
     GROUP BY i.upstream_key
"""

#: A partition's latest materialization id (NULL: never).
LAST_MATERIALIZATION_SQL: Final = """
    SELECT last_materialization_id FROM jorb_asset_latest
     WHERE asset_key = $1 AND asset_partition = $2
    UNION ALL
    SELECT last_materialization_id FROM jorb_asset_latest
     WHERE asset_key = $1 AND asset_partition IS NULL AND $2::text IS NULL
"""

#: Whether a partition's materialization is in flight (jorb_asset_live_idx).
IN_FLIGHT_SQL: Final = """
    SELECT EXISTS (
        SELECT 1 FROM jorb
         WHERE asset_key = $1 AND asset_partition = $2
           AND state IN ('queued', 'claimed', 'running', 'waiting'))
        OR EXISTS (
        SELECT 1 FROM jorb
         WHERE asset_key = $1 AND asset_partition IS NULL AND $2::text IS NULL
           AND state IN ('queued', 'claimed', 'running', 'waiting'))
"""

#: Every partition of an asset that has been materialized.
MATERIALIZED_PARTITIONS_SQL: Final = """
    SELECT asset_partition FROM jorb_asset_latest
     WHERE asset_key = $1 AND last_materialization_id IS NOT NULL
"""

#: The newest event of an upstream (any partition, or the ones named) with a
#: usable check status: what an on_cron condition's all_upstreams_updated reads.
NEWEST_USABLE_SQL: Final = """
    SELECT max(id) FROM jorb_asset_event
     WHERE asset_key = $1
       AND ($2::text[] IS NULL OR asset_partition = ANY($2::text[]))
       AND check_status IN ('none', 'passed')
"""

#: An on_update DAG's new events per asset after its cursor: the newest usable
#: one, and the oldest whose checks are still pending (it holds the cursor).
DAG_NEW_EVENTS_SQL: Final = """
    SELECT asset_key,
           max(id) FILTER (WHERE check_status IN ('none', 'passed')) AS newest,
           min(id) FILTER (WHERE check_status = 'pending') AS pending
      FROM jorb_asset_event
     WHERE asset_key = ANY($1::text[]) AND id > $2
     GROUP BY asset_key
"""

EVENT_AT_SQL: Final = "SELECT created_at FROM jorb_asset_event WHERE id = $1"


# =============================================================================
# The pass
# =============================================================================


async def evaluate_automations(client: JobClient) -> AutomationPass:
    """Evaluate every consumer once (see the module docstring)."""
    database = client.db
    runs = decisions = 0
    automated = [row["key"] for row in await database.query(AUTOMATED_ASSETS_SQL)]
    dags = await database.query(ON_UPDATE_DAGS_SQL)
    if not automated and not dags:
        return AutomationPass(0, 0)
    graph = await load_graph(database)
    now: datetime = await database.query_val("SELECT now()")
    for key in automated:
        asset = graph.assets.get(key)
        if asset is None or asset.automation is None:
            continue
        consumer = _Consumer(AutomationConsumer.ASSET, key)
        async with database.transaction():
            cursor = await _lock_cursor(database, consumer)
            if cursor is None:
                continue
            last_event_id, last_tick_at = cursor
            if asset.automation is AutomationCondition.EAGER:
                last_event_id = await _eager(
                    client, graph, asset, consumer, last_event_id, now
                )
            elif asset.automation is AutomationCondition.ON_CRON:
                last_tick_at = await _on_cron(
                    client, graph, asset, consumer, last_tick_at, now
                )
            elif asset.automation is AutomationCondition.STALE:
                await _stale(client, asset, consumer)
            else:
                await _missing(client, graph, asset, consumer, now)
            await database.execute(
                ADVANCE_CURSOR_SQL,
                consumer.kind.value,
                consumer.name,
                last_event_id,
                last_tick_at,
            )
        runs += consumer.runs
        decisions += consumer.decisions
    for row in dags:
        consumer = _Consumer(AutomationConsumer.DAG, row["name"])
        async with database.transaction():
            cursor = await _lock_cursor(database, consumer)
            if cursor is None:
                continue
            watermark = await _on_update(
                client,
                consumer,
                list(row["on_update_assets"]),
                UpdateMode(row["on_update_mode"]),
                cursor[0],
            )
            await database.execute(
                ADVANCE_CURSOR_SQL, consumer.kind.value, consumer.name, watermark, None
            )
        runs += consumer.runs
        decisions += consumer.decisions
    if runs or decisions:
        logger.info(
            "automation: {runs} run(s) started, {decisions} decision(s) recorded",
            runs=runs,
            decisions=decisions,
        )
    return AutomationPass(runs, decisions)


async def _lock_cursor(
    database: Database, consumer: _Consumer
) -> tuple[int, datetime | None] | None:
    """The consumer's cursor, locked; None while another scheduler holds it."""
    await database.execute(ENSURE_CURSOR_SQL, consumer.kind.value, consumer.name)
    row = await database.query_one(LOCK_CURSOR_SQL, consumer.kind.value, consumer.name)
    if row is None:
        return None
    return int(row["last_event_id"]), row["last_tick_at"]


async def _decide(
    client: JobClient,
    consumer: _Consumer,
    *,
    partition: str | None,
    condition: str,
    key: str,
    reason: str,
    fire: bool,
) -> None:
    """Record one decision under ``key``, once; when it is new and ``fire``,
    start its materialization run under the same key."""
    database = client.db
    decision_id = await database.query_val(
        RECORD_DECISION_SQL,
        consumer.kind.value,
        consumer.name,
        partition,
        condition,
        fire,
        reason,
        key,
    )
    if decision_id is None:
        return
    consumer.decisions += 1
    if not fire:
        AUTOMATION_DECISIONS.inc_tuple((condition, "no"))
        return
    try:
        created = await materialize_assets(
            client,
            [consumer.name],
            partition=partition,
            trigger=DagRunTrigger.AUTOMATION,
            run_key=key,
            tenant=None,
        )
    except (ValueError, LookupError) as refused:
        # The selection or partition no longer materializes (the asset was
        # redeclared external, a dynamic partition removed): the decision
        # stands, not fired, with why.
        await database.execute(REFUSED_DECISION_SQL, decision_id, f"refused: {refused}")
        AUTOMATION_DECISIONS.inc_tuple((condition, "no"))
        return
    AUTOMATION_DECISIONS.inc_tuple((condition, "yes"))
    await database.execute(SET_DECISION_RUN_SQL, decision_id, created.dag_id)
    if created.created:
        consumer.runs += 1


def _partition_label(partition: str | None) -> str:
    return "" if partition is None else partition


async def _in_flight(database: Database, key: str, partition: str | None) -> bool:
    return bool(await database.query_val(IN_FLIGHT_SQL, key, partition))


def _newest(space: PartitionSpace) -> str | None:
    return space.key_at(space.count - 1) if space.count else None


async def _downstream_partitions(
    database: Database,
    asset: AssetRow,
    edge: Edge,
    upstream: AssetRow,
    upstream_partition: str | None,
    now: datetime,
) -> list[str | None]:
    """The partitions of ``asset`` an event of ``upstream_partition`` of its
    upstream feeds, through ``edge``'s mapping (see the module docstring)."""
    if asset.partitions is None:
        return [None]
    space = await partition_space(database, asset.partitions, now)
    if not space.count:
        return []
    if edge.mapping.kind is MappingKind.IDENTITY:
        return [upstream_partition] if space.contains(str(upstream_partition)) else []
    if edge.mapping.kind is MappingKind.TIME_WINDOW and upstream_partition is not None:
        assert isinstance(asset.partitions, TimeWindowPartitions)
        assert upstream.partitions is not None
        window = upstream.partitions.window_of(upstream_partition)
        if window is None:
            return []
        indexes = asset.partitions.overlapping(
            window, space.count + max(0, -edge.mapping.offset)
        )
        return [
            asset.partitions.key_of(index - edge.mapping.offset)
            for index in indexes
            if 0 <= index - edge.mapping.offset < space.count
        ]
    # ALL, or an unpartitioned upstream: a time-window asset's newest
    # partition; every partition of a static or dynamic set.
    if isinstance(asset.partitions, TimeWindowPartitions):
        return [_newest(space)]
    return list(space.keys(0, MAX_RUNS_PER_CONSUMER_PASS))


async def _eager(
    client: JobClient,
    graph: AssetGraph,
    asset: AssetRow,
    consumer: _Consumer,
    cursor: int,
    now: datetime,
) -> int:
    """Decide ``asset``'s eager condition over its upstreams' events after
    ``cursor``; the cursor it may advance to."""
    database = client.db
    edges = {edge.upstream: edge for edge in graph.upstream_of(asset.key)}
    if not edges:
        return cursor
    events = await database.query(NEW_EVENTS_SQL, list(edges), cursor, EVENTS_PER_PASS)
    hold: int | None = None
    advance = cursor
    # The newest usable event of each upstream feeding each partition.
    feeding: dict[str | None, dict[str, int]] = {}
    for event in events:
        event_id = int(event["id"])
        status = AssetCheckStatus(event["check_status"])
        if status is AssetCheckStatus.PENDING:
            hold = event_id if hold is None else min(hold, event_id)
            continue
        if hold is not None:
            continue
        advance = event_id
        edge = edges[event["asset_key"]]
        upstream = graph.assets[edge.upstream]
        partitions = await _downstream_partitions(
            database, asset, edge, upstream, event["asset_partition"], now
        )
        for partition in partitions:
            if status is AssetCheckStatus.FAILED:
                await _decide(
                    client,
                    consumer,
                    partition=partition,
                    condition=AutomationCondition.EAGER.value,
                    key=(
                        f"automation:{asset.key}:{_partition_label(partition)}:"
                        f"blocked:{event_id}"
                    ),
                    reason=(
                        f"upstream {edge.upstream}"
                        + (
                            ""
                            if event["asset_partition"] is None
                            else f" partition {event['asset_partition']}"
                        )
                        + f" (event {event_id}): a blocking check failed"
                    ),
                    fire=False,
                )
                continue
            newest = feeding.setdefault(partition, {})
            newest[edge.upstream] = max(newest.get(edge.upstream, 0), event_id)
    pending = list(feeding.items())
    for position, (partition, by_upstream) in enumerate(pending):
        event_id = max(by_upstream.values())
        if consumer.runs >= MAX_RUNS_PER_CONSUMER_PASS:
            # The pass's runs are spent: every partition not decided yet is
            # decided again next pass, from its earliest event.
            earliest = min(
                event for _, rest in pending[position:] for event in rest.values()
            )
            hold = earliest if hold is None else min(hold, earliest)
            break
        read = {
            row["upstream_key"]: row["read"]
            for row in await database.query(READ_VERSIONS_SQL, asset.key, partition)
        }
        if all(
            read.get(upstream) is not None and int(read[upstream]) >= newest_id
            for upstream, newest_id in by_upstream.items()
        ):
            # Its latest materialization already read every one of them.
            continue
        if await _in_flight(database, asset.key, partition):
            # A materialization of it is running: decided again after it.
            earliest = min(by_upstream.values())
            hold = earliest if hold is None else min(hold, earliest)
            continue
        await _decide(
            client,
            consumer,
            partition=partition,
            condition=AutomationCondition.EAGER.value,
            key=f"automation:{asset.key}:{_partition_label(partition)}:{event_id}",
            reason=f"an upstream it reads has a newer event ({event_id})",
            fire=True,
        )
    # Everything before the first event still to decide is decided.
    return hold - 1 if hold is not None else advance


async def _upstreams_updated(
    database: Database,
    graph: AssetGraph,
    asset: AssetRow,
    partition: str | None,
) -> list[str]:
    """The upstreams of ``partition`` with no usable event newer than its
    own last materialization (every one when it has none and they have none)."""
    last = await database.query_val(LAST_MATERIALIZATION_SQL, asset.key, partition)
    waiting: list[str] = []
    for edge in graph.upstream_of(asset.key):
        named = (
            [partition]
            if edge.mapping.kind is MappingKind.IDENTITY and partition is not None
            else None
        )
        newest = await database.query_val(NEWEST_USABLE_SQL, edge.upstream, named)
        if newest is None or (last is not None and int(newest) <= int(last)):
            waiting.append(edge.upstream)
    return waiting


async def _on_cron(
    client: JobClient,
    graph: AssetGraph,
    asset: AssetRow,
    consumer: _Consumer,
    last_tick_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """Decide ``asset``'s on_cron condition for the newest tick at or before
    ``now`` (the first evaluation only notes it); the tick it reached."""
    assert asset.automation_cron is not None
    timing = ScheduleTiming.from_cron(asset.automation_cron, asset.automation_timezone)
    tick = timing.previous_before(timing.next_after(now))
    if last_tick_at is None or tick <= last_tick_at:
        return tick if last_tick_at is None else last_tick_at
    database = client.db
    if asset.partitions is None:
        targets: list[str | None] = [None]
    else:
        space = await partition_space(database, asset.partitions, now)
        if isinstance(asset.partitions, TimeWindowPartitions):
            targets = [] if not space.count else [_newest(space)]
        else:
            targets = list(space.keys(0, MAX_RUNS_PER_CONSUMER_PASS))
    stamp = tick.isoformat()
    for partition in targets:
        key = f"automation:{asset.key}:{_partition_label(partition)}:cron:{stamp}"
        if asset.automation_all_upstreams:
            waiting = await _upstreams_updated(database, graph, asset, partition)
            if waiting:
                await _decide(
                    client,
                    consumer,
                    partition=partition,
                    condition=AutomationCondition.ON_CRON.value,
                    key=key,
                    reason=f"tick {stamp}: waiting for upstream {', '.join(waiting)} to update",
                    fire=False,
                )
                continue
        if await _in_flight(database, asset.key, partition):
            await _decide(
                client,
                consumer,
                partition=partition,
                condition=AutomationCondition.ON_CRON.value,
                key=key,
                reason=f"tick {stamp}: a materialization of it is already running",
                fire=False,
            )
            continue
        await _decide(
            client,
            consumer,
            partition=partition,
            condition=AutomationCondition.ON_CRON.value,
            key=key,
            reason=f"cron tick {stamp}",
            fire=True,
        )
    return tick


async def _missing(
    client: JobClient,
    graph: AssetGraph,
    asset: AssetRow,
    consumer: _Consumer,
    now: datetime,
) -> None:
    """Decide ``asset``'s missing condition: its never-materialized
    partitions, newest first, at most a pass's worth."""
    database = client.db
    materialized = {
        row["asset_partition"]
        for row in await database.query(MATERIALIZED_PARTITIONS_SQL, asset.key)
    }
    if asset.partitions is None:
        candidates: Sequence[str | None] = [] if None in materialized else [None]
    else:
        space = await partition_space(database, asset.partitions, now)
        found: list[str | None] = []
        index = space.count - 1
        while index >= 0 and len(found) < MAX_RUNS_PER_CONSUMER_PASS:
            key = space.key_at(index)
            if key not in materialized:
                found.append(key)
            index -= 1
        candidates = found
    for partition in candidates:
        if consumer.runs >= MAX_RUNS_PER_CONSUMER_PASS:
            return
        if await _in_flight(database, asset.key, partition):
            continue
        await _decide(
            client,
            consumer,
            partition=partition,
            condition=AutomationCondition.MISSING.value,
            key=f"automation:{asset.key}:{_partition_label(partition)}:missing",
            reason="never materialized",
            fire=True,
        )


async def _stale(client: JobClient, asset: AssetRow, consumer: _Consumer) -> None:
    """Decide ``asset``'s stale condition: each partition whose latest
    materialization is stale, newest first, once per stale materialization
    (a materialization that does not cure it is decided again)."""
    database = client.db
    for item in await partition_staleness(database, asset.key):
        if consumer.runs >= MAX_RUNS_PER_CONSUMER_PASS:
            return
        if not item.stale or await _in_flight(database, asset.key, item.partition):
            continue
        await _decide(
            client,
            consumer,
            partition=item.partition,
            condition=AutomationCondition.STALE.value,
            key=(
                f"automation:{asset.key}:{_partition_label(item.partition)}:"
                f"stale:{item.materialization_id}"
            ),
            reason="stale: " + "; ".join(item.causes()),
            fire=True,
        )


async def _on_update(
    client: JobClient,
    consumer: _Consumer,
    assets: Sequence[str],
    mode: UpdateMode,
    watermark: int,
) -> int:
    """Decide a DAG's on_update trigger over its assets' events after
    ``watermark``; the watermark it may advance to."""
    database = client.db
    rows: Mapping[str, Mapping[str, Any]] = {
        row["asset_key"]: row
        for row in await database.query(DAG_NEW_EVENTS_SQL, list(assets), watermark)
    }
    pending = [int(r["pending"]) for r in rows.values() if r["pending"] is not None]
    newest = {
        key: int(row["newest"])
        for key, row in rows.items()
        if row["newest"] is not None
    }
    updated = (
        bool(newest) if mode is UpdateMode.ANY else all(key in newest for key in assets)
    )
    if not updated:
        return watermark
    top = max(newest.values())
    if pending and min(pending) < top:
        # An event whose checks are still pending is older than the newest:
        # decided once they answer.
        return watermark
    key = f"automation:dag:{consumer.name}:{top}"
    decision_id = await database.query_val(
        RECORD_DECISION_SQL,
        consumer.kind.value,
        consumer.name,
        None,
        ON_UPDATE,
        True,
        f"{mode.value} of {', '.join(assets)} updated (newest event {top})",
        key,
    )
    if decision_id is None:
        return top
    consumer.decisions += 1
    at: datetime = await database.query_val(EVENT_AT_SQL, top)
    try:
        created = await create_dag_run(
            client,
            consumer.name,
            logical_at=at,
            interval_start=at,
            interval_end=at,
            params=None,
            trigger=DagRunTrigger.AUTOMATION,
            tenant=None,
        )
    except DagParamsInvalid as refused:
        await database.execute(REFUSED_DECISION_SQL, decision_id, f"refused: {refused}")
        AUTOMATION_DECISIONS.inc_tuple((ON_UPDATE, "no"))
        return top
    AUTOMATION_DECISIONS.inc_tuple((ON_UPDATE, "yes"))
    await database.execute(SET_DECISION_RUN_SQL, decision_id, created.dag_id)
    if created.created:
        consumer.runs += 1
    return top


__all__ = [
    "EVENTS_PER_PASS",
    "MAX_RUNS_PER_CONSUMER_PASS",
    "AutomationPass",
    "evaluate_automations",
]
