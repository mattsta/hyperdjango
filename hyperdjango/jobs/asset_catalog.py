"""The asset catalog: what an operator reads about assets, on every surface.

The admin API (:class:`~hyperdjango.jobs.admin_api.AdminAPI`), ``hyper jobs
assets ...`` and the front's ``/assets`` pages answer from these reads, so an
asset reads the same everywhere:

* :func:`list_assets` -- every asset with its partitions (how many, how many
  materialized, how many missing), its last materialization, freshness,
  staleness (with causes), the check status of its materializations and
  whether one is in flight;
* :func:`asset_detail` -- one asset: the above, its lineage one step up and
  down with each edge's mapping, its declared checks with their newest
  answers, its newest events, automation decisions and freshness misses;
* :func:`lineage` -- the whole graph up and/or down from an asset;
* :func:`asset_events` -- an asset's (or a partition's) history, newest first,
  each event with its value (a stored one described by its row) and the
  upstream versions it read, each with the materialization its value came from;
* :func:`asset_event_value` -- one event's value whole, a stored one read
  back from its store through the EVENT (it outlives the job that wrote it);
* :func:`partition_page` -- one page of an asset's partitions with each one's
  status (missing, materialized, stale, check failed / pending,
  materializing): arithmetic over the partition space, so a page of a
  10,000-partition asset reads that page only;
* :func:`check_results`, :func:`automation_decisions`, :func:`freshness_misses`.

Every read is bounded by its ``limit``; JSON forms are each record's
``to_json()``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from hyperdjango.database import Database
from hyperdjango.keyset import decode_boundary, encode_cursor
from hyperdjango.types import JSONObject, JSONValue

from .asset_store import (
    AssetGraph,
    AssetRow,
    load_asset,
    load_graph,
    partition_space,
    partition_staleness,
    stale_assets,
)
from .db import AutomationConsumer
from .stored_results import describe_stored, resolve_stored, stored_pointer


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


#: A partition's status on the catalog's grid, by name.
STATUS_MISSING: Final = "missing"
STATUS_MATERIALIZED: Final = "materialized"
STATUS_STALE: Final = "stale"
STATUS_CHECK_FAILED: Final = "check_failed"
STATUS_CHECK_PENDING: Final = "check_pending"
STATUS_MATERIALIZING: Final = "materializing"


@dataclass(frozen=True, slots=True)
class FreshnessView:
    """An asset's freshness now (its policy declared)."""

    max_lag_seconds: int
    due_at: datetime
    fresh: bool

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "max_lag_seconds": self.max_lag_seconds,
            "due_at": self.due_at.isoformat(),
            "fresh": self.fresh,
        }


@dataclass(frozen=True, slots=True)
class AssetSummary:
    """One asset as the catalog lists it."""

    key: str
    group: str | None
    description: str | None
    queue: str
    external: bool
    code_version: str | None
    partitions: str | None
    partitions_total: int
    partitions_materialized: int
    last_materialized_at: datetime | None
    freshness: FreshnessView | None
    stale_causes: tuple[str, ...]
    checks_failed: int
    checks_pending: int
    materializing: int
    automation: str | None

    @property
    def partitions_missing(self) -> int:
        return max(0, self.partitions_total - self.partitions_materialized)

    @property
    def stale(self) -> bool:
        return bool(self.stale_causes)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "key": self.key,
            "group": self.group,
            "description": self.description,
            "queue": self.queue,
            "external": self.external,
            "code_version": self.code_version,
            "partitions": self.partitions,
            "partitions_total": self.partitions_total,
            "partitions_materialized": self.partitions_materialized,
            "partitions_missing": self.partitions_missing,
            "last_materialized_at": _iso(self.last_materialized_at),
            "freshness": None if self.freshness is None else self.freshness.to_json(),
            "stale": self.stale,
            "stale_causes": list(self.stale_causes),
            "checks_failed": self.checks_failed,
            "checks_pending": self.checks_pending,
            "materializing": self.materializing,
            "automation": self.automation,
        }


STATS_SQL: Final = """
    SELECT asset_key,
           count(*) FILTER (WHERE last_materialization_id IS NOT NULL) AS materialized,
           max(last_materialized_at) AS last_materialized_at,
           count(*) FILTER (WHERE check_status = 'failed') AS checks_failed,
           count(*) FILTER (WHERE check_status = 'pending') AS checks_pending
      FROM jorb_asset_latest
     WHERE asset_key = ANY($1::text[])
     GROUP BY asset_key
"""

LIVE_SQL: Final = """
    SELECT asset_key, count(*) AS live FROM jorb
     WHERE asset_key = ANY($1::text[])
       AND state IN ('queued', 'claimed', 'running', 'waiting')
     GROUP BY asset_key
"""


def _automation_label(row: AssetRow) -> str | None:
    if row.automation is None:
        return None
    if row.automation_cron is None:
        return row.automation.value
    upstreams = ", all upstreams updated" if row.automation_all_upstreams else ""
    return (
        f"{row.automation.value} {row.automation_cron} "
        f"({row.automation_timezone}{upstreams})"
    )


async def _summaries(
    db: Database, graph: AssetGraph, keys: Sequence[str], now: datetime
) -> list[AssetSummary]:
    stats = {row["asset_key"]: row for row in await db.query(STATS_SQL, list(keys))}
    live = {
        row["asset_key"]: int(row["live"])
        for row in await db.query(LIVE_SQL, list(keys))
    }
    stale = await stale_assets(db, graph)
    summaries: list[AssetSummary] = []
    for key in keys:
        row = graph.assets[key]
        stat = stats.get(key)
        last: datetime | None = None if stat is None else stat["last_materialized_at"]
        total = (
            1
            if row.partitions is None
            else (await partition_space(db, row.partitions, now)).count
        )
        freshness = None
        if row.freshness_max_lag_seconds is not None:
            since = last if last is not None else row.created_at
            due = since + timedelta(seconds=row.freshness_max_lag_seconds)
            freshness = FreshnessView(row.freshness_max_lag_seconds, due, now <= due)
        summaries.append(
            AssetSummary(
                key=key,
                group=row.group_name,
                description=row.description,
                queue=row.queue,
                external=row.external,
                code_version=row.code_version,
                partitions=None if row.partitions is None else row.partitions.label(),
                partitions_total=total,
                partitions_materialized=0
                if stat is None
                else int(stat["materialized"]),
                last_materialized_at=last,
                freshness=freshness,
                stale_causes=tuple(stale.get(key, ())),
                checks_failed=0 if stat is None else int(stat["checks_failed"]),
                checks_pending=0 if stat is None else int(stat["checks_pending"]),
                materializing=live.get(key, 0),
                automation=_automation_label(row),
            )
        )
    return summaries


async def list_assets(
    db: Database,
    *,
    group: str | None = None,
    stale_only: bool = False,
    unfresh_only: bool = False,
) -> list[AssetSummary]:
    """Every declared asset (one ``group``'s when given), by key; only the
    stale (``stale_only``) or the unfresh (``unfresh_only``) ones when asked."""
    graph = await load_graph(db)
    now: datetime = await db.query_val("SELECT now()")
    keys = [
        key
        for key, row in graph.assets.items()
        if group is None or row.group_name == group
    ]
    summaries = await _summaries(db, graph, keys, now)
    if stale_only:
        summaries = [s for s in summaries if s.stale]
    if unfresh_only:
        summaries = [
            s for s in summaries if s.freshness is not None and not s.freshness.fresh
        ]
    return summaries


# =============================================================================
# One asset
# =============================================================================


@dataclass(frozen=True, slots=True)
class LineageEdge:
    """``downstream`` reads ``upstream`` through ``mapping``."""

    upstream: str
    downstream: str
    mapping: str
    offset: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "upstream": self.upstream,
            "downstream": self.downstream,
            "mapping": self.mapping,
            "offset": self.offset,
        }


@dataclass(frozen=True, slots=True)
class Lineage:
    """An asset's lineage: the assets up and down from it (nearest first)
    and every edge among them and it."""

    key: str
    upstream: tuple[str, ...]
    downstream: tuple[str, ...]
    edges: tuple[LineageEdge, ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "key": self.key,
            "upstream": list(self.upstream),
            "downstream": list(self.downstream),
            "edges": [edge.to_json() for edge in self.edges],
        }


def lineage_of(
    graph: AssetGraph, key: str, *, upstream: bool = True, downstream: bool = True
) -> Lineage:
    """Asset ``key``'s lineage in ``graph``."""
    ups = graph.reach([key], upstream=True) if upstream else []
    downs = graph.reach([key], upstream=False) if downstream else []
    members = {key, *ups, *downs}
    edges = tuple(
        LineageEdge(e.upstream, e.downstream, e.mapping.kind.value, e.mapping.offset)
        for e in graph.edges
        if e.upstream in members and e.downstream in members
    )
    return Lineage(key, tuple(ups), tuple(downs), edges)


async def lineage(
    db: Database, key: str, *, upstream: bool = True, downstream: bool = True
) -> Lineage:
    """Asset ``key``'s lineage (:class:`~hyperdjango.jobs.asset_store.AssetNotDeclared`
    for an unknown key)."""
    graph = await load_graph(db)
    await load_asset(db, key)
    return lineage_of(graph, key, upstream=upstream, downstream=downstream)


@dataclass(frozen=True, slots=True)
class EventInputView:
    """One upstream version a materialization read
    (``jorb_asset_event_input``): the upstream and the partition read (None:
    unpartitioned, or ``all_partitions``), its latest event then and that
    event's data version -- and, when the materializer took the upstream's
    VALUE, the materialization the value came from (``value_event_id``: the
    value's lineage)."""

    upstream_key: str
    upstream_partition: str | None
    all_partitions: bool
    upstream_event_id: int | None
    upstream_data_version: str | None
    value_event_id: int | None

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> EventInputView:
        """One row of :data:`EVENT_INPUTS_SQL`."""
        return cls(
            upstream_key=row["upstream_key"],
            upstream_partition=row["upstream_partition"],
            all_partitions=bool(row["all_partitions"]),
            upstream_event_id=row["upstream_event_id"],
            upstream_data_version=row["upstream_data_version"],
            value_event_id=row["value_event_id"],
        )

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "upstream_key": self.upstream_key,
            "upstream_partition": self.upstream_partition,
            "all_partitions": self.all_partitions,
            "upstream_event_id": self.upstream_event_id,
            "upstream_data_version": self.upstream_data_version,
            "value_event_id": self.value_event_id,
        }


@dataclass(frozen=True, slots=True)
class AssetEventView:
    """One materialization or observation as the catalog shows it: with its
    VALUE as the event keeps it (inline, or the pointer to a stored result,
    whose row -- store, path, size, SHA-256, settled -- is ``value_stored``,
    as a job view shows a stored result), where the value reads back whole
    (``value_url``: the event's own, so it reads after job retention took
    the job that wrote it) and the upstream versions it read (``inputs``,
    each with the materialization its value came from)."""

    id: int
    asset_key: str
    kind: str
    partition: str | None
    job_id: int | None
    dag_run_id: int | None
    data_version: str | None
    code_version: str | None
    check_status: str
    metadata: Mapping[str, JSONValue]
    recorded_at: datetime
    value: JSONValue = None
    value_stored: tuple[JSONObject, ...] = ()
    inputs: tuple[EventInputView, ...] = ()

    @classmethod
    def of(
        cls,
        row: Mapping[str, Any],
        stored: Sequence[JSONObject] = (),
        inputs: Sequence[EventInputView] = (),
    ) -> AssetEventView:
        return cls(
            id=int(row["id"]),
            asset_key=row["asset_key"],
            kind=row["kind"],
            partition=row["asset_partition"],
            job_id=row["job_id"],
            dag_run_id=row["dag_run_id"],
            data_version=row["data_version"],
            code_version=row["code_version"],
            check_status=row["check_status"],
            metadata=frozendict(row["metadata"] or {}),
            recorded_at=row["created_at"],
            value=row["value"],
            value_stored=tuple(stored),
            inputs=tuple(inputs),
        )

    @property
    def value_url(self) -> str | None:
        """Where the event's value reads back whole (a stored one from its
        store, checked), ``GET /api/assets/{key}/events/{id}/value``; None
        when it carries no value."""
        if self.value is None:
            return None
        return event_value_url(self.asset_key, self.id)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.id,
            "asset_key": self.asset_key,
            "kind": self.kind,
            "partition": self.partition,
            "job_id": self.job_id,
            "dag_run_id": self.dag_run_id,
            "data_version": self.data_version,
            "code_version": self.code_version,
            "check_status": self.check_status,
            "metadata": dict(self.metadata),
            "recorded_at": self.recorded_at.isoformat(),
            "value": self.value,
            "value_stored": list(self.value_stored),
            "value_url": self.value_url,
            "inputs": [i.to_json() for i in self.inputs],
        }


def event_value_url(key: str, event_id: int) -> str:
    """The route reading asset ``key``'s event ``event_id``'s value back
    (``asset_pages``): a key is letters, digits, '_' and '-'
    (``enqueue_rules.ASSET_KEY``), so it needs no escaping."""
    return f"/api/assets/{key}/events/{event_id}/value"


#: One page of an asset's events, newest first, below the boundary id the
#: previous page's cursor carries. ($1 asset, $2 partition or NULL, $3 the
#: boundary or NULL for the first page, $4 at most)
EVENTS_SQL: Final = """
    SELECT id, asset_key, kind, asset_partition, job_id, dag_run_id,
           data_version, code_version, check_status, metadata, created_at, value
      FROM jorb_asset_event
     WHERE asset_key = $1
       AND ($2::text IS NULL OR asset_partition = $2)
       AND ($3::bigint IS NULL OR id < $3)
     ORDER BY id DESC
     LIMIT $4
"""


def events_cursor_scope(key: str, partition: str | None) -> str:
    """What an event listing's cursor is signed for: the listing (the event
    table newest first), the asset and the partition, so a cursor of one
    asset's events read on another's — or on another partition — is refused (:class:`hyperdjango.keyset.CursorRefused`, a 400)."""
    return f"jorb_asset_event:-id@{key}:{'' if partition is None else partition}"


def _events_boundary(cursor: str | None, scope: str) -> int | None:
    """The event id an events cursor continues below, or None for the first
    page (no cursor). A cursor that is present and is not one of this
    listing's is refused (:func:`hyperdjango.keyset.decode_boundary`)."""
    if not cursor:
        return None
    return decode_boundary(cursor, scope, int)


@dataclass(frozen=True, slots=True)
class AssetEventPage:
    """One keyset page of an asset's events, newest first: the events under
    ``results`` and the cursor of the next page (None on the last)."""

    results: tuple[AssetEventView, ...]
    next_cursor: str | None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "results": [event.to_json() for event in self.results],
            "next_cursor": self.next_cursor,
        }


#: The inputs of a page of events, each event's in its order (the primary
#: key, event_id then seq). ($1 the event ids)
EVENT_INPUTS_SQL: Final = """
    SELECT event_id, upstream_key, upstream_partition, all_partitions,
           upstream_event_id, upstream_data_version, value_event_id
      FROM jorb_asset_event_input
     WHERE event_id = ANY($1::bigint[])
     ORDER BY event_id, seq
"""


async def asset_events(
    db: Database,
    key: str,
    *,
    partition: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> AssetEventPage:
    """One keyset page of asset ``key``'s events, newest first
    (``partition``'s only when given; ``cursor`` the previous page's
    ``next_cursor``), each with its value -- a stored one described by its
    row (``describe_stored``, one statement for the page, no object read) --
    and its inputs' lineage."""
    scope = events_cursor_scope(key, partition)
    boundary = _events_boundary(cursor, scope)
    # bounded: limit is a PageLimit (1..REQUEST_MAX_LIMIT); one row more says
    # whether a next page exists
    rows = await db.query(EVENTS_SQL, key, partition, boundary, limit + 1)
    more = len(rows) > limit
    # bounded: rows holds at most limit + 1, the LIMIT above
    rows = rows[:limit]
    if not rows:
        return AssetEventPage((), None)
    next_cursor = encode_cursor("next", (int(rows[-1]["id"]),), scope) if more else None
    inputs: dict[int, list[EventInputView]] = {}
    for found in await db.query(EVENT_INPUTS_SQL, [int(row["id"]) for row in rows]):
        inputs.setdefault(int(found["event_id"]), []).append(EventInputView.of(found))
    # Every event's value as one list: describe_stored reads the pointers
    # among a list's elements in one statement.
    described: dict[int, JSONObject] = {}
    for found in await describe_stored(db, [row["value"] for row in rows]):
        row_id = found["id"]  # an int: describe_stored's id column
        assert isinstance(row_id, int)
        described[row_id] = found
    views: list[AssetEventView] = []
    for row in rows:
        pointer = stored_pointer(row["value"])
        stored = described.get(pointer) if pointer is not None else None
        views.append(
            AssetEventView.of(
                row,
                () if stored is None else (stored,),
                inputs.get(int(row["id"]), ()),
            )
        )
    return AssetEventPage(tuple(views), next_cursor)


class AssetEventNotFound(LookupError):
    """No event of that id is asset ``key``'s (never recorded, aged out by
    retention, or another asset's)."""


#: One event's value as the event keeps it. ($1 asset, $2 event)
EVENT_VALUE_SQL: Final = """
    SELECT value FROM jorb_asset_event WHERE id = $2 AND asset_key = $1
"""


async def asset_event_value(db: Database, key: str, event_id: int) -> JSONValue:
    """Asset ``key``'s event ``event_id``'s value whole: an inline one as it
    is, a stored one read from its store and checked against its row's size
    and SHA-256 (``resolve_stored``: ``StoredResultMissing`` when the object
    is gone, ``StoredResultCorrupt`` when it changed); None when the event
    carries none. Read from the EVENT, which holds its stored row after job
    retention deleted the job that wrote it. :class:`AssetEventNotFound`
    when no such event is the asset's."""
    row = await db.query_one(EVENT_VALUE_SQL, key, event_id)
    if row is None:
        raise AssetEventNotFound(f"asset {key!r} has no event {event_id}")
    return await resolve_stored(db, row["value"])


@dataclass(frozen=True, slots=True)
class CheckView:
    """One declared check with its newest answer."""

    name: str
    blocking: bool
    description: str | None
    last_passed: bool | None
    last_severity: str | None
    last_partition: str | None
    last_event_id: int | None
    last_at: datetime | None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "name": self.name,
            "blocking": self.blocking,
            "description": self.description,
            "last_passed": self.last_passed,
            "last_severity": self.last_severity,
            "last_partition": self.last_partition,
            "last_event_id": self.last_event_id,
            "last_at": _iso(self.last_at),
        }


CHECKS_SQL: Final = """
    SELECT c.name, c.blocking, c.description,
           r.passed, r.severity, r.asset_partition, r.event_id, r.created_at
      FROM jorb_asset_check c
      LEFT JOIN LATERAL (
          SELECT passed, severity, asset_partition, event_id, created_at
            FROM jorb_asset_check_result x
           WHERE x.asset_key = c.asset_key AND x.check_name = c.name
           ORDER BY x.id DESC LIMIT 1
      ) r ON TRUE
     WHERE c.asset_key = $1
     ORDER BY c.name
"""


@dataclass(frozen=True, slots=True)
class CheckResultView:
    """One check answer for one materialization."""

    id: int
    check_name: str
    event_id: int
    partition: str | None
    job_id: int | None
    passed: bool
    blocking: bool
    severity: str
    description: str | None
    metadata: Mapping[str, JSONValue]
    recorded_at: datetime

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.id,
            "check": self.check_name,
            "event_id": self.event_id,
            "partition": self.partition,
            "job_id": self.job_id,
            "passed": self.passed,
            "blocking": self.blocking,
            "severity": self.severity,
            "description": self.description,
            "metadata": dict(self.metadata),
            "recorded_at": self.recorded_at.isoformat(),
        }


CHECK_RESULTS_SQL: Final = """
    SELECT id, check_name, event_id, asset_partition, job_id, passed, blocking,
           severity, description, metadata, created_at
      FROM jorb_asset_check_result
     WHERE asset_key = $1 AND ($2::text IS NULL OR check_name = $2)
     ORDER BY id DESC
     LIMIT $3
"""


async def check_results(
    db: Database, key: str, *, check: str | None = None, limit: int = 50
) -> list[CheckResultView]:
    """Asset ``key``'s check answers, newest first (one check's when given)."""
    rows = await db.query(CHECK_RESULTS_SQL, key, check, limit)
    return [
        CheckResultView(
            id=int(row["id"]),
            check_name=row["check_name"],
            event_id=int(row["event_id"]),
            partition=row["asset_partition"],
            job_id=row["job_id"],
            passed=bool(row["passed"]),
            blocking=bool(row["blocking"]),
            severity=row["severity"],
            description=row["description"],
            metadata=frozendict(row["metadata"] or {}),
            recorded_at=row["created_at"],
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class DecisionView:
    """One automation decision: the "why did / didn't it run"."""

    id: int
    partition: str | None
    condition: str
    fired: bool
    reason: str
    dag_run_id: int | None
    decided_at: datetime

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.id,
            "partition": self.partition,
            "condition": self.condition,
            "fired": self.fired,
            "reason": self.reason,
            "dag_run_id": self.dag_run_id,
            "decided_at": self.decided_at.isoformat(),
        }


DECISIONS_SQL: Final = """
    SELECT id, asset_partition, condition, fired, reason, dag_run_id, created_at
      FROM jorb_automation_decision
     WHERE consumer_kind = $1 AND consumer_name = $2
     ORDER BY id DESC
     LIMIT $3
"""


async def automation_decisions(
    db: Database,
    name: str,
    *,
    consumer: AutomationConsumer = AutomationConsumer.ASSET,
    limit: int = 50,
) -> list[DecisionView]:
    """An asset's (or a DAG's) automation decisions, newest first."""
    rows = await db.query(DECISIONS_SQL, consumer.value, name, limit)
    return [
        DecisionView(
            id=int(row["id"]),
            partition=row["asset_partition"],
            condition=row["condition"],
            fired=bool(row["fired"]),
            reason=row["reason"],
            dag_run_id=row["dag_run_id"],
            decided_at=row["created_at"],
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class FreshnessMissView:
    """One freshness miss."""

    id: int
    asset_key: str
    due_at: datetime
    last_materialized_at: datetime | None
    recorded_at: datetime

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.id,
            "asset": self.asset_key,
            "due_at": self.due_at.isoformat(),
            "last_materialized_at": _iso(self.last_materialized_at),
            "recorded_at": self.recorded_at.isoformat(),
        }


FRESHNESS_MISSES_SQL: Final = """
    SELECT id, asset_key, due_at, last_materialized_at, created_at
      FROM jorb_asset_freshness_miss
     WHERE ($1::text IS NULL OR asset_key = $1)
     ORDER BY id DESC
     LIMIT $2
"""


async def freshness_misses(
    db: Database, *, key: str | None = None, limit: int = 50
) -> list[FreshnessMissView]:
    """Freshness misses, newest first (one asset's when ``key`` is given)."""
    rows = await db.query(FRESHNESS_MISSES_SQL, key, limit)
    return [
        FreshnessMissView(
            id=int(row["id"]),
            asset_key=row["asset_key"],
            due_at=row["due_at"],
            last_materialized_at=row["last_materialized_at"],
            recorded_at=row["created_at"],
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class AssetDetail:
    """One asset as its page and ``assets show`` read it."""

    summary: AssetSummary
    lineage: Lineage
    checks: tuple[CheckView, ...]
    events: tuple[AssetEventView, ...]
    decisions: tuple[DecisionView, ...]
    misses: tuple[FreshnessMissView, ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            **self.summary.to_json(),
            "lineage": self.lineage.to_json(),
            "checks": [check.to_json() for check in self.checks],
            "events": [event.to_json() for event in self.events],
            "decisions": [decision.to_json() for decision in self.decisions],
            "freshness_misses": [miss.to_json() for miss in self.misses],
        }


async def asset_detail(db: Database, key: str, *, limit: int = 20) -> AssetDetail:
    """Asset ``key`` whole (see the module docstring);
    :class:`~hyperdjango.jobs.asset_store.AssetNotDeclared` for an unknown key."""
    await load_asset(db, key)
    graph = await load_graph(db)
    now: datetime = await db.query_val("SELECT now()")
    (summary,) = await _summaries(db, graph, [key], now)
    checks = tuple(
        CheckView(
            name=row["name"],
            blocking=bool(row["blocking"]),
            description=row["description"],
            last_passed=row["passed"],
            last_severity=row["severity"],
            last_partition=row["asset_partition"],
            last_event_id=row["event_id"],
            last_at=row["created_at"],
        )
        for row in await db.query(CHECKS_SQL, key)
    )
    return AssetDetail(
        summary=summary,
        lineage=lineage_of(graph, key),
        checks=checks,
        events=(await asset_events(db, key, limit=limit)).results,
        decisions=tuple(await automation_decisions(db, key, limit=limit)),
        misses=tuple(await freshness_misses(db, key=key, limit=limit)),
    )


# =============================================================================
# Partitions health
# =============================================================================


@dataclass(frozen=True, slots=True)
class PartitionView:
    """One partition on the catalog's grid."""

    key: str | None
    status: str
    last_materialized_at: datetime | None
    data_version: str | None
    materializations: int
    stale_causes: tuple[str, ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "partition": self.key,
            "status": self.status,
            "last_materialized_at": _iso(self.last_materialized_at),
            "data_version": self.data_version,
            "materializations": self.materializations,
            "stale_causes": list(self.stale_causes),
        }


@dataclass(frozen=True, slots=True)
class PartitionPage:
    """One page of an asset's partitions (newest first), and how many there are."""

    key: str
    total: int
    offset: int
    limit: int
    partitions: tuple[PartitionView, ...]
    counts: Mapping[str, int]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "key": self.key,
            "total": self.total,
            "offset": self.offset,
            "limit": self.limit,
            "counts": dict(self.counts),
            "partitions": [p.to_json() for p in self.partitions],
        }


PAGE_LATEST_SQL: Final = """
    SELECT asset_partition, last_materialization_id, last_materialized_at,
           data_version, materializations, check_status
      FROM jorb_asset_latest
     WHERE asset_key = $1
       AND (($2::text[] IS NULL AND asset_partition IS NULL)
            OR asset_partition = ANY($2::text[]))
"""

PAGE_LIVE_SQL: Final = """
    SELECT DISTINCT asset_partition FROM jorb
     WHERE asset_key = $1
       AND (($2::text[] IS NULL AND asset_partition IS NULL)
            OR asset_partition = ANY($2::text[]))
       AND state IN ('queued', 'claimed', 'running', 'waiting')
"""


def _status(
    latest: Mapping[str, Any] | None, live: bool, stale: tuple[str, ...]
) -> str:
    if live:
        return STATUS_MATERIALIZING
    if latest is None or latest["last_materialization_id"] is None:
        return STATUS_MISSING
    if latest["check_status"] == "failed":
        return STATUS_CHECK_FAILED
    if stale:
        return STATUS_STALE
    if latest["check_status"] == "pending":
        return STATUS_CHECK_PENDING
    return STATUS_MATERIALIZED


async def partition_page(
    db: Database, key: str, *, offset: int = 0, limit: int = 100
) -> PartitionPage:
    """One page of asset ``key``'s partitions, NEWEST first (``offset`` 0 is
    the newest), each with its status, and the page's count of each status:
    arithmetic over the partition space, so only the page is read."""
    asset = await load_asset(db, key)
    now: datetime = await db.query_val("SELECT now()")
    if asset.partitions is None:
        total = 1
        keys: list[str | None] = [None] if offset == 0 else []
    else:
        space = await partition_space(db, asset.partitions, now)
        total = space.count
        first = max(0, total - offset - limit)
        last = total - offset
        keys = (
            list(reversed(space.keys(first, max(0, last - first)))) if last > 0 else []
        )
    named = [k for k in keys if k is not None]
    selector = None if asset.partitions is None else named
    latest = {
        row["asset_partition"]: row
        for row in await db.query(PAGE_LATEST_SQL, key, selector)
    }
    live = {
        row["asset_partition"] for row in await db.query(PAGE_LIVE_SQL, key, selector)
    }
    stale = {
        item.partition: tuple(item.causes())
        for item in await partition_staleness(
            db,
            key,
            partitions=None if asset.partitions is None else named,
            unpartitioned=asset.partitions is None,
            limit=max(1, len(keys)),
        )
    }
    views: list[PartitionView] = []
    counts: dict[str, int] = {}
    for partition in keys:
        row = latest.get(partition)
        causes = stale.get(partition, ())
        status = _status(row, partition in live, causes)
        counts[status] = counts.get(status, 0) + 1
        views.append(
            PartitionView(
                key=partition,
                status=status,
                last_materialized_at=None
                if row is None
                else row["last_materialized_at"],
                data_version=None if row is None else row["data_version"],
                materializations=0 if row is None else int(row["materializations"]),
                stale_causes=causes,
            )
        )
    return PartitionPage(key, total, offset, limit, tuple(views), counts)


__all__ = [
    "AssetDetail",
    "AssetEventNotFound",
    "AssetEventPage",
    "AssetEventView",
    "AssetSummary",
    "CheckResultView",
    "CheckView",
    "DecisionView",
    "EventInputView",
    "FreshnessMissView",
    "FreshnessView",
    "Lineage",
    "LineageEdge",
    "PartitionPage",
    "PartitionView",
    "asset_detail",
    "asset_event_value",
    "asset_events",
    "automation_decisions",
    "check_results",
    "event_value_url",
    "freshness_misses",
    "lineage",
    "lineage_of",
    "list_assets",
    "partition_page",
]
