"""The asset graph in the database: sync, events, partitions, staleness, freshness.

* :func:`sync_assets` writes what ``queue.asset(...)`` declared --
  ``jorb_asset``, its edges (``jorb_asset_dependency``) and its checks
  (``jorb_asset_check``) -- under one lock, so replicas booting together
  converge. The graph it would leave is checked first: every dependency
  declared, every mapping one its two sides can carry, no cycle; a refusal
  names the asset and writes nothing.
* :func:`load_graph` reads the whole graph back (assets are few; a process
  reads them without the application's code): materialization runs, lineage,
  automation and staleness are computed over it.
* Events: a materialization is recorded by the worker in the transaction that
  finishes its job (:mod:`hyperdjango.jobs.asset_runs`); an observation by
  :func:`record_observation`. ``jorb_asset_latest`` follows each (asset,
  partition)'s newest by trigger.
* STALENESS IS COMPUTED, NEVER STORED. A partition's latest materialization
  is stale when its asset's declared ``code_version`` differs from the one it
  was made under, or when an upstream it read has a newer event with another
  data version (an unchanged data version is not a change). An asset with a
  stale partition makes every asset downstream of it stale too
  (``upstream_stale``).
* FRESHNESS: an asset with ``Freshness(max_lag_seconds=)`` keeps one
  ``jobs.asset_freshness`` deadline (:mod:`hyperdjango.deadlines`). When it
  fires the handler reads the asset's last materialization: not due yet (it
  was materialized since) re-arms it at the new due instant; past due records
  ONE freshness miss for that lateness (``jorb_asset_freshness_miss``, unique
  per (asset, due instant)), counts it and re-arms one lag later.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from hyperdjango import graphorder
from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    next_seq,
    register_deadline_kind,
    reschedule,
    schedule,
)
from hyperdjango.graphorder import GraphCycle
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.types import JSONValue

from .asset_partitions import (
    MappedPartitions,
    MappingKind,
    PartitionKeyRefused,
    PartitionMapping,
    PartitionsDefinition,
    PartitionSpace,
    check_mapping,
    check_partition_key,
    default_mapping,
    dynamic_names,
    map_partition,
    partitions_from_json,
    reads_one_partition,
)
from .assets import DeclaredAsset, DeclaredCheck, check_asset_key
from .db import DEADLINE_RUNNER, AssetEventKind, AutomationCondition
from .metrics import ASSET_EVENTS, FRESHNESS_MISSED

#: The deadline kind of an asset's freshness policy.
FRESHNESS_KIND: Final = "jobs.asset_freshness"
#: A deadline's subject when it is an asset (``jorb_asset.id``).
ASSET_SUBJECT: Final = "jobs.asset"

#: The advisory-lock namespace an asset sync holds: one graph, one writer.
SYNC_LOCK_NAMESPACE: Final = "jorb_asset_sync"

#: The most latest-materialization rows one asset's staleness reads (newest
#: first): the bound on a staleness question about a 1,000,000-partition asset.
MAX_STALENESS_ROWS: Final = 10_000

#: The most keys one dynamic-partitions add takes.
MAX_DYNAMIC_KEYS_PER_ADD: Final = 10_000


class AssetNotDeclared(LookupError):
    """No ``jorb_asset`` row names the key."""

    def __init__(self, key: str):
        super().__init__(
            f"no asset named {key!r} is declared (jorb_asset): declare it with "
            "@asset / external_asset and queue.asset(...), whose queue writes it "
            "when it starts"
        )
        self.key = key


class AssetGraphRefused(ValueError):
    """A sync whose graph would not stand: an undeclared dependency, a mapping
    its sides cannot carry, a cycle. Names the asset."""


# =============================================================================
# The graph as the database holds it
# =============================================================================


@dataclass(frozen=True, slots=True)
class AssetRow:
    """One ``jorb_asset`` row, its partitions parsed."""

    id: int
    key: str
    group_name: str | None
    description: str | None
    queue: str
    job_name: str | None
    code_version: str | None
    partitions: PartitionsDefinition | None
    freshness_max_lag_seconds: int | None
    automation: AutomationCondition | None
    automation_cron: str | None
    automation_timezone: str
    automation_all_upstreams: bool
    created_at: datetime

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> AssetRow:
        partitions = row["partitions"]
        automation = row["automation"]
        return cls(
            id=int(row["id"]),
            key=row["key"],
            group_name=row["group_name"],
            description=row["description"],
            queue=row["queue"],
            job_name=row["job_name"],
            code_version=row["code_version"],
            partitions=None if partitions is None else partitions_from_json(partitions),
            freshness_max_lag_seconds=row["freshness_max_lag_seconds"],
            automation=None if automation is None else AutomationCondition(automation),
            automation_cron=row["automation_cron"],
            automation_timezone=row["automation_timezone"],
            automation_all_upstreams=bool(row["automation_all_upstreams"]),
            created_at=row["created_at"],
        )

    @property
    def external(self) -> bool:
        """Produced elsewhere: no materializer."""
        return self.job_name is None


@dataclass(frozen=True, slots=True)
class Edge:
    """``downstream`` reads ``upstream`` through ``mapping``."""

    downstream: str
    upstream: str
    mapping: PartitionMapping


@dataclass(frozen=True, slots=True)
class AssetGraph:
    """Every declared asset and edge (``load_graph``)."""

    assets: Mapping[str, AssetRow]
    edges: tuple[Edge, ...]

    def upstream_of(self, key: str) -> tuple[Edge, ...]:
        return tuple(edge for edge in self.edges if edge.downstream == key)

    def downstream_of(self, key: str) -> tuple[Edge, ...]:
        return tuple(edge for edge in self.edges if edge.upstream == key)

    def reach(self, keys: Sequence[str], *, upstream: bool) -> list[str]:
        """Every asset reachable from ``keys`` (not including them) walking
        up (``upstream``) or down the edges, nearest first."""
        seen: set[str] = set(keys)
        order: list[str] = []
        frontier = list(keys)
        while frontier:
            following: list[str] = []
            for key in frontier:
                edges = self.upstream_of(key) if upstream else self.downstream_of(key)
                for edge in edges:
                    other = edge.upstream if upstream else edge.downstream
                    if other not in seen:
                        seen.add(other)
                        order.append(other)
                        following.append(other)
            frontier = following
        return order

    def topological(self, keys: Sequence[str]) -> list[str]:
        """``keys`` ordered so every asset comes after its upstreams among
        them (ties by key; ``graphorder.order``). A cycle is
        :class:`AssetGraphRefused` -- sync refuses one at declaration, so
        this is a graph written around it; it is never silently dropped."""
        selected = sorted(set(keys))
        try:
            return graphorder.order(
                {
                    key: [edge.upstream for edge in self.upstream_of(key)]
                    for key in selected
                }
            )
        except GraphCycle as found:
            raise AssetGraphRefused(
                "the asset graph holds a cycle: "
                + " -> ".join(str(key) for key in found.cycle)
            ) from found


ASSETS_SQL: Final = "SELECT * FROM jorb_asset ORDER BY key"
EDGES_SQL: Final = (
    "SELECT asset_key, upstream_key, mapping, mapping_offset "
    "FROM jorb_asset_dependency ORDER BY asset_key, upstream_key"
)
ASSET_SQL: Final = "SELECT * FROM jorb_asset WHERE key = $1"


def _edge(row: Mapping[str, Any]) -> Edge:
    return Edge(
        downstream=row["asset_key"],
        upstream=row["upstream_key"],
        mapping=PartitionMapping(
            MappingKind(row["mapping"]), int(row["mapping_offset"])
        ),
    )


async def load_graph(db: Database) -> AssetGraph:
    """The whole asset graph as the database holds it."""
    assets = {row["key"]: AssetRow.of(row) for row in await db.query(ASSETS_SQL)}
    edges = tuple(_edge(row) for row in await db.query(EDGES_SQL))
    return AssetGraph(assets, edges)


async def load_asset(db: Database, key: str) -> AssetRow:
    """Asset ``key``'s row, or :class:`AssetNotDeclared`."""
    row = await db.query_one(ASSET_SQL, key)
    if row is None:
        raise AssetNotDeclared(key)
    return AssetRow.of(row)


# =============================================================================
# Sync
# =============================================================================


@dataclass(frozen=True, slots=True)
class AssetSyncReport:
    """What one asset sync did, by asset key."""

    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()


SYNC_ASSET_SQL: Final = """
    INSERT INTO jorb_asset (
        key, group_name, description, queue, job_name, code_version, partitions,
        freshness_max_lag_seconds, automation, automation_cron, automation_timezone,
        automation_all_upstreams, origin
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
    ON CONFLICT (key) DO UPDATE
       SET group_name = EXCLUDED.group_name,
           description = EXCLUDED.description,
           queue = EXCLUDED.queue,
           job_name = EXCLUDED.job_name,
           code_version = EXCLUDED.code_version,
           partitions = EXCLUDED.partitions,
           freshness_max_lag_seconds = EXCLUDED.freshness_max_lag_seconds,
           automation = EXCLUDED.automation,
           automation_cron = EXCLUDED.automation_cron,
           automation_timezone = EXCLUDED.automation_timezone,
           automation_all_upstreams = EXCLUDED.automation_all_upstreams,
           origin = EXCLUDED.origin,
           updated_at = now()
     WHERE (jorb_asset.group_name, jorb_asset.description, jorb_asset.queue,
            jorb_asset.job_name, jorb_asset.code_version, jorb_asset.partitions,
            jorb_asset.freshness_max_lag_seconds, jorb_asset.automation,
            jorb_asset.automation_cron, jorb_asset.automation_timezone,
            jorb_asset.automation_all_upstreams, jorb_asset.origin)
           IS DISTINCT FROM
           (EXCLUDED.group_name, EXCLUDED.description, EXCLUDED.queue,
            EXCLUDED.job_name, EXCLUDED.code_version, EXCLUDED.partitions,
            EXCLUDED.freshness_max_lag_seconds, EXCLUDED.automation,
            EXCLUDED.automation_cron, EXCLUDED.automation_timezone,
            EXCLUDED.automation_all_upstreams, EXCLUDED.origin)
    RETURNING id, (xmax = 0) AS created
"""

#: The edges of the assets synced ($1) that the declaration no longer has.
DROP_EDGES_SQL: Final = """
    DELETE FROM jorb_asset_dependency
     WHERE asset_key = ANY($1::text[])
       AND (asset_key, upstream_key) NOT IN (
           SELECT * FROM UNNEST($2::text[], $3::text[]))
"""

SYNC_EDGES_SQL: Final = """
    INSERT INTO jorb_asset_dependency (asset_key, upstream_key, mapping, mapping_offset)
    SELECT * FROM UNNEST($1::text[], $2::text[], $3::text[], $4::int[])
    ON CONFLICT (asset_key, upstream_key) DO UPDATE
       SET mapping = EXCLUDED.mapping, mapping_offset = EXCLUDED.mapping_offset,
           updated_at = now()
     WHERE (jorb_asset_dependency.mapping, jorb_asset_dependency.mapping_offset)
           IS DISTINCT FROM (EXCLUDED.mapping, EXCLUDED.mapping_offset)
"""

DROP_CHECKS_SQL: Final = """
    DELETE FROM jorb_asset_check
     WHERE asset_key = ANY($1::text[])
       AND (asset_key, name) NOT IN (SELECT * FROM UNNEST($2::text[], $3::text[]))
"""

SYNC_CHECKS_SQL: Final = """
    INSERT INTO jorb_asset_check (asset_key, name, blocking, job_name, description)
    SELECT * FROM UNNEST($1::text[], $2::text[], $3::boolean[], $4::text[], $5::text[])
    ON CONFLICT (asset_key, name) DO UPDATE
       SET blocking = EXCLUDED.blocking, job_name = EXCLUDED.job_name,
           description = EXCLUDED.description, updated_at = now()
     WHERE (jorb_asset_check.blocking, jorb_asset_check.job_name,
            jorb_asset_check.description)
           IS DISTINCT FROM (EXCLUDED.blocking, EXCLUDED.job_name, EXCLUDED.description)
"""


def _check_graph(
    graph: AssetGraph, declared: Sequence[DeclaredAsset]
) -> dict[str, list[Edge]]:
    """The edges each declared asset will have, checked against the graph it
    would leave (the stored one with the declarations in place): every
    dependency declared, every mapping its sides can carry, no cycle.
    :class:`AssetGraphRefused` names the asset."""
    partitions: dict[str, PartitionsDefinition | None] = {
        key: row.partitions for key, row in graph.assets.items()
    }
    for asset in declared:
        partitions[asset.key] = asset.partitions
    edges: dict[str, list[Edge]] = {}
    for asset in declared:
        mine: list[Edge] = []
        for dep in asset.deps:
            if dep.key not in partitions:
                raise AssetGraphRefused(
                    f"asset {asset.key!r} depends on {dep.key!r}, which is not "
                    "declared (declare it -- an external_asset if it is produced "
                    "elsewhere -- on a queue that has started, or in this sync)"
                )
            try:
                mapping = dep.mapping or default_mapping(
                    asset.partitions, partitions[dep.key]
                )
                check_mapping(mapping, asset.partitions, partitions[dep.key])
            except ValueError as refused:
                raise AssetGraphRefused(
                    f"asset {asset.key!r} on {dep.key!r}: {refused}"
                ) from refused
            if dep.key in asset.ins.values() and not reads_one_partition(
                mapping, asset.partitions, partitions[dep.key]
            ):
                raise AssetGraphRefused(
                    f"asset {asset.key!r} takes {dep.key!r}'s value (ins=), and its "
                    f"dependency ({mapping.kind.value}) reads several partitions of "
                    f"it: a value is one materialization's -- depend through "
                    "identity, a time-window offset between equal partitions, or "
                    "on an unpartitioned asset, or read those partitions from "
                    "storage in the materializer"
                )
            mine.append(Edge(asset.key, dep.key, mapping))
        edges[asset.key] = mine
    # Every edge the graph would hold: the declared assets' new ones, every
    # other asset's stored ones.
    upstreams: dict[str, set[str]] = {key: set() for key in partitions}
    for edge in graph.edges:
        if edge.downstream not in edges:
            upstreams[edge.downstream].add(edge.upstream)
    for key, mine in edges.items():
        upstreams[key] = {edge.upstream for edge in mine}
    _refuse_cycle(upstreams)
    return edges


def _refuse_cycle(upstreams: Mapping[str, set[str]]) -> None:
    """:class:`AssetGraphRefused` naming a cycle in ``upstreams`` (the path
    as it flows, upstream first)."""
    try:
        graphorder.order({key: sorted(upstreams[key]) for key in sorted(upstreams)})
    except GraphCycle as found:
        raise AssetGraphRefused(
            "the asset graph would hold a cycle: "
            + " -> ".join(str(key) for key in found.cycle)
        ) from found


async def sync_assets(
    db: Database,
    assets: Sequence[DeclaredAsset],
    checks: Sequence[DeclaredCheck],
    *,
    queue: str,
) -> AssetSyncReport:
    """Write the assets declared on ``queue`` -- their rows, edges and checks
    -- (see the module docstring): created, brought to the declaration, or
    left alone. One transaction holding the sync lock; the graph is checked
    whole before anything is written. A freshness policy's deadline is armed
    for each asset that has one."""
    created: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    for check in checks:
        if check.asset_key not in {a.key for a in assets}:
            raise AssetGraphRefused(
                f"check {check.name!r} is on asset {check.asset_key!r}, which is not "
                f"declared on queue {queue!r}"
            )
    async with db.transaction():
        await locked_key(db, SYNC_LOCK_NAMESPACE, "graph")
        graph = await load_graph(db)
        edges = _check_graph(graph, assets)
        for declared in assets:
            automation = declared.automation
            row = await db.query_one(
                SYNC_ASSET_SQL,
                declared.key,
                declared.group,
                declared.description,
                queue,
                declared.job_name,
                declared.code_version,
                None if declared.partitions is None else declared.partitions.to_json(),
                None
                if declared.freshness is None
                else declared.freshness.max_lag_seconds,
                None if automation is None else automation.condition.value,
                None if automation is None else automation.cron,
                "UTC" if automation is None else automation.timezone,
                False if automation is None else automation.all_upstreams_updated,
                declared.origin,
            )
            if row is None:
                unchanged.append(declared.key)
            elif row["created"]:
                created.append(declared.key)
            else:
                updated.append(declared.key)
        keys = [declared.key for declared in assets]
        all_edges = [edge for key in keys for edge in edges[key]]
        await db.execute(
            DROP_EDGES_SQL,
            keys,
            [e.downstream for e in all_edges],
            [e.upstream for e in all_edges],
        )
        if all_edges:
            await db.execute(
                SYNC_EDGES_SQL,
                [e.downstream for e in all_edges],
                [e.upstream for e in all_edges],
                [e.mapping.kind.value for e in all_edges],
                [e.mapping.offset for e in all_edges],
            )
        await db.execute(
            DROP_CHECKS_SQL,
            keys,
            [c.asset_key for c in checks],
            [c.name for c in checks],
        )
        if checks:
            await db.execute(
                SYNC_CHECKS_SQL,
                [c.asset_key for c in checks],
                [c.name for c in checks],
                [c.blocking for c in checks],
                [c.job_name for c in checks],
                [c.description for c in checks],
            )
        for declared in assets:
            if declared.freshness is not None:
                await arm_freshness(db, declared.key)
    if created or updated:
        logger.info(
            "declared assets on {queue}: {created} created, {updated} brought to "
            "their declaration",
            queue=queue,
            created=created,
            updated=updated,
        )
    return AssetSyncReport(tuple(created), tuple(updated), tuple(unchanged))


# =============================================================================
# Partitions: dynamic sets and the space an asset holds now
# =============================================================================

DYNAMIC_KEYS_SQL: Final = """
    SELECT partitions_name, key FROM jorb_asset_partition
     WHERE partitions_name = ANY($1::text[])
     ORDER BY id
"""

ADD_DYNAMIC_SQL: Final = """
    INSERT INTO jorb_asset_partition (partitions_name, key)
    SELECT $1, key FROM UNNEST($2::text[]) WITH ORDINALITY AS k(key, n)
     ORDER BY n
    ON CONFLICT (partitions_name, key) DO NOTHING
    RETURNING key
"""


async def dynamic_keys(db: Database, names: Sequence[str]) -> dict[str, list[str]]:
    """The keys of each dynamic set in ``names``, in the order added."""
    keys: dict[str, list[str]] = {name: [] for name in names}
    if names:
        for row in await db.query(DYNAMIC_KEYS_SQL, list(names)):
            keys[row["partitions_name"]].append(row["key"])
    return keys


async def add_dynamic_partitions(
    db: Database, name: str, keys: Sequence[str]
) -> list[str]:
    """Add ``keys`` to dynamic set ``name`` (each checked: :data:`~hyperdjango.jobs.asset_partitions.PARTITION_KEY`);
    the ones that were not there already, in order."""
    if not keys:
        return []
    if len(keys) > MAX_DYNAMIC_KEYS_PER_ADD:
        raise ValueError(
            f"add at most {MAX_DYNAMIC_KEYS_PER_ADD} dynamic partitions at once"
        )
    checked = [check_partition_key(key) for key in dict.fromkeys(keys)]
    rows = await db.query(ADD_DYNAMIC_SQL, name, checked)
    return [row["key"] for row in rows]


async def partition_space(
    db: Database, partitions: PartitionsDefinition, now: datetime
) -> PartitionSpace:
    """The partitions ``partitions`` holds at ``now`` (its dynamic sets read)."""
    return partitions.space(now, await dynamic_keys(db, dynamic_names(partitions)))


async def check_asset_partition(
    db: Database, asset: AssetRow, partition: str | None, now: datetime
) -> None:
    """Refuse ``partition`` for ``asset`` by name: one for an unpartitioned
    asset, none for a partitioned one, or a key that names no partition of
    it now (:class:`~hyperdjango.jobs.asset_partitions.PartitionKeyRefused`)."""
    if asset.partitions is None:
        if partition is not None:
            raise PartitionKeyRefused(
                f"asset {asset.key!r} is unpartitioned: it takes no partition key"
            )
        return
    if partition is None:
        raise PartitionKeyRefused(
            f"asset {asset.key!r} is partitioned ({asset.partitions.label()}): name "
            "the partition"
        )
    (await partition_space(db, asset.partitions, now)).index_of(partition)


# =============================================================================
# Events: observations, latest versions
# =============================================================================

RECORD_OBSERVATION_SQL: Final = """
    INSERT INTO jorb_asset_event (
        asset_key, asset_partition, kind, data_version, metadata, check_status)
    VALUES ($1, $2, 'observation', $3, $4, 'none')
    RETURNING id
"""


async def record_observation(
    db: Database,
    key: str,
    *,
    partition: str | None,
    data_version: str | None,
    metadata: Mapping[str, JSONValue] | None = None,
) -> int:
    """Record an OBSERVATION of asset ``key`` (``partition`` for a
    partitioned one): its data was looked at, elsewhere, and found at
    ``data_version``. A downstream that read another version is stale, and
    an eager downstream is materialized. Its event's id."""
    asset = await load_asset(db, check_asset_key(key))
    await check_asset_partition(db, asset, partition, utc_now())
    if data_version is not None and not isinstance(data_version, str):
        raise ValueError("an observation's data_version is a str or None")
    event_id: int = await db.query_val(
        RECORD_OBSERVATION_SQL, key, partition, data_version, dict(metadata or {})
    )
    ASSET_EVENTS.inc_tuple((AssetEventKind.OBSERVATION.value,))
    return event_id


#: The newest event of one partition of an asset ($2 NULL: unpartitioned).
LATEST_SQL: Final = """
    SELECT last_event_id, data_version FROM jorb_asset_latest
     WHERE asset_key = $1 AND asset_partition = $2
    UNION ALL
    SELECT last_event_id, data_version FROM jorb_asset_latest
     WHERE asset_key = $1 AND asset_partition IS NULL AND $2::text IS NULL
"""

#: The newest event of any partition of an asset.
LATEST_ANY_SQL: Final = """
    SELECT last_event_id, data_version FROM jorb_asset_latest
     WHERE asset_key = $1 ORDER BY last_event_id DESC LIMIT 1
"""

#: The newest events of several partitions of an asset.
LATEST_MANY_SQL: Final = """
    SELECT asset_partition, last_event_id, data_version FROM jorb_asset_latest
     WHERE asset_key = $1 AND asset_partition = ANY($2::text[])
"""


@dataclass(frozen=True, slots=True)
class LatestVersion:
    """An (asset, partition)'s newest event and its data version."""

    event_id: int
    data_version: str | None


async def latest_version(
    db: Database, key: str, partition: str | None
) -> LatestVersion | None:
    row = await db.query_one(LATEST_SQL, key, partition)
    return (
        None
        if row is None
        else LatestVersion(int(row["last_event_id"]), row["data_version"])
    )


async def latest_versions(
    db: Database, key: str, partitions: Sequence[str]
) -> dict[str, LatestVersion]:
    rows = await db.query(LATEST_MANY_SQL, key, list(partitions))
    return {
        row["asset_partition"]: LatestVersion(
            int(row["last_event_id"]), row["data_version"]
        )
        for row in rows
    }


async def latest_of_any(db: Database, key: str) -> LatestVersion | None:
    row = await db.query_one(LATEST_ANY_SQL, key)
    return (
        None
        if row is None
        else LatestVersion(int(row["last_event_id"]), row["data_version"])
    )


async def mapped_upstream(
    db: Database,
    graph: AssetGraph,
    asset: AssetRow,
    partition: str | None,
    now: datetime,
) -> dict[str, MappedPartitions]:
    """What ``partition`` of ``asset`` reads of each upstream, through its
    edges' mappings."""
    reads: dict[str, MappedPartitions] = {}
    for edge in graph.upstream_of(asset.key):
        upstream = graph.assets[edge.upstream]
        space = (
            await partition_space(db, upstream.partitions, now)
            if upstream.partitions is not None
            and edge.mapping.kind is MappingKind.TIME_WINDOW
            else None
        )
        reads[edge.upstream] = map_partition(
            edge.mapping, asset.partitions, partition, upstream.partitions, space
        )
    return reads


# =============================================================================
# Staleness (computed)
# =============================================================================

#: Each latest materialization of an asset (newest first, at most $2; one
#: partition when $3 is given, $4 says whether it is the unpartitioned one):
#: whether its code version is no longer the asset's, and which upstreams it
#: read have moved on -- a newer event with another data version (a NULL data
#: version compares by event).
STALENESS_SQL: Final = """
    SELECT l.asset_partition, l.last_materialization_id, l.last_materialized_at,
           l.check_status,
           (a.code_version IS NOT NULL
            AND l.code_version IS DISTINCT FROM a.code_version) AS code_changed,
           ARRAY(
             SELECT DISTINCT i.upstream_key
               FROM jorb_asset_event_input i
               CROSS JOIN LATERAL (
                   SELECT x.last_event_id, x.data_version FROM jorb_asset_latest x
                    WHERE i.all_partitions AND x.asset_key = i.upstream_key
                    ORDER BY x.last_event_id DESC LIMIT 1
               ) u
              WHERE i.event_id = l.last_materialization_id AND i.all_partitions
                AND u.last_event_id > COALESCE(i.upstream_event_id, 0)
                AND (u.data_version IS NULL
                     OR u.data_version IS DISTINCT FROM i.upstream_data_version)
             UNION
             SELECT i.upstream_key
               FROM jorb_asset_event_input i
               JOIN jorb_asset_latest u
                 ON u.asset_key = i.upstream_key AND u.asset_partition = i.upstream_partition
              WHERE i.event_id = l.last_materialization_id AND NOT i.all_partitions
                AND u.last_event_id > COALESCE(i.upstream_event_id, 0)
                AND (u.data_version IS NULL
                     OR u.data_version IS DISTINCT FROM i.upstream_data_version)
             UNION
             SELECT i.upstream_key
               FROM jorb_asset_event_input i
               JOIN jorb_asset_latest u
                 ON u.asset_key = i.upstream_key AND u.asset_partition IS NULL
              WHERE i.event_id = l.last_materialization_id AND NOT i.all_partitions
                AND i.upstream_partition IS NULL
                AND u.last_event_id > COALESCE(i.upstream_event_id, 0)
                AND (u.data_version IS NULL
                     OR u.data_version IS DISTINCT FROM i.upstream_data_version)
           ) AS changed_upstreams
      FROM jorb_asset_latest l
      JOIN jorb_asset a ON a.key = l.asset_key
     WHERE l.asset_key = $1
       AND l.last_materialization_id IS NOT NULL
       AND ($3::text[] IS NULL OR l.asset_partition = ANY($3::text[]))
       AND (NOT $4::boolean OR l.asset_partition IS NULL)
     ORDER BY l.last_materialization_id DESC
     LIMIT $2
"""


@dataclass(frozen=True, slots=True)
class PartitionStaleness:
    """Why one partition's latest materialization is stale (empty: it is not)."""

    partition: str | None
    code_changed: bool
    changed_upstreams: tuple[str, ...]
    #: The latest materialization judged.
    materialization_id: int = 0

    @property
    def stale(self) -> bool:
        return self.code_changed or bool(self.changed_upstreams)

    def causes(self) -> list[str]:
        causes = ["code_version changed"] if self.code_changed else []
        causes.extend(f"upstream {key} changed" for key in self.changed_upstreams)
        return causes


async def partition_staleness(
    db: Database,
    key: str,
    *,
    partitions: Sequence[str] | None = None,
    unpartitioned: bool = False,
    limit: int = MAX_STALENESS_ROWS,
) -> list[PartitionStaleness]:
    """The direct staleness of asset ``key``'s latest materializations --
    every partition's (newest first, at most ``limit``), or those of
    ``partitions``, or the unpartitioned one's (``unpartitioned``)."""
    rows = await db.query(
        STALENESS_SQL,
        key,
        limit,
        None if partitions is None else list(partitions),
        unpartitioned,
    )
    return [
        PartitionStaleness(
            partition=row["asset_partition"],
            code_changed=bool(row["code_changed"]),
            changed_upstreams=tuple(row["changed_upstreams"] or ()),
            materialization_id=int(row["last_materialization_id"]),
        )
        for row in rows
    ]


async def stale_assets(db: Database, graph: AssetGraph) -> dict[str, list[str]]:
    """Every stale asset and why: an asset with a stale partition (its
    causes, deduplicated), and every asset downstream of one
    (``upstream <key> stale``)."""
    causes: dict[str, list[str]] = {}
    for key in graph.assets:
        found: list[str] = []
        for staleness in await partition_staleness(db, key):
            for cause in staleness.causes():
                if cause not in found:
                    found.append(cause)
        if found:
            causes[key] = found
    for key in list(causes):
        for downstream in graph.reach([key], upstream=False):
            note = f"upstream {key} stale"
            entry = causes.setdefault(downstream, [])
            if note not in entry:
                entry.append(note)
    return causes


# =============================================================================
# Freshness
# =============================================================================

_FRESHNESS_COLUMNS: Final = """
    SELECT a.id, a.key, a.freshness_max_lag_seconds, a.created_at,
           (SELECT max(l.last_materialized_at) FROM jorb_asset_latest l
             WHERE l.asset_key = a.key AND l.last_materialized_at IS NOT NULL)
             AS last_materialized_at
      FROM jorb_asset a
"""
#: An asset's freshness facts, by key and by id (the deadline's subject).
FRESHNESS_BY_KEY_SQL: Final = _FRESHNESS_COLUMNS + " WHERE a.key = $1"
FRESHNESS_BY_ID_SQL: Final = _FRESHNESS_COLUMNS + " WHERE a.id = $1"

RECORD_FRESHNESS_MISS_SQL: Final = """
    INSERT INTO jorb_asset_freshness_miss (asset_key, due_at, last_materialized_at)
    VALUES ($1, $2, $3)
    ON CONFLICT (asset_key, due_at) DO NOTHING
    RETURNING id
"""


@dataclass(frozen=True, slots=True)
class FreshnessState:
    """An asset's freshness now: its last materialization, when it is next
    due, whether that has passed."""

    max_lag_seconds: int
    last_materialized_at: datetime | None
    due_at: datetime

    def fresh_at(self, now: datetime) -> bool:
        return now <= self.due_at


def _freshness_of(row: Mapping[str, Any]) -> FreshnessState | None:
    lag = row["freshness_max_lag_seconds"]
    if lag is None:
        return None
    last: datetime | None = row["last_materialized_at"]
    since = last if last is not None else row["created_at"]
    return FreshnessState(int(lag), last, since + timedelta(seconds=int(lag)))


async def arm_freshness(db: Database, key: str) -> None:
    """Keep asset ``key``'s one queued freshness deadline at its due instant
    (moved in place; armed anew when none is pending). Inside the caller's
    transaction."""
    row = await db.query_one(FRESHNESS_BY_KEY_SQL, key)
    if row is None:
        return
    state = _freshness_of(row)
    if state is None:
        return
    subject = EntityRef(ASSET_SUBJECT, int(row["id"]))
    await reschedule(
        FRESHNESS_KIND,
        subject,
        state.due_at,
        seq=await next_seq(FRESHNESS_KIND, subject, db=db),
        db=db,
    )


async def _on_freshness(due: Due, db: Database) -> None:
    """Judge one freshness deadline (see the module docstring), in the
    fire's transaction."""
    row = await db.query_one(FRESHNESS_BY_ID_SQL, due.subject.int_id)
    if row is None:
        return
    state = _freshness_of(row)
    if state is None:
        return
    if state.due_at > due.at:
        # Materialized since this deadline was set: due later.
        await schedule(
            FRESHNESS_KIND, due.subject, state.due_at, seq=due.seq + 1, db=db
        )
        return
    missed = await db.query_val(
        RECORD_FRESHNESS_MISS_SQL, row["key"], state.due_at, state.last_materialized_at
    )
    if missed is not None:
        FRESHNESS_MISSED.inc()
        logger.warning(
            "asset {key}: not materialized within {lag}s (due {due}, last {last})",
            key=row["key"],
            lag=state.max_lag_seconds,
            due=state.due_at.isoformat(),
            last="never"
            if state.last_materialized_at is None
            else state.last_materialized_at.isoformat(),
        )
    await schedule(
        FRESHNESS_KIND,
        due.subject,
        due.at + timedelta(seconds=state.max_lag_seconds),
        seq=due.seq + 1,
        db=db,
    )


register_deadline_kind(
    DeadlineKind(FRESHNESS_KIND, _on_freshness, runner=DEADLINE_RUNNER)
)


__all__ = [
    "ASSET_SUBJECT",
    "FRESHNESS_KIND",
    "MAX_STALENESS_ROWS",
    "AssetGraph",
    "AssetGraphRefused",
    "AssetNotDeclared",
    "AssetRow",
    "AssetSyncReport",
    "Edge",
    "FreshnessState",
    "LatestVersion",
    "PartitionStaleness",
    "add_dynamic_partitions",
    "arm_freshness",
    "check_asset_partition",
    "dynamic_keys",
    "latest_of_any",
    "latest_version",
    "latest_versions",
    "load_asset",
    "load_graph",
    "mapped_upstream",
    "partition_space",
    "partition_staleness",
    "record_observation",
    "stale_assets",
    "sync_assets",
]
