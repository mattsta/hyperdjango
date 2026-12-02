"""Materialization runs: an asset selection's DAG run, built from the asset graph.

Materializing assets -- by hand (``hyper jobs assets materialize``, the admin
API, the catalog's button), by a backfill or by automation -- builds ONE DAG
run (:func:`materialize_assets`) from the graph as ``jorb_asset`` /
``jorb_asset_dependency`` / ``jorb_asset_check`` hold it, so any process can
start one without the application's code:

* a node per selected asset, named by its key, running its materializer
  (``asset:<key>``) on the asset's queue;
* a node per check of each selected asset (``<key>:<check>``), after its asset;
* an edge for every dependency between two selected assets, and from each
  BLOCKING check of an upstream to the selected downstream: a blocking check
  that fails dead-letters its node, so the run's gate parks everything
  downstream of it (``upstream_failed``) and the run fails -- re-running the
  check (``dead-letters retry``) revives them when it passes.

The run is the platform's DAG run in every other respect -- its gate, trigger
rules, the operating verbs (clear, rerun, mark, cancel), the run page -- with
no definition: its identity is its spec (stored on the run, so its page draws
the graph that ran), its partition (``jorb_dag.asset_partition``), its trigger
and, for automation and backfills, a run key unique per decision or per
backfill partition (``jorb_dag.run_key``), so N schedulers or a resumed
backfill start it once. A time-window partition's run is FOR its window:
``interval_start`` / ``interval_end`` the window, ``logical_at`` its end.

The worker side (:func:`prepare_asset_attempt`): a node's job has its asset
(``jorb.asset_key``, ``jorb.asset_partition``). Before its task runs the
worker reads what it materializes or checks -- for a materializer, the
upstream partitions it reads and their latest versions (an
:class:`~hyperdjango.jobs.assets.AssetContext`); for a check, the
materialization it judges -- and its success is recorded by ONE statement that
finishes the job and writes the materialization (with the inputs it read) or
the check's answer: exactly once, in the transaction that finishes it. A job
declaring ``outlets`` records a materialization of each outlet asset the same
way. A materializer declaring upstream VALUES (``@asset(ins=...)``) is handed
each upstream's latest materialization's value for the partition it reads
(read back from its store), refused by name when there is none or when a
BLOCKING check of that materialization failed or has not answered (the
materialization automation would not read either: :func:`latest_value`); its own
answer's value is its job's result and its materialization's, with the
materialization each input value came from recorded as that input's lineage.

Asset backfills (:func:`create_asset_backfill`) are ``jorb_backfill`` rows of
target ``asset``: a selection and the list of asset partitions to walk,
topped up by the scheduler's pass like a DAG's (at most ``max_active_runs``
live, resumed from the row after a restart), one run per partition keyed by
``backfill:<id>:<partition>`` -- and with ``missing_only`` / ``stale_only``,
only the partitions that have never been materialized / are stale.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from hyperdjango.database import Database, jsonb_param
from hyperdjango.logging import logger
from hyperdjango.tenancy import TenantRef
from hyperdjango.tenantref import InheritTenant
from hyperdjango.types import JSONValue

from . import lifecycle
from .asset_partitions import (
    PartitionKeyRefused,
    PartitionsDefinition,
    TimeWindowPartitions,
)
from .asset_store import (
    AssetGraph,
    AssetNotDeclared,
    AssetRow,
    check_asset_partition,
    latest_of_any,
    latest_version,
    latest_versions,
    load_asset,
    load_graph,
    mapped_upstream,
    partition_space,
    partition_staleness,
)
from .assets import (
    AssetContext,
    AssetInput,
    CheckContext,
    CheckedMaterialization,
    CheckResult,
    MaterializeResult,
    check_asset_key,
)
from .client import JobClient
from .dags import (
    RELEASE_DAG_SQL,
    DagRunCreated,
    DagSpec,
    NodeSpec,
    RunContext,
    RunJob,
    asset_binding_of,
    typed_binding,
    write_run_edges,
    write_run_jobs,
)
from .db import (
    USABLE_CHECK_STATUSES,
    AssetCheckStatus,
    AssetEventKind,
    BackfillState,
    CheckSeverity,
    DagRunTrigger,
    JobState,
)
from .metrics import ASSET_CHECKS, ASSET_EVENTS, DAG_RUNS_CREATED
from .stored_results import StoredResultRefused, resolve_stored

#: The most asset partitions one backfill walks.
MAX_BACKFILL_PARTITIONS: Final = 100_000

#: The most partitions one backfill top-up passes over in one transaction (a
#: missing_only backfill over a long, already-materialized range advances in
#: bounded steps).
PARTITIONS_PER_PASS: Final = 1000


class MaterializationRefused(ValueError):
    """A selection that cannot be materialized together, named: an external
    asset, assets partitioned differently, a partition that is none of theirs."""


class AssetAttemptRefused(ValueError):
    """A materializer or check job that cannot run as recorded: its asset is
    gone, its partition no longer exists, its check has no materialization to
    judge, an outlet is not declared. Dead-letters the job before its task
    runs, by name."""


class AssetValueRefused(AssetAttemptRefused):
    """An asset's value that cannot be handed to the job asking for it (a
    materializer's ``ins=``, a DAG node's asset binding), named: no
    materialization, its latest one's blocking check failed or has not
    answered, it carries no value, its stored value cannot be read back, a
    partition the run names none of. Dead-letters the job before its task
    runs."""


# =============================================================================
# Building a materialization run
# =============================================================================

CHECKS_OF_SQL: Final = """
    SELECT asset_key, name, blocking, job_name FROM jorb_asset_check
     WHERE asset_key = ANY($1::text[])
     ORDER BY asset_key, name
"""

INSERT_ASSET_RUN_SQL: Final = """
    INSERT INTO jorb_dag (
        name, state, started_at, logical_at, interval_start, interval_end,
        params, trigger, backfill_id, spec, spec_hash, asset_partition, run_key
    ) VALUES ($1, 'running', now(), $2, $3, $4, '{}', $5, $6, $7, $8, $9, $10)
    ON CONFLICT (run_key) WHERE run_key IS NOT NULL DO NOTHING
    RETURNING id
"""

EXISTING_KEYED_RUN_SQL: Final = "SELECT id FROM jorb_dag WHERE run_key = $1"

#: The asset each node of a materialization run materializes or checks, and
#: its partition: set on the rows the run's enqueue wrote ($1 ids, $2 keys,
#: $3 the partition), so the enqueue every job shares never carries them.
SET_NODE_ASSETS_SQL: Final = """
    UPDATE jorb j
       SET asset_key = node.asset_key, asset_partition = $3, updated_at = now()
      FROM UNNEST($1::bigint[], $2::text[]) AS node(id, asset_key)
     WHERE j.id = node.id
"""

#: The longest run name kept: jorb_dag.name is a label.
_RUN_NAME_MAX: Final = 255


@dataclass(frozen=True, slots=True)
class Selection:
    """A selection checked to materialize together: its assets in dependency
    order, their one partitions definition (None: unpartitioned)."""

    assets: tuple[AssetRow, ...]
    partitions: PartitionsDefinition | None


def check_selection(graph: AssetGraph, keys: Sequence[str]) -> Selection:
    """``keys`` as a selection that materializes together, or
    :class:`MaterializationRefused` / :class:`AssetNotDeclared` naming why:
    an empty one, an undeclared or external asset, two partitioned
    differently."""
    unique = list(dict.fromkeys(check_asset_key(key) for key in keys))
    if not unique:
        raise MaterializationRefused("name at least one asset to materialize")
    for key in unique:
        if key not in graph.assets:
            raise AssetNotDeclared(key)
        if graph.assets[key].external:
            raise MaterializationRefused(
                f"asset {key!r} is external: it is produced elsewhere (observe it, or "
                "record it from a job declaring it as an outlet)"
            )
    rows = [graph.assets[key] for key in graph.topological(unique)]
    first = rows[0].partitions
    for row in rows[1:]:
        if row.partitions != first:
            raise MaterializationRefused(
                f"assets {rows[0].key!r} and {row.key!r} are partitioned differently "
                "and cannot be materialized in one run: materialize each selection of "
                "one partitions definition on its own"
            )
    return Selection(tuple(rows), first)


async def run_spec(db: Database, graph: AssetGraph, selection: Selection) -> DagSpec:
    """The graph of a materialization run of ``selection`` (see the module
    docstring)."""
    keys = [row.key for row in selection.assets]
    checks = await db.query(CHECKS_OF_SQL, keys)
    by_asset: dict[str, list[Mapping[str, Any]]] = {key: [] for key in keys}
    for check in checks:
        by_asset[check["asset_key"]].append(check)
    nodes: list[NodeSpec] = []
    edges: list[tuple[str, str]] = []
    for row in selection.assets:
        assert row.job_name is not None  # check_selection refused the external
        nodes.append(
            NodeSpec(
                row.key, row.job_name, frozendict(), frozendict({"queue": row.queue})
            )
        )
        for check in by_asset[row.key]:
            name = f"{row.key}:{check['name']}"
            nodes.append(
                NodeSpec(
                    name,
                    check["job_name"],
                    frozendict(),
                    frozendict({"queue": row.queue}),
                )
            )
            edges.append((row.key, name))
    selected = set(keys)
    for row in selection.assets:
        for edge in graph.upstream_of(row.key):
            if edge.upstream not in selected:
                continue
            edges.append((edge.upstream, row.key))
            edges.extend(
                (f"{edge.upstream}:{check['name']}", row.key)
                for check in by_asset[edge.upstream]
                if check["blocking"]
            )
    spec = DagSpec(tuple(nodes), tuple(sorted(set(edges))))
    spec.check()
    return spec


def _run_name(keys: Sequence[str]) -> str:
    label = f"asset:{keys[0]}" if len(keys) == 1 else "assets:" + "+".join(keys)
    return label[:_RUN_NAME_MAX]


async def materialize_assets(
    client: JobClient,
    keys: Sequence[str],
    *,
    partition: str | None = None,
    trigger: DagRunTrigger = DagRunTrigger.MANUAL,
    run_key: str | None = None,
    backfill_id: int | None = None,
    tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
    graph: AssetGraph | None = None,
) -> DagRunCreated:
    """Start ONE run materializing the assets ``keys`` (and their checks) for
    ``partition`` (required for a partitioned selection, refused for an
    unpartitioned one) -- or, with ``run_key``, answer the run that key
    already started. ONE transaction on the client's Database (a savepoint
    of the caller's): the run, its jobs (each on its asset's queue, in
    ``tenant``), its edges and its gate opened."""
    database = client.db
    graph = graph if graph is not None else await load_graph(database)
    selection = check_selection(graph, keys)
    now: datetime = await database.query_val("SELECT now()")
    await check_asset_partition(database, selection.assets[0], partition, now)
    spec = await run_spec(database, graph, selection)
    window = (
        None
        if selection.partitions is None or partition is None
        else selection.partitions.window_of(partition)
    )
    start, end = (now, now) if window is None else (window.start, window.end)
    async with database.transaction():
        dag_id = await database.query_val(
            INSERT_ASSET_RUN_SQL,
            _run_name([row.key for row in selection.assets]),
            end,
            start,
            end,
            trigger.value,
            backfill_id,
            spec.to_json(),
            spec.digest(),
            partition,
            run_key,
        )
        if dag_id is None:
            existing: int = await database.query_val(EXISTING_KEYED_RUN_SQL, run_key)
            return DagRunCreated(int(existing), False)
        extra: dict[str, Any] = {}
        if tenant is not InheritTenant.INHERIT:
            extra["tenant"] = tenant
        job_ids = await write_run_jobs(
            client,
            database,
            int(dag_id),
            [
                RunJob(node.job_name, node.kwargs, {**node.options, **extra}, node.name)
                for node in spec.nodes
            ],
        )
        by_name = dict(zip((node.name for node in spec.nodes), job_ids, strict=True))
        await database.execute(
            SET_NODE_ASSETS_SQL,
            job_ids,
            [node.name.split(":", 1)[0] for node in spec.nodes],
            partition,
        )
        await write_run_edges(
            database,
            [
                (by_name[downstream], by_name[upstream])
                for upstream, downstream in spec.edges
            ],
        )
        await database.query_val(RELEASE_DAG_SQL, dag_id)
    DAG_RUNS_CREATED.inc_tuple((trigger.value,))
    logger.info(
        "materialization run {run} of {keys}{partition} ({trigger})",
        run=dag_id,
        keys=[row.key for row in selection.assets],
        partition="" if partition is None else f" partition {partition}",
        trigger=trigger.value,
    )
    return DagRunCreated(int(dag_id), True)


# =============================================================================
# The worker side: what a materializer or check reads, and its finish
# =============================================================================

_GUARD: Final = lifecycle.IN_FLIGHT_ROW_GUARD_SQL

#: A materializer's success and its materialization, ONE statement: the job
#: finished (epoch-fenced like STMTS["finished"]) with the asset's value as
#: its result, the event written with the same value and the versions it read
#: (each with the materialization its value came from, when it took one), and
#: a stored value's row held by the event so it outlives the job. The event is
#: 'pending' while its asset has a blocking check to answer. ($1 id, $2 the
#: value -- inline, or the stored pointer; NULL for none -- $3 asset, $4
#: partition, $5 data version, $6 code version, $7 metadata, $8..$12 the
#: inputs, $13 their value events, $14 the stored value's row, $15 epoch)
MATERIALIZED_SQL: Final = f"""
    WITH done AS (
        UPDATE jorb
           SET state = 'finished',
               result = $2,
               run_epoch = run_epoch + 1,
               finished_at = now(),
               timeout_at = NULL,
               updated_at = now()
         WHERE id = $1
           AND {_GUARD}
           AND run_epoch = $15
     RETURNING id, dag_id, cancel_requested
    ), event AS (
        INSERT INTO jorb_asset_event (
            asset_key, asset_partition, kind, job_id, dag_run_id, data_version,
            code_version, metadata, value, check_status)
        SELECT $3, $4, 'materialization', done.id, done.dag_id, $5, $6, $7, $2,
               CASE WHEN EXISTS (SELECT 1 FROM jorb_asset_check c
                                  WHERE c.asset_key = $3 AND c.blocking)
                    THEN 'pending' ELSE 'none' END
          FROM done
     RETURNING id
    ), inputs AS (
        INSERT INTO jorb_asset_event_input (
            event_id, seq, upstream_key, upstream_partition, all_partitions,
            upstream_event_id, upstream_data_version, value_event_id)
        SELECT event.id, i.n::integer, i.upstream_key, i.upstream_partition,
               i.all_partitions, i.upstream_event_id, i.upstream_data_version,
               i.value_event_id
          FROM event,
               UNNEST($8::text[], $9::text[], $10::boolean[], $11::bigint[],
                      $12::text[], $13::bigint[])
               WITH ORDINALITY AS i(upstream_key, upstream_partition,
                                    all_partitions, upstream_event_id,
                                    upstream_data_version, value_event_id, n)
    ), held AS (
        UPDATE jorb_stored_result s
           SET asset_event_id = event.id, updated_at = now()
          FROM event
         WHERE s.id = $14::bigint
    )
    SELECT done.id, done.cancel_requested FROM done
"""

#: A check's answer, ONE statement: the job finished -- or, for a blocking
#: check that failed, dead-lettered -- and its answer recorded on the
#: materialization it judged (jorb_record_check_result, which brings the
#: event's check status along). ($1 id, $2 result, $3 state, $4 error, $5
#: event, $6 check, $7 passed, $8 severity, $9 blocking, $10 description, $11
#: metadata, $12 epoch)
CHECKED_SQL: Final = f"""
    WITH done AS (
        UPDATE jorb
           SET state = $3::text,
               result = CASE WHEN $3::text = 'finished' THEN $2::jsonb END,
               error_message = CASE WHEN $3::text = 'dead_lettered' THEN $4::text END,
               error_count = error_count
                   + CASE WHEN $3::text = 'dead_lettered' THEN 1 ELSE 0 END,
               run_epoch = run_epoch + 1,
               finished_at = now(),
               timeout_at = NULL,
               updated_at = now()
         WHERE id = $1
           AND {_GUARD}
           AND run_epoch = $12
     RETURNING id, cancel_requested
    )
    SELECT done.id, done.cancel_requested,
           jorb_record_check_result($5, $6, done.id, $7, $8, $9, $10, $11)
               AS check_status
      FROM done
"""

#: A job declaring outlets: its success and a materialization of each outlet
#: asset, ONE statement. ($1 id, $2 result, $3 the outlet keys, $4 epoch)
OUTLETS_SQL: Final = f"""
    WITH done AS (
        UPDATE jorb
           SET state = 'finished',
               result = $2,
               run_epoch = run_epoch + 1,
               finished_at = now(),
               timeout_at = NULL,
               updated_at = now()
         WHERE id = $1
           AND {_GUARD}
           AND run_epoch = $4
     RETURNING id, dag_id, cancel_requested
    ), events AS (
        INSERT INTO jorb_asset_event (
            asset_key, asset_partition, kind, job_id, dag_run_id, check_status)
        SELECT k.key, NULL, 'materialization', done.id, done.dag_id, 'none'
          FROM done, UNNEST($3::text[]) AS k(key)
    )
    SELECT done.id, done.cancel_requested FROM done
"""

DECLARED_KEYS_SQL: Final = "SELECT key FROM jorb_asset WHERE key = ANY($1::text[])"

#: The materialization a check node judges: its run's of the asset (the
#: newest, if the asset node was cleared and ran again).
RUN_MATERIALIZATION_SQL: Final = """
    SELECT id, data_version, metadata FROM jorb_asset_event
     WHERE dag_run_id = $1 AND asset_key = $2 AND kind = 'materialization'
     ORDER BY id DESC LIMIT 1
"""

#: ...else the newest materialization of the (asset, partition).
LATEST_MATERIALIZATION_SQL: Final = """
    SELECT e.id, e.data_version, e.metadata
      FROM jorb_asset_latest l
      JOIN jorb_asset_event e ON e.id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition = $2
    UNION ALL
    SELECT e.id, e.data_version, e.metadata
      FROM jorb_asset_latest l
      JOIN jorb_asset_event e ON e.id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition IS NULL AND $2::text IS NULL
"""

CHECK_ROW_SQL: Final = (
    "SELECT blocking FROM jorb_asset_check WHERE asset_key = $1 AND name = $2"
)

#: The newest materialization of an (asset, partition), its value and where
#: it stands with its blocking checks -- what a downstream taking its value
#: (an asset's ins=, a DAG node's asset binding) receives, when its checks
#: let it. ($1 asset, $2 partition)
LATEST_VALUE_SQL: Final = """
    SELECT e.id, e.value, e.check_status
      FROM jorb_asset_latest l
      JOIN jorb_asset_event e ON e.id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition = $2
    UNION ALL
    SELECT e.id, e.value, e.check_status
      FROM jorb_asset_latest l
      JOIN jorb_asset_event e ON e.id = l.last_materialization_id
     WHERE l.asset_key = $1 AND l.asset_partition IS NULL AND $2::text IS NULL
"""


class BlockingCheckFailed(Exception):
    """A blocking asset check failed: its node is dead-lettered, holding its
    asset's downstream (the on_failure hook is handed this)."""


@dataclass(frozen=True, slots=True)
class AssetFinish:
    """How an asset attempt's success is recorded: the outcome it writes
    (``finished``, or ``dead_lettered`` for a failed blocking check), the
    statement and its arguments (the epoch last), and what the job's hooks
    are handed."""

    outcome: JobState
    sql: str
    args: tuple[object, ...]
    hook_value: object
    failure: BlockingCheckFailed | None = None


@dataclass(frozen=True, slots=True)
class AssetValue:
    """An upstream VALUE a materializer receives (``@asset(ins=...)``): the
    parameter it is handed to, the upstream asset and partition, the
    materialization it came from (its lineage) and the value, read back from
    its store."""

    param: str
    upstream_key: str
    upstream_partition: str | None
    event_id: int
    value: JSONValue


@dataclass(frozen=True, slots=True)
class AssetAttempt:
    """A claimed materializer, check or outlet job's asset facts (see the
    module docstring): what it reads, and how its success is recorded."""

    context: AssetContext | CheckContext | None
    outlets: tuple[str, ...] = ()
    #: A check's: whether it is blocking.
    blocking: bool = False
    #: A materializer's upstream values (``ins=``), by its parameters.
    values: tuple[AssetValue, ...] = ()

    def value_of(self, result: object) -> JSONValue:
        """The value a materializer's answer ``result`` keeps as its job's
        result and on its materialization (None: none -- and for a check);
        ValueError naming why the answer is no materializer's (refused once:
        a re-run would answer the same)."""
        context = self.context
        if not isinstance(context, AssetContext):
            return None
        if result is None:
            return None
        if not isinstance(result, MaterializeResult):
            raise ValueError(
                f"materializer of asset {context.asset_key!r} answers a "
                f"MaterializeResult (or None), got {type(result).__name__}: its "
                "value is MaterializeResult(value=...)"
            )
        return result.value

    def finish(
        self,
        result: object,
        stored: object,
        stored_id: int | None,
        job_id: int,
        epoch: int,
    ) -> AssetFinish:
        """The statement recording ``result``, the task's answer (``stored``:
        a materializer's value, or an outlet job's answer, as its row keeps it
        -- inline, or the pointer to stored result ``stored_id``); ValueError
        naming why the answer is no answer of this job's (refused once: a
        re-run would answer the same)."""
        context = self.context
        if isinstance(context, AssetContext):
            if result is None:
                result = MaterializeResult()
            if not isinstance(result, MaterializeResult):
                raise ValueError(
                    f"materializer of asset {context.asset_key!r} answers a "
                    f"MaterializeResult (or None), got {type(result).__name__}"
                )
            inputs = context.inputs
            return AssetFinish(
                JobState.FINISHED,
                MATERIALIZED_SQL,
                (
                    job_id,
                    stored,
                    context.asset_key,
                    context.asset_partition,
                    result.data_version,
                    context.code_version,
                    jsonb_param(dict(result.metadata)),
                    [i.upstream_key for i in inputs],
                    [i.upstream_partition for i in inputs],
                    [i.all_partitions for i in inputs],
                    [i.event_id for i in inputs],
                    [i.data_version for i in inputs],
                    [i.value_event_id for i in inputs],
                    stored_id,
                    epoch,
                ),
                result,
            )
        if isinstance(context, CheckContext):
            if not isinstance(result, CheckResult):
                raise ValueError(
                    f"check {context.check_name!r} of asset {context.asset_key!r} "
                    f"answers a CheckResult, got {type(result).__name__}"
                )
            held = self.blocking and not result.passed
            error = (
                f"blocking check {context.check_name!r} of asset "
                f"{context.asset_key!r} failed"
                + ("" if result.description is None else f": {result.description}")
            )
            stored = {
                "passed": result.passed,
                "severity": CheckSeverity(result.severity).value,
                "description": result.description,
                "metadata": dict(result.metadata),
            }
            return AssetFinish(
                JobState.DEAD_LETTERED if held else JobState.FINISHED,
                CHECKED_SQL,
                (
                    job_id,
                    jsonb_param(stored),
                    (JobState.DEAD_LETTERED if held else JobState.FINISHED).value,
                    error if held else None,
                    context.materialization.event_id,
                    context.check_name,
                    result.passed,
                    CheckSeverity(result.severity).value,
                    self.blocking,
                    result.description,
                    jsonb_param(dict(result.metadata)),
                    epoch,
                ),
                result,
                BlockingCheckFailed(error) if held else None,
            )
        return AssetFinish(
            JobState.FINISHED,
            OUTLETS_SQL,
            (job_id, stored, list(self.outlets), epoch),
            result,
        )

    def recorded(self, finish: AssetFinish) -> None:
        """Count what ``finish`` recorded, once it is written."""
        if isinstance(self.context, AssetContext):
            ASSET_EVENTS.inc_tuple((AssetEventKind.MATERIALIZATION.value,))
        elif isinstance(self.context, CheckContext):
            result = finish.hook_value
            assert isinstance(result, CheckResult)
            outcome = (
                "passed"
                if result.passed
                else ("blocked" if self.blocking else "failed")
            )
            ASSET_CHECKS.inc_tuple((outcome,))
        else:
            for _ in self.outlets:
                ASSET_EVENTS.inc_tuple((AssetEventKind.MATERIALIZATION.value,))


async def _inputs(
    db: Database,
    graph: AssetGraph,
    asset: AssetRow,
    partition: str | None,
    now: datetime,
) -> tuple[dict[str, tuple[str, ...]], tuple[AssetInput, ...]]:
    """What ``partition`` of ``asset`` reads: each upstream's partitions, and
    the latest version of each one (what the materialization records)."""
    reads = await mapped_upstream(db, graph, asset, partition, now)
    upstream_partitions: dict[str, tuple[str, ...]] = {}
    inputs: list[AssetInput] = []
    for key, mapped in reads.items():
        upstream_partitions[key] = mapped.keys
        if mapped.all_partitions:
            latest = await latest_of_any(db, key)
            inputs.append(
                AssetInput(
                    key,
                    None,
                    True,
                    None if latest is None else latest.event_id,
                    None if latest is None else latest.data_version,
                )
            )
        elif not mapped.keys:
            if graph.assets[key].partitions is not None:
                continue  # a window before the upstream's first: nothing read
            latest = await latest_version(db, key, None)
            inputs.append(
                AssetInput(
                    key,
                    None,
                    False,
                    None if latest is None else latest.event_id,
                    None if latest is None else latest.data_version,
                )
            )
        else:
            versions = await latest_versions(db, key, mapped.keys)
            for upstream_key in mapped.keys:
                found = versions.get(upstream_key)
                inputs.append(
                    AssetInput(
                        key,
                        upstream_key,
                        False,
                        None if found is None else found.event_id,
                        None if found is None else found.data_version,
                    )
                )
    return upstream_partitions, tuple(inputs)


@dataclass(frozen=True, slots=True)
class MaterializedValue:
    """An asset partition's latest materialization's value, read back from
    its store, and the materialization (event) it came from."""

    event_id: int
    value: JSONValue


async def latest_value(
    db: Database, key: str, partition: str | None, wanted_by: str
) -> MaterializedValue:
    """The value of asset ``key``'s latest materialization of ``partition``
    (None: unpartitioned), read back from its store -- the one resolution a
    materializer's ``ins=`` and a DAG node's asset binding both use.
    :class:`AssetValueRefused`, opening with ``wanted_by`` (who asks for
    it), when there is no materialization, when its blocking checks failed
    or have not answered (:data:`~hyperdjango.jobs.db.USABLE_CHECK_STATUSES`:
    the materialization automation would not read either), when it carries
    no value, or when its stored value cannot be read back."""
    where = "" if partition is None else f" partition {partition!r}"
    row = await db.query_one(LATEST_VALUE_SQL, key, partition)
    if row is None:
        raise AssetValueRefused(
            f"{wanted_by}, and {key!r}{where} has no materialization: "
            "materialize it first"
        )
    event_id = int(row["id"])
    status = AssetCheckStatus(row["check_status"])
    if status not in USABLE_CHECK_STATUSES:
        raise AssetValueRefused(
            f"{wanted_by}, and the latest materialization of {key!r}{where} "
            f"(event {event_id}) "
            + (
                "failed a blocking check: its value is held until a re-run of "
                "the check passes (hyper jobs dead-letters retry) or a new "
                "materialization passes its checks"
                if status is AssetCheckStatus.FAILED
                else "has blocking checks that have not answered: its value is "
                "handed on once they pass"
            )
        )
    if row["value"] is None:
        raise AssetValueRefused(
            f"{wanted_by}, and the latest materialization of {key!r}{where} "
            f"(event {event_id}) carries no value: its materializer answers "
            "MaterializeResult(value=...)"
        )
    try:
        value = await resolve_stored(db, row["value"])
    except StoredResultRefused as refused:
        raise AssetValueRefused(
            f"{wanted_by}, and the value of its materialization {event_id} was "
            f"refused: {refused}"
        ) from refused
    return MaterializedValue(event_id, value)


async def _values(
    db: Database,
    key: str,
    ins: Mapping[str, str],
    upstream_partitions: Mapping[str, tuple[str, ...]],
    inputs: tuple[AssetInput, ...],
) -> tuple[tuple[AssetValue, ...], tuple[AssetInput, ...]]:
    """The upstream values asset ``key``'s materializer takes (``ins``:
    parameter -> upstream), each its upstream's latest materialization for
    the ONE partition it reads, read back from its store -- and ``inputs``
    with each such materialization recorded as its input's lineage.
    :class:`AssetAttemptRefused` names an upstream it does not depend on and
    a read of several partitions or of none; :func:`latest_value` the rest
    (no materialization, a blocking check failed or pending, no value, a
    stored value that cannot be read back)."""
    values: list[AssetValue] = []
    lineage: dict[tuple[str, str | None], int] = {}
    for param, upstream in ins.items():
        if upstream not in upstream_partitions:
            raise AssetAttemptRefused(
                f"asset {key!r} takes {upstream!r}'s value ({param}=), and the "
                f"asset graph has no dependency of {key!r} on it: sync the "
                "declaration (the queue declaring it starts)"
            )
        read = [i for i in inputs if i.upstream_key == upstream]
        if len(read) != 1 or read[0].all_partitions:
            raise AssetAttemptRefused(
                f"asset {key!r} takes {upstream!r}'s value ({param}=), and this "
                f"partition reads {'no' if not read else 'several'} partitions of "
                f"it: a value is one materialization's"
            )
        partition = read[0].upstream_partition
        found = await latest_value(
            db,
            upstream,
            partition,
            f"asset {key!r} takes {upstream!r}'s value ({param}=)",
        )
        values.append(
            AssetValue(param, upstream, partition, found.event_id, found.value)
        )
        lineage[(upstream, partition)] = found.event_id
    traced = tuple(
        replace(i, value_event_id=lineage.get((i.upstream_key, i.upstream_partition)))
        if not i.all_partitions
        else i
        for i in inputs
    )
    return tuple(values), traced


def run_partition(asset: AssetRow, context: RunContext, wanted_by: str) -> str | None:
    """The partition of ``asset`` a DAG run's job reads: None for an
    unpartitioned asset; for a time-partitioned one, the newest window that
    has ended at the run's logical instant (a materialization run's own
    logical instant is its window's end, so it names that window; a run for
    02:00 names the day that ended at midnight). :class:`AssetValueRefused`,
    opening with ``wanted_by``, for a run with no logical instant (an
    anonymous ``DAGBuilder`` run), an instant before the first window ended,
    and partitions an instant names none of (static, dynamic, multi)."""
    definition = asset.partitions
    if definition is None:
        return None
    if not isinstance(definition, TimeWindowPartitions):
        raise AssetValueRefused(
            f"{wanted_by}, and {asset.key!r} is partitioned {definition.label()}: "
            "a run's logical instant names a time window, none of those partitions"
        )
    if context.logical_at is None:
        raise AssetValueRefused(
            f"{wanted_by}, and {asset.key!r} is partitioned {definition.label()}: "
            "this run has no logical instant to name a window by (an anonymous "
            "DAGBuilder run) -- trigger a declared DAG for an instant"
        )
    ended = definition.count_at(context.logical_at)
    if ended == 0:
        raise AssetValueRefused(
            f"{wanted_by}, and no window of {asset.key!r} ({definition.label()}) "
            f"has ended at the run's logical instant "
            f"{context.logical_at.isoformat()}"
        )
    return definition.key_of(ended - 1)


@dataclass(frozen=True, slots=True)
class BoundAssetValue:
    """One asset value bound to a DAG node's parameter
    (``asset_value(...)``): the parameter, the asset and partition read, the
    materialization it came from (its lineage, recorded by
    :func:`record_node_asset_values`) and the value, typed by the
    parameter's annotation."""

    param: str
    asset_key: str
    asset_partition: str | None
    event_id: int
    value: object


#: A DAG node's asset value bindings, recorded as its value lineage
#: (``jorb_node_asset_value``) while its attempt still holds the job (the
#: epoch fence: a superseded attempt records nothing); an attempt's binding
#: of a parameter replaces the previous attempt's. ($1 job, $2 epoch,
#: $3 params, $4 asset keys, $5 partitions, $6 events)
RECORD_NODE_ASSET_VALUES_SQL: Final = """
    INSERT INTO jorb_node_asset_value (job_id, param, asset_key, asset_partition,
                                       event_id)
    SELECT j.id, v.param, v.asset_key, v.asset_partition, v.event_id
      FROM jorb j,
           UNNEST($3::text[], $4::text[], $5::text[], $6::bigint[])
               AS v(param, asset_key, asset_partition, event_id)
     WHERE j.id = $1 AND j.run_epoch = $2
    ON CONFLICT (job_id, param) DO UPDATE
       SET asset_key = EXCLUDED.asset_key,
           asset_partition = EXCLUDED.asset_partition,
           event_id = EXCLUDED.event_id,
           updated_at = now()
"""


async def record_node_asset_values(
    db: Database, job_id: int, epoch: int, bound: Sequence[BoundAssetValue]
) -> None:
    """Record which materialization each of job ``job_id``'s asset value
    bindings came from (``jorb_node_asset_value``, one statement), fenced by
    the attempt's ``epoch``: what the run page and ``GET /api/dag-runs/{id}``
    show as the node's value lineage."""
    if not bound:
        return
    await db.execute(
        RECORD_NODE_ASSET_VALUES_SQL,
        job_id,
        epoch,
        [b.param for b in bound],
        [b.asset_key for b in bound],
        [b.asset_partition for b in bound],
        [b.event_id for b in bound],
    )


async def bind_asset_values(
    db: Database,
    target: Callable[..., object],
    kwargs: Mapping[str, JSONValue],
    context: RunContext | None,
) -> tuple[BoundAssetValue, ...]:
    """The asset value bindings (``{"$asset": key}``, ``asset_value(...)``)
    among a DAG node's stored ``kwargs``, each resolved: the asset's latest
    materialization's value for the run's partition (:func:`run_partition`)
    by :func:`latest_value` -- the resolution an asset's ``ins=`` uses, its
    blocking checks gating it -- typed by ``target``'s annotation for the
    parameter (``typed_binding``), with the materialization it came from.
    Only the bound parameters. :class:`AssetValueRefused` names an asset that
    is not declared, a run that names no partition of it and everything
    ``latest_value`` refuses; ``BindingRefused`` a value the annotation does
    not take."""
    resolved: list[BoundAssetValue] = []
    for param, value in kwargs.items():
        key = asset_binding_of(value)
        if key is None:
            continue
        node = "a job" if context is None else f"node {context.node!r}"
        wanted_by = f"{node} takes {key!r}'s value ({param}=)"
        if context is None or context.dag_run_id is None:
            raise AssetValueRefused(
                f"{wanted_by}, and only a DAG run's node is handed an asset's value"
            )
        try:
            asset = await load_asset(db, key)
        except AssetNotDeclared as missing:
            raise AssetValueRefused(f"{wanted_by}, and {missing}") from missing
        partition = run_partition(asset, context, wanted_by)
        found = await latest_value(db, key, partition, wanted_by)
        resolved.append(
            BoundAssetValue(
                param=param,
                asset_key=key,
                asset_partition=partition,
                event_id=found.event_id,
                value=typed_binding(
                    target,
                    param,
                    found.value,
                    f"asset {key!r}'s value (materialization {found.event_id})",
                ),
            )
        )
    return tuple(resolved)


async def prepare_asset_attempt(
    db: Database,
    job: Mapping[str, Any],
    *,
    check_name: str | None,
    outlets: Sequence[str],
    run: RunContext | None,
    ins: Mapping[str, str] | None = None,
) -> AssetAttempt:
    """The asset facts of claimed job ``job`` (see the module docstring):
    a materializer's :class:`AssetContext` and the upstream values its class
    takes (``ins``, :func:`_values`), a check's :class:`CheckContext`
    (``check_name`` its class's), or an outlet job's outlets checked
    declared. :class:`AssetAttemptRefused` names what makes it unable to
    run."""
    key: str | None = job["asset_key"]
    if key is None:
        if outlets:
            declared = {
                row["key"] for row in await db.query(DECLARED_KEYS_SQL, list(outlets))
            }
            missing = [k for k in outlets if k not in declared]
            if missing:
                raise AssetAttemptRefused(
                    f"outlets {missing} are not declared assets (declare each with "
                    "@asset or external_asset on a started queue)"
                )
            return AssetAttempt(None, outlets=tuple(outlets))
        raise AssetAttemptRefused(
            f"job {job['id']} ({job['job_name']}) materializes or checks an asset, "
            "and was not enqueued by a materialization run: materialize the asset "
            "(hyper jobs assets materialize)"
        )
    partition: str | None = job["asset_partition"]
    try:
        asset = await load_asset(db, key)
    except AssetNotDeclared as missing_asset:
        raise AssetAttemptRefused(str(missing_asset)) from missing_asset
    window = None
    if asset.partitions is not None and partition is not None:
        try:
            window = asset.partitions.window_of(partition)
        except PartitionKeyRefused as refused:
            raise AssetAttemptRefused(f"asset {key!r}: {refused}") from refused
    if check_name is not None:
        check = await db.query_one(CHECK_ROW_SQL, key, check_name)
        if check is None:
            raise AssetAttemptRefused(
                f"check {check_name!r} of asset {key!r} is no longer declared"
            )
        row = None
        if job["dag_id"] is not None:
            row = await db.query_one(RUN_MATERIALIZATION_SQL, job["dag_id"], key)
        if row is None:
            row = await db.query_one(LATEST_MATERIALIZATION_SQL, key, partition)
        if row is None:
            raise AssetAttemptRefused(
                f"check {check_name!r} of asset {key!r} has no materialization of "
                f"{'it' if partition is None else f'partition {partition!r}'} to judge"
            )
        return AssetAttempt(
            CheckContext(
                asset_key=key,
                asset_partition=partition,
                partition_window=window,
                check_name=check_name,
                materialization=CheckedMaterialization(
                    int(row["id"]),
                    row["data_version"],
                    frozendict(row["metadata"] or {}),
                ),
                run=run,
            ),
            blocking=bool(check["blocking"]),
        )
    graph = await load_graph(db)
    now: datetime = await db.query_val("SELECT now()")
    upstream_partitions, inputs = await _inputs(db, graph, asset, partition, now)
    values, inputs = await _values(db, key, ins or {}, upstream_partitions, inputs)
    return AssetAttempt(
        AssetContext(
            asset_key=key,
            asset_partition=partition,
            partition_window=window,
            code_version=asset.code_version,
            run=run,
            upstream_partitions=frozendict(upstream_partitions),
            inputs=inputs,
        ),
        values=values,
    )


# =============================================================================
# Asset backfills
# =============================================================================

INSERT_ASSET_BACKFILL_SQL: Final = """
    INSERT INTO jorb_backfill (
        target, asset_keys, asset_partitions, range_start, range_end,
        max_active_runs, missing_only, stale_only, created_by_id, created_by_via)
    VALUES ('asset', $1, $2, $3, $4, $5, $6, $7, $8, $9)
    RETURNING id
"""

ADVANCE_ASSET_BACKFILL_SQL: Final = """
    UPDATE jorb_backfill
       SET partitions_walked = $2,
           runs_created = runs_created + $3,
           state = $4,
           finished_at = CASE WHEN $4 = 'running' THEN NULL ELSE now() END,
           updated_at = now()
     WHERE id = $1
"""

LIVE_BACKFILL_RUNS_SQL: Final = """
    SELECT count(*) FROM jorb_dag
     WHERE backfill_id = $1 AND state IN ('queued', 'running')
"""

#: Whether a partition of the selection has never been materialized.
MATERIALIZED_KEYS_SQL: Final = """
    SELECT asset_key FROM jorb_asset_latest
     WHERE asset_key = ANY($1::text[]) AND asset_partition = $2
       AND last_materialization_id IS NOT NULL
    UNION ALL
    SELECT asset_key FROM jorb_asset_latest
     WHERE asset_key = ANY($1::text[]) AND asset_partition IS NULL AND $2::text IS NULL
       AND last_materialization_id IS NOT NULL
"""


async def backfill_partitions(
    db: Database,
    selection: Selection,
    *,
    start: datetime | None,
    end: datetime | None,
    partitions: Sequence[str] | None,
    now: datetime,
) -> list[str] | None:
    """The asset partitions a backfill of ``selection`` walks: ``partitions``
    (each checked), or every time window starting in ``[start, end]`` that
    has ended, or -- neither given -- every partition there is; None for an
    unpartitioned selection (one run). Refused by name past
    :data:`MAX_BACKFILL_PARTITIONS`."""
    definition = selection.partitions
    if definition is None:
        if partitions or start is not None or end is not None:
            raise MaterializationRefused(
                "an unpartitioned selection has no partitions to name or range over"
            )
        return None
    space = await partition_space(db, definition, now)
    if partitions is not None:
        if start is not None or end is not None:
            raise MaterializationRefused("give partitions or a range, not both")
        keys = list(dict.fromkeys(partitions))
        for key in keys:
            space.index_of(key)
    elif start is not None or end is not None:
        if not isinstance(definition, TimeWindowPartitions):
            raise MaterializationRefused(
                f"a range backfills time windows; {definition.label()} names its "
                "partitions (give them)"
            )
        if start is None or end is None:
            raise MaterializationRefused("a range has a start and an end")
        if end < start:
            raise MaterializationRefused(
                f"the range ends ({end}) before it starts ({start})"
            )
        keys = []
        for index in range(space.count):
            window = definition.window_at(index)
            if window.start > end:
                break
            if window.start >= start:
                keys.append(definition.key_of(index))
    else:
        keys = space.keys()
    if len(keys) > MAX_BACKFILL_PARTITIONS:
        raise MaterializationRefused(
            f"a backfill walks at most {MAX_BACKFILL_PARTITIONS} partitions, got "
            f"{len(keys)}: split it"
        )
    if not keys:
        raise MaterializationRefused("no partition of the selection falls in it")
    return keys


async def _wanted(
    db: Database,
    keys: Sequence[str],
    partition: str | None,
    *,
    missing_only: bool,
    stale_only: bool,
) -> bool:
    """Whether a backfill materializes ``partition``: always, or -- with
    ``missing_only`` -- when a selected asset has never materialized it, or
    -- with ``stale_only`` -- when one has not or its latest is stale."""
    if not (missing_only or stale_only):
        return True
    materialized = {
        row["asset_key"]
        for row in await db.query(MATERIALIZED_KEYS_SQL, list(keys), partition)
    }
    if any(key not in materialized for key in keys):
        return True
    if missing_only:
        return False
    for key in keys:
        found = await partition_staleness(
            db,
            key,
            partitions=None if partition is None else [partition],
            unpartitioned=partition is None,
            limit=1,
        )
        if any(item.stale for item in found):
            return True
    return False


async def top_up_asset_backfill(
    client: JobClient, row: Mapping[str, Any]
) -> tuple[int, int, BackfillState]:
    """Create asset backfill ``row``'s next runs while fewer than its
    ``max_active_runs`` are live, advancing its cursor (inside the caller's
    transaction, which holds the backfill's row lock); (runs created,
    partitions passed, the state it left)."""
    database = client.db
    backfill_id = int(row["id"])
    keys: list[str] = list(row["asset_keys"])
    walk: list[str | None] = (
        [None] if row["asset_partitions"] is None else list(row["asset_partitions"])
    )
    live = int(await database.query_val(LIVE_BACKFILL_RUNS_SQL, backfill_id))
    cursor = int(row["partitions_walked"])
    passed = created = 0
    graph = await load_graph(database)
    while (
        cursor < len(walk)
        and live < row["max_active_runs"]
        and passed < PARTITIONS_PER_PASS
    ):
        partition = walk[cursor]
        if await _wanted(
            database,
            keys,
            partition,
            missing_only=bool(row["missing_only"]),
            stale_only=bool(row["stale_only"]),
        ):
            outcome = await materialize_assets(
                client,
                keys,
                partition=partition,
                trigger=DagRunTrigger.BACKFILL,
                run_key=f"backfill:{backfill_id}:{'' if partition is None else partition}",
                backfill_id=backfill_id,
                tenant=None,
                graph=graph,
            )
            if outcome.created:
                created += 1
                live += 1
        cursor += 1
        passed += 1
    state = (
        BackfillState.FINISHED
        if cursor >= len(walk) and live == 0
        else BackfillState.RUNNING
    )
    await database.execute(
        ADVANCE_ASSET_BACKFILL_SQL, backfill_id, cursor, created, state.value
    )
    if created or state is BackfillState.FINISHED:
        logger.info(
            f"asset backfill {backfill_id}: {created} run(s) created, {passed} "
            f"partition(s) passed, {state.value}"
        )
    return created, passed, state


__all__ = [
    "MAX_BACKFILL_PARTITIONS",
    "AssetAttempt",
    "AssetAttemptRefused",
    "AssetFinish",
    "AssetValue",
    "AssetValueRefused",
    "BlockingCheckFailed",
    "BoundAssetValue",
    "MaterializationRefused",
    "MaterializedValue",
    "Selection",
    "backfill_partitions",
    "bind_asset_values",
    "check_selection",
    "latest_value",
    "materialize_assets",
    "prepare_asset_attempt",
    "record_node_asset_values",
    "run_partition",
    "run_spec",
    "top_up_asset_backfill",
]
