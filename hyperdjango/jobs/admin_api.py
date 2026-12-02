#!/usr/bin/env python3
"""The administrative operations, defined once for every operator surface.

``hyper jobs``, the web admin's REST API and its HTML pages all reach the
platform through this class. That is not tidiness, it is the only way the
surfaces can AGREE: retry, cancel, requeue, pause, set-priority and the
schedule verbs each have a state guard, a validation and a set of side
effects, and a second implementation of any of them is a second set -- so the
CLI would refuse a priority the dashboard accepts, or requeue from a state
the API refuses, and only one of them would be right.

Every method is async, runs on the ``hyperdjango.database.Database`` the API
was built with (the platform's pool: one per process, shared by every
request) and returns plain dicts and lists. No object here holds a
transaction open across calls; a method called inside the caller's own
``db.transaction()`` runs in it.

TWO DEPLOYMENT FACTS ARE HANDED IN AT CONSTRUCTION, because neither is
visible from a connection and both are enforced on every relevant call:
``priority_ceiling`` (what the worker fleet runs with -- a job above it is never
claimed) and ``liveness_grace_seconds`` (when a worker counts as dead --
which has to be the number ``hyper jobs monitor`` sweeps with, since the monitor ACTS
on that judgement while everything here only reports it). Both come from the
deployment configuration (``JobsConfig``: ``JOBS_*`` variables over
jobs.toml; see ``config``). The database is not one of them: it is
the platform's (``DATABASE_URL``), handed in as the ``Database`` itself.

WHAT IS NOT HERE, on purpose: the write verbs whose SQL is shared with the
CLIENT library live in ``db`` (``retry_job``, ``cancel_job``,
``UPDATE_PRIORITY_SQL``, ``update_job_app_version``, ...), because an
application calling ``JobClient.cancel`` and an operator typing ``hyper jobs
jobs cancel`` must do the identical thing. This module wraps those; it does
not restate them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import KW_ONLY, asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Final

from hyperdjango.audit import Actor
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.deadletters import (
    DeadLetterSubsystem,
    ListOrder,
    RetryOutcome,
    count_requeued,
    outcome_of,
    states_of,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal
from hyperdjango.limits import max_limit
from hyperdjango.tenantref import TenantColumns, TenantRef
from hyperdjango.timedeltas import naturaldelta
from hyperdjango.types import JSONValue

from . import db, metrics
from .asset_catalog import (
    AssetDetail,
    AssetEventPage,
    AssetSummary,
    CheckResultView,
    FreshnessMissView,
    Lineage,
    PartitionPage,
    asset_detail,
    asset_event_value,
    asset_events,
    check_results,
    freshness_misses,
    lineage,
    list_assets,
    partition_page,
)
from .asset_runs import materialize_assets
from .asset_store import add_dynamic_partitions, record_observation
from .attempt_logs import DEFAULT_LINES_PER_READ, AttemptLogPage, read_attempt_log
from .backfills import (
    cancel_backfill,
    create_asset_backfill,
    create_backfill,
    list_backfills,
)
from .client import JobClient
from .dags import (
    DAG_CHILD_RUNS_SQL,
    DEFAULT_RUN_JOBS_PAGE,
    DagRun,
    DagRunCreated,
    DagRunDetail,
    DagSpec,
    check_dag_name,
    check_run_limit,
    dag_run,
    get_dag_run,
    list_dag_runs,
)
from .db import DagRunState, JobState
from .enqueue_rules import (
    DEFAULT_PRIORITY,
    DEFAULT_PRIORITY_CEILING,
    TagValue,
    is_declared_job_name,
    validate_priority,
    validate_tags,
)
from .lifecycle import (
    IN_FLIGHT_STATES,
    IN_FLIGHT_STATES_SQL,
    LIVE_STATES_SQL,
    TERMINAL_STATES,
)
from .run_policies import SlaMissRecord, list_sla_misses
from .run_views import MAX_GRAPH_NODES, RunView, gantt_rows, layout_graph
from .schedule_spec import ScheduleSpec
from .stored_results import describe_stored
from .tags import SELECT_JOBS_WITH_TAGS, tags_filter_sql
from .timing import EPOCH_ANCHOR, ScheduleResult, ScheduleTiming
from .views import JobView, job_ordering

# The operator verbs on runs (clear, rerun, mark, cancel) and the deadline
# ledger they re-arm a run timeout on are loaded by the verb that operates.
lazy from . import operating

# Firing a schedule now is the scheduler's own locked firing; the scheduler is
# loaded only by the verb that fires one.
lazy from .registry import registry as job_registry
lazy from .scheduler import Scheduler

#: The newest job a schedule fired (0: none yet).
LATEST_SCHEDULED_JOB_SQL: Final = (
    "SELECT COALESCE(max(id), 0) FROM jorb WHERE schedule_id = $1"
)
#: ...and the newest DAG run a DAG schedule started.
LATEST_SCHEDULED_RUN_SQL: Final = (
    "SELECT COALESCE(max(id), 0) FROM jorb_dag WHERE schedule_id = $1"
)
#: The DAG schedule's run still queued or running.
SCHEDULE_RUN_IN_FLIGHT_SQL: Final = (
    "SELECT max(id) FROM jorb_dag WHERE schedule_id = $1 "
    "AND state IN ('queued', 'running')"
)
#: The schedule's job still to run or running, which a one-at-a-time
#: schedule's firing yields to.
SCHEDULE_IN_FLIGHT_SQL: Final = (
    f"SELECT max(id) FROM jorb WHERE schedule_id = $1 AND state IN ({LIVE_STATES_SQL})"
)


#: Every declared DAG with its node count and its live runs.
DAG_DEFINITIONS_SQL: Final = """
    SELECT d.id, d.name, d.queue, d.description, d.spec, d.spec_hash,
           d.max_active_runs, d.max_active_jobs, d.params_schema,
           d.sla_seconds, d.sla_anchor, d.run_timeout_seconds, d.on_finished,
           d.on_failed, d.on_sla_miss,
           d.created_at, d.updated_at,
           (SELECT count(*) FROM jorb_dag r
             WHERE r.definition_id = d.id AND r.state = 'running') AS runs_running,
           (SELECT count(*) FROM jorb_dag r
             WHERE r.definition_id = d.id AND r.state = 'queued') AS runs_queued
      FROM jorb_dag_definition d
     ORDER BY d.name
"""

#: The graph versions one DAG's runs were built from.
DAG_VERSIONS_SQL: Final = """
    SELECT r.spec_hash, count(*) AS runs,
           min(r.created_at) AS first_run_at, max(r.created_at) AS last_run_at
      FROM jorb_dag r
      JOIN jorb_dag_definition d ON d.id = r.definition_id
     WHERE d.name = $1
     GROUP BY r.spec_hash
     ORDER BY max(r.created_at) DESC
"""

#: One waiting DAG node as its run's gate judges it (jorb_dag_node_verdict).
NODE_VERDICT_SQL: Final = "SELECT * FROM jorb_dag_node_verdict WHERE id = $1"

#: One DAG's newest runs, for its grid. ($1 definition, $2 at most)
DAG_GRID_RUNS_SQL: Final = """
    SELECT id AS dag_id, state, logical_at, trigger
      FROM jorb_dag
     WHERE definition_id = $1
     ORDER BY logical_at DESC, id DESC
     LIMIT $2
"""

#: Each node's state in those runs (a mapped node's own, not its children's).
DAG_GRID_CELLS_SQL: Final = """
    SELECT dag_id, dag_node, state
      FROM jorb
     WHERE dag_id = ANY($1::bigint[]) AND map_index IS NULL AND dag_node IS NOT NULL
"""

#: A run's nodes for its graph (a mapped node's children are not nodes), at
#: most $2 of them. ($1 run)
RUN_NODES_SQL: Final = """
    SELECT id, dag_node, state, upstream_failed
      FROM jorb
     WHERE dag_id = $1 AND map_index IS NULL
     ORDER BY id
     LIMIT $2
"""

#: The edges between a run's nodes (a mapped node's edges to its children
#: are counted on its box instead).
RUN_NODE_EDGES_SQL: Final = """
    SELECT d.job_id, d.depends_on
      FROM jorb j
      JOIN jorb_dependency d ON d.job_id = j.id
      JOIN jorb u ON u.id = d.depends_on
     WHERE j.dag_id = $1 AND j.map_index IS NULL AND u.map_index IS NULL
"""

#: Each mapped node's children: how many finished, of how many.
RUN_MAPPED_COUNTS_SQL: Final = """
    SELECT dag_node, count(*) AS total,
           count(*) FILTER (WHERE state = 'finished') AS finished
      FROM jorb
     WHERE dag_id = $1 AND map_index IS NOT NULL
     GROUP BY dag_node
"""

#: The run's span: its first job's start to its last finish (now, while one
#: is still running).
RUN_SPAN_SQL: Final = """
    SELECT min(started_at) AS span_start,
           max(COALESCE(finished_at, now())) FILTER (WHERE started_at IS NOT NULL)
               AS span_end,
           count(*) FILTER (WHERE map_index IS NULL) AS nodes
      FROM jorb
     WHERE dag_id = $1
"""

#: A run's job ``j``'s asset value bindings (``asset_value(...)``,
#: ``jorb_node_asset_value``) as a JSON list in parameter order -- each
#: ``{param, asset_key, asset_partition, event_id}``: which materialization
#: its argument came from. One primary-key probe per job.
NODE_ASSET_VALUES_COLUMN: Final = """
           COALESCE((SELECT jsonb_agg(jsonb_build_object(
                                'param', v.param, 'asset_key', v.asset_key,
                                'asset_partition', v.asset_partition,
                                'event_id', v.event_id) ORDER BY v.param)
                       FROM jorb_node_asset_value v
                      WHERE v.job_id = j.id), '[]'::jsonb) AS asset_values"""

#: One page of a run's jobs, children included, in id order, each with its
#: asset value bindings. ($1 run, $2 limit, $3 offset)
RUN_JOBS_PAGE_SQL: Final = f"""
    SELECT j.id, j.dag_node, j.map_index, j.state, j.upstream_failed, j.attempts,
           j.started_at, j.finished_at, j.error_message,{NODE_ASSET_VALUES_COLUMN}
      FROM jorb j
     WHERE j.dag_id = $1
     ORDER BY j.id
     LIMIT $2 OFFSET $3
"""


class Unset:
    """Sentinel type for 'argument not provided' where None is meaningful."""


UNSET = Unset()

#: One result row: the platform driver returns rows as plain dicts.
type Row = dict[str, Any]

#: The UNIQUE constraint on ``jorb_schedule.name``: hyperdjango/jobs/models.py Schedule
#: declares the column ``UNIQUE``, and this is the name PostgreSQL gives it.
SCHEDULE_NAME_CONSTRAINT: Final = "jorb_schedule_name_key"


class ScheduleNameTaken(ValueError):
    """A schedule create or rename refused because another schedule already
    has the name. Raised in place of the database's unique violation (chained
    as ``__cause__``), so a surface reports "already exists" without
    recognising a driver error or a constraint name. A ValueError, because
    the argument is what is wrong, as for an invalid cron expression.
    """

    def __init__(self, name: str):
        super().__init__(f"a schedule named {name!r} already exists")
        self.name = name


class ScheduleNotFound(LookupError):
    """No schedule has this name: every schedule verb's answer for one, the
    unified 404 on the web."""

    def __init__(self, name: str):
        super().__init__(f"Schedule {name!r} not found")
        self.name = name


register_exception_status(ScheduleNotFound, 404, safe_detail=True)


@dataclass(frozen=True, slots=True)
class ScheduleDeleted:
    """What a schedule's delete did: the schedule, gone with its history."""

    name: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "deleted": True}


@dataclass(frozen=True, slots=True)
class ScheduleSwitched:
    """What a schedule's enable or disable did: the schedule, whether it
    fires now, and when it fires next."""

    name: str
    enabled: bool
    next_run_at: datetime | None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "next_run_at": None
            if self.next_run_at is None
            else self.next_run_at.isoformat(),
        }


class CircuitNotFound(LookupError):
    """No circuit breaker row for this (queue, job_name): the class has
    never failed there, so there is nothing to reset."""

    def __init__(self, queue: str, job_name: str):
        super().__init__(f"no circuit for {job_name} on queue {queue!r}")
        self.queue = queue
        self.job_name = job_name


register_exception_status(CircuitNotFound, 404, safe_detail=True)


@dataclass(frozen=True, slots=True)
class CircuitReset:
    """What a circuit's reset did: the circuit, closed by hand -- its held
    jobs are claimed on the next claim."""

    queue: str
    job_name: str

    def to_json(self) -> dict[str, JSONValue]:
        return {"queue": self.queue, "job_name": self.job_name, "reset": True}


@dataclass(frozen=True, slots=True)
class QueueControlOutcome:
    """A queue's controls after a pause, a resume or a limits change: its
    ``jorb_queue`` row, which the claim reads live (see
    ``models.QueueControl`` for each column's meaning)."""

    name: str
    paused: bool
    max_active_jobs: int | None
    rate_limit: int | None
    rate_period_seconds: float
    lane_limits: bool
    max_pending_per_owner: int | None
    circuit_failure_threshold: int | None
    circuit_failure_window_seconds: int | None
    circuit_recovery_seconds: float
    circuit_probe_lease_seconds: float
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Row) -> QueueControlOutcome:
        return cls(
            name=row["name"],
            paused=bool(row["paused"]),
            max_active_jobs=row["max_active_jobs"],
            rate_limit=row["rate_limit"],
            rate_period_seconds=float(row["rate_period_seconds"]),
            lane_limits=bool(row["lane_limits"]),
            max_pending_per_owner=row["max_pending_per_owner"],
            circuit_failure_threshold=row["circuit_failure_threshold"],
            circuit_failure_window_seconds=row["circuit_failure_window_seconds"],
            circuit_recovery_seconds=float(row["circuit_recovery_seconds"]),
            circuit_probe_lease_seconds=float(row["circuit_probe_lease_seconds"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "name": self.name,
            "paused": self.paused,
            "max_active_jobs": self.max_active_jobs,
            "rate_limit": self.rate_limit,
            "rate_period_seconds": self.rate_period_seconds,
            "lane_limits": self.lane_limits,
            "max_pending_per_owner": self.max_pending_per_owner,
            "circuit_failure_threshold": self.circuit_failure_threshold,
            "circuit_failure_window_seconds": self.circuit_failure_window_seconds,
            "circuit_recovery_seconds": self.circuit_recovery_seconds,
            "circuit_probe_lease_seconds": self.circuit_probe_lease_seconds,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


def _timing_of(
    cron: str | None,
    timezone: str,
    every_seconds: float | None,
    anchor: datetime | None,
) -> ScheduleTiming:
    """The timing a create or update asks for, validated -- exactly one of a
    cron expression and an interval, refused by name otherwise. An interval
    with no anchor counts from the epoch; an anchor with no interval is
    refused (it would be ignored)."""
    if (cron is None) == (every_seconds is None):
        raise ValueError(
            "a schedule fires on a cron expression or an interval: give exactly "
            "one of cron and every_seconds"
        )
    if every_seconds is None:
        if anchor is not None:
            raise ValueError("anchor= counts an interval's ticks; a cron has none")
        return ScheduleTiming.from_cron(str(cron), timezone)
    return ScheduleTiming.of(
        None, timezone, every_seconds, EPOCH_ANCHOR if anchor is None else anchor
    )


def _checked_tenant(tenant: TenantRef | None) -> TenantRef | None:
    if tenant is not None and not isinstance(tenant, TenantRef):
        raise TypeError(
            f"a schedule's tenant is a TenantRef or None, got {type(tenant).__name__}"
        )
    return tenant


def _is_schedule_name_taken(e: IntegrityError) -> bool:
    """Whether ``e`` is the duplicate on ``jorb_schedule.name`` -- and not
    any other constraint a schedule write can trip."""
    return is_unique_violation(e) and e.constraint_name == SCHEDULE_NAME_CONSTRAINT


#: What `purge_queue` deletes when the caller does not say: work that has not
#: started. The same default `JobClient.purge_queue` has, and for the same
#: reason -- a CLAIMED or RUNNING row belongs to a worker that is executing
#: it right now, and deleting the row does not stop the worker, it strands
#: the run (the completion write then matches zero rows). Reaching those
#: states has to be a decision somebody typed.
PURGE_QUEUE_STATES: Final[tuple[str, ...]] = ("queued", "waiting")

#: How long the oldest CLAIMABLE job has been waiting, per queue. The state
#: counts beside it come from :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL` — this is
#: the one thing the admin view needs that per-state counts cannot express,
#: kept as its own small query so the shared statistics query keeps exactly
#: one meaning for everybody.
#:
#: Measured from run_at over RUNNABLE rows only, matching that query's
#: 'queued' arm: a job deferred to next week is not "old" (it is 'scheduled',
#: not backlog), and measuring from created_at made deliberate deferrals read as
#: backlog age. $1 optionally narrows to one queue (NULL = all).
ADMIN_BACKLOG_OLDEST_AGE_SQL = """
    SELECT queue,
           EXTRACT(EPOCH FROM (now() - MIN(run_at)))::float8
               AS backlog_oldest_age_seconds
      FROM jorb
     WHERE state = 'queued' AND run_at <= now()
       AND ($1::text IS NULL OR queue = $1)
     GROUP BY queue
"""


# ============================================================================
# Why a job is not running: the reasons, and what each one maps to
# ============================================================================
# `jorb_claim()` (hyperdjango/jobs/sql/functions/jorb_claim.plpgsql) is the ONLY thing that ever
# admits a job, so the set of answers `explain_job` can give is not a design
# choice -- it is fixed by that function. Every way it declines a row gets a
# reason code here, plus the states a row can be in before it is a candidate
# at all. The mapping is written down so the two cannot drift in silence: a
# condition added to jorb_claim with no entry here becomes a job the verb
# cheerfully reports as "claimable now" while nothing claims it, which is the
# exact failure this whole verb exists to end.
#
# TWO WAYS jorb_claim DECLINES THAT ARE DELIBERATELY NOT REASON CODES, because
# neither is a property of the job and neither survives long enough to be
# observed after the fact:
#
#   * `jorb_claim_queue_lock()` timing out (50 ms) on a queue that has
#     max_active_jobs or rate_limit set. A claimer that loses the lock is
#     behind another claimer, not blocked -- the queue is being drained, just
#     not by that caller this millisecond.
#   * `FOR UPDATE OF j SKIP LOCKED` skipping the head row because a concurrent
#     claimer holds it. Same shape: the row is being claimed, by somebody else.
#
# Both are contention on a queue that IS working, so both land in `claimable`,
# whose details carry `queue_serialised` to say that claims on this queue take
# the lock at all.
EXPLAIN_REASONS: frozendict[str, str] = frozendict(
    {
        # --- states a row is in before jorb_claim's predicate can apply ---
        "finished": "state = 'finished' (terminal; the row is not a candidate)",
        "dead_lettered": "state = 'dead_lettered' (terminal; this IS where the dead letters are)",
        "cancelled": "state = 'cancelled' (terminal; the row is not a candidate)",
        "skipped": "state = 'skipped' (terminal: a DAG node its run decided not to "
        "run; the row is not a candidate)",
        "claimed": "state = 'claimed' -- already admitted, not yet started",
        "running": "state = 'running' -- a worker is executing it right now",
        "waiting_on_job": "state = 'waiting': the predicate wants 'queued'. Woken "
        "only when waitfor_job reaches 'finished'",
        "waiting_on_group": "state = 'waiting': the predicate wants 'queued'. Woken "
        "only when NO member of waitfor_group is unfinished",
        "waiting_on_dag": "state = 'waiting': a DAG run's node, queued only by its "
        "run's gate (jorb_release_dag) when its trigger rule is met over its "
        "upstream edges (jorb_dag_node_verdict)",
        "waiting_parked": "state = 'waiting', parked on a DXE wait (jorb.wake_on): "
        "queued by the writer of what it waits on, in that writer's transaction, or "
        "by the monitor's sweep once its timeout (wake_at) passes",
        "waiting_unblocked": "state = 'waiting' with neither waitfor_job nor "
        "waitfor_group set -- no completion can ever wake it",
        # --- the row-level predicate inside jorb_claim's SELECT ---
        "deferred": "j.run_at <= now() is false",
        "above_worker_ceiling": "j.priority <= p_priority_ceiling is false for EVERY live "
        "worker's ceiling (jorb_worker.priority_ceiling)",
        "capability_unmet": "j.capability = ANY(p_capabilities) is false for every "
        "live worker on the queue (and j.capability IS NOT NULL)",
        "app_version_unmet": "j.app_version = p_app_version is false for every "
        "live worker on the queue (and j.app_version IS NOT NULL) -- the job is "
        "pinned to a build nobody is running",
        "no_live_workers": "j.queue = p_queue never runs, because nothing on this "
        "queue is calling jorb_claim at all",
        # --- the jorb_queue control plane, checked before the SELECT ---
        "queue_paused": "COALESCE(q.paused, FALSE) -> RETURN",
        # The two counter reasons are SCOPE-AGNOSTIC on purpose. With
        # q.lane_limits the very same control declines the row, only counted
        # over this job's lane instead of over the queue -- so it is the
        # same reason with a different denominator, and minting a second code for
        # it would split one condition into two an operator has to learn are the
        # same. Which one applied is in the details (`lane_limits`,
        # `lane`) and named in the summary.
        "queue_at_max_active_jobs": "q.max_active_jobs <= count(claimed+running "
        "on the queue, or on this job's lane when q.lane_limits) "
        "-> RETURN (per queue) / skip this lane (per lane)",
        "rate_limited": "q.rate_limit <= count(claimed_at inside "
        "q.rate_period_seconds, per queue or per lane as above) "
        "-> RETURN / skip this lane",
        # --- the circuit breaker, read only when q.circuit_failure_threshold ---
        "circuit_open": "jorb_circuit for (queue, job_name) is open inside "
        "q.circuit_recovery_seconds, or half-open under a live probe lease "
        "-> the row is HELD (skipped, never refused or dead-lettered)",
        # --- nothing declines it ---
        "claimable": "every condition above passes: the row is admissible now, "
        "and its position in ORDER BY priority, run_at is how soon",
    }
)

#: How far `explain_job` counts into the claim queue ahead of a claimable job.
#: The count is what makes "claimable now" actionable ("behind 40,000 jobs" is
#: a different answer from "next"), but the honest unbounded version is a scan
#: of the whole queue depth, and this verb must stay cheap on a large table.
#: Past the bound the answer is reported as capped rather than as a number.
EXPLAIN_AHEAD_LIMIT = 1000

#: Same bound, for the unfinished members of a `waitfor_group`. A group is as
#: wide as its fan-out, and the operator's question ("is anything still
#: running?") is answered by the first few either way.
EXPLAIN_GROUP_LIMIT = 1000

#: Most distinct capabilities `explain_job` lists as live on a queue. A fleet
#: advertising more than this has an answer that no longer fits on a line.
#: Shared with the app_version arm, which lists the same kind of thing (what
#: the live fleet advertises) and stops fitting on a line at the same size.
EXPLAIN_CAPABILITY_LIMIT = 50

#: How many unclaimable jobs `unclaimable_jobs` counts per queue per cause.
#: Same bound and same reason as :data:`EXPLAIN_AHEAD_LIMIT`: the operator's
#: question is "does this exist, and how big is it", which "1000+" answers as
#: well as an exact number, and the exact number costs a scan of the queue's
#: whole claimable depth. Past the bound the count is reported as capped.
UNCLAIMABLE_SCAN_LIMIT = 1000

#: How many job ids `unclaimable_jobs` names per queue per cause. Examples to
#: paste into `hyper jobs jobs why`, not a work list -- the fix is per queue.
UNCLAIMABLE_SAMPLE_LIMIT = 5

#: The reasons `unclaimable_jobs` can report, in the order it reports them.
#: All three are :data:`EXPLAIN_REASONS` keys, and deliberately so: this is the
#: fleet-wide sweep for the conditions `explain_job` answers one job at a
#: time, and an operator who reads "above_worker_ceiling" in a doctor line and
#: then in a `jobs why` answer is reading about the same thing.
#:
#: THE ORDER IS THE DISJOINTNESS RULE, and it is `explain_job`'s order: a job
#: that trips more than one of these is counted under the first, so the two
#: verbs never send an operator to different remedies for the same row.
UNCLAIMABLE_REASONS: Final[tuple[str, ...]] = (
    "above_worker_ceiling",
    "capability_unmet",
    "app_version_unmet",
)

#: The sweep :meth:`AdminAPI.unclaimable_jobs` runs. See that method for what
#: the arms mean and why they are disjoint in this order.
#:
#: MODULE LEVEL, not a literal inside the method, because /metrics runs it on
#: the scrape timer and pyjobby_tests/test_metrics_scrape_cost.py plans THIS OBJECT --
#: imported, not copied -- so the plan the charter certifies is the plan the
#: scrape gets. A copy pasted into the test is a copy that stays green after
#: the statement it is meant to guard has changed.
#:
#: Params: $1 stale_after_seconds, $2 scan_limit, $3 sample_limit,
#: $4 UNCLAIMABLE_REASONS (the report order).
UNCLAIMABLE_JOBS_SQL: Final = """
    WITH fleet AS (
        -- One row per queue that HAS live workers, holding the whole of what
        -- those workers will accept: the highest ceiling among them, the
        -- union of their advertised capabilities and the union of the app
        -- versions they advertise.
        -- The LEFT JOIN keeps a worker that advertises nothing.
        SELECT w.queue,
               count(DISTINCT w.id)                    AS workers_live,
               max(w.priority_ceiling)                         AS live_priority_ceiling,
               coalesce(array_agg(DISTINCT caps.cap)
                            FILTER (WHERE caps.cap IS NOT NULL),
                        '{}'::text[])                  AS advertised,
               coalesce(array_agg(DISTINCT w.app_version)
                            FILTER (WHERE w.app_version IS NOT NULL),
                        '{}'::text[])                  AS versions
          FROM jorb_worker w
          LEFT JOIN LATERAL unnest(w.capabilities) AS caps(cap)
               ON TRUE
         WHERE w.shutdown_at IS NULL
           AND w.last_seen_at > now() - make_interval(secs => $1)
         GROUP BY w.queue
    ),
    blocked AS (
        SELECT f.queue, f.workers_live, f.live_priority_ceiling, f.advertised,
               f.versions,
               'above_worker_ceiling'::text AS reason,
               j.id, j.priority, j.capability, j.app_version
          FROM fleet f
         CROSS JOIN LATERAL (
             SELECT id, priority, capability, app_version
               FROM jorb
              WHERE queue = f.queue
                AND state = 'queued'
                AND run_at <= now()
                AND priority > f.live_priority_ceiling
              ORDER BY priority, run_at
              LIMIT $2
         ) j
        UNION ALL
        SELECT f.queue, f.workers_live, f.live_priority_ceiling, f.advertised,
               f.versions,
               'capability_unmet'::text,
               j.id, j.priority, j.capability, j.app_version
          FROM fleet f
         CROSS JOIN LATERAL (
             SELECT id, priority, capability, app_version
               FROM jorb
              WHERE queue = f.queue
                AND state = 'queued'
                AND run_at <= now()
                -- disjoint from the arm above, on purpose
                AND priority <= f.live_priority_ceiling
                AND capability IS NOT NULL
                AND NOT (capability = ANY (f.advertised))
              ORDER BY priority, run_at
              LIMIT $2
         ) j
        UNION ALL
        SELECT f.queue, f.workers_live, f.live_priority_ceiling, f.advertised,
               f.versions,
               'app_version_unmet'::text,
               j.id, j.priority, j.capability, j.app_version
          FROM fleet f
         CROSS JOIN LATERAL (
             SELECT id, priority, capability, app_version
               FROM jorb
              WHERE queue = f.queue
                AND state = 'queued'
                AND run_at <= now()
                -- disjoint from BOTH arms above: a job that is also above
                -- the ceiling or wants an unadvertised capability is
                -- reported there, so the complement of each of those
                -- predicates is restated here
                AND priority <= f.live_priority_ceiling
                AND (capability IS NULL
                     OR capability = ANY (f.advertised))
                AND app_version IS NOT NULL
                AND NOT (app_version = ANY (f.versions))
              ORDER BY priority, run_at
              LIMIT $2
         ) j
    )
    SELECT queue, reason, workers_live, live_priority_ceiling, advertised,
           versions,
           count(*)::int                              AS blocked_count,
           (array_agg(id ORDER BY priority, id))[1:$3::int]
                                                      AS sample_job_ids,
           min(priority)                                  AS lowest_priority,
           max(priority)                                  AS highest_priority,
           coalesce(array_agg(DISTINCT capability)
                        FILTER (WHERE capability IS NOT NULL),
                    '{}'::text[])                     AS missing_caps,
           coalesce(array_agg(DISTINCT app_version)
                        FILTER (WHERE app_version IS NOT NULL),
                    '{}'::text[])                     AS missing_versions
      FROM blocked
     GROUP BY queue, reason, workers_live, live_priority_ceiling, advertised,
              versions
     -- Ordered by UNCLAIMABLE_REASONS itself, not alphabetically: that tuple
     -- IS the precedence the arms above are disjoint by, and reporting in a
     -- different order than the one the disjointness rule is written in is
     -- how the two drift apart.
     ORDER BY queue, array_position($4::text[], reason)
"""


#: Longest dotted path `validate_job_name` accepts. Real module paths are
#: nowhere near this; the cap exists so the column cannot be used as storage.
MAX_JOB_NAME_LENGTH = 255

#: A dotted path of Python identifiers with at least one dot -- `module.Class`
#: at minimum. Anchored, so no leading or trailing dot, no empty segment
#: (`a..b`), no whitespace, no path separator, no url, no shell.
_JOB_NAME_RE = immortal(
    re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+\Z")
)


def validate_job_name(job_name: str, *, loaded: bool = True) -> str:
    """Refuse a `job_name` that is neither an importable dotted path nor a
    job name this process has registered (``@job(name=...)``).

    ``loaded=False`` accepts a declared name's SHAPE without this process
    having loaded its class: what a one-off enqueue from the admin API takes
    (the front need not import the deployment's job packages). A bare name
    never reaches an import -- a worker resolves it from its own registry --
    so the shape is the whole of what is safe to accept; a name no worker
    declares dead-letters, naming it.

    A declared name has no dot and is resolved from the job registry only --
    a worker never imports what a bare name says -- so a schedule for a job
    with a stable name may carry the name, as its rows do
    (``JobQueue.schedule`` writes it, in the application that defines the
    class). It is accepted only when a class in THIS process declared it: a
    bare string no class claims is a typo or a probe, refused at the door
    like any other misshapen name. An operator process that has not loaded
    the class (``hyper jobs schedules add``) names its dotted path.

    `jorb_schedule.job_name` is not data: every firing hands it to a worker,
    which imports the module named by everything before the last dot. Import
    runs module-level code -- before, and regardless of, the `issubclass(...,
    Job)` check that follows it. So the column is the input to an import, and
    a column an anonymous HTTP client can write should not reach one shaped
    like anything at all.

    WHAT THIS DOES AND DOES NOT BOUND. It bounds the SHAPE only. Resolving an
    arbitrary dotted path is the deliberate feature -- there is no allowlist
    of modules and there is not going to be one, because the whole point is
    that a deployment names its own job classes. Whoever can create a schedule
    can still name any class importable on the workers' path, and that is the
    documented trust model: the admin surface is as privileged as the workers
    (see docs/ADMIN_TOOLS.md). What the check removes is the class of input
    that was never a job class in the first place -- an empty string, a
    filesystem path, a URL, a 4 KB blob -- so a typo or a probe fails here,
    at the door, with a message, instead of inside an import on a worker.
    """
    # Length before the pattern, so a megabyte of input is refused by a
    # comparison rather than by a regex engine walking all of it.
    if not isinstance(job_name, str) or len(job_name) > MAX_JOB_NAME_LENGTH:
        raise ValueError(
            f"invalid job_name: an import path is at most "
            f"{MAX_JOB_NAME_LENGTH} characters"
        )
    declared = is_declared_job_name(job_name) and (
        not loaded or job_registry.get(job_name) is not None
    )
    if not (declared or _JOB_NAME_RE.match(job_name)):
        raise ValueError(
            f"invalid job_name {job_name!r}: a job is the dotted import path "
            f"of the class the workers run, like 'myapp.jobs.SendEmail' -- "
            f"module path, a dot, then the class name (identifiers only) -- or "
            f"the name a job class this process has loaded declared with "
            f"@job(name=...)"
        )
    return job_name


def _iso(value: datetime | None) -> str | None:
    """A timestamp as an ISO string, or None: what a JSON-bound dict wants."""
    return value.isoformat() if value else None


@dataclass
class QueueStats:
    """Queue statistics (depths plus the jorb_queue control-plane row)"""

    queue: str
    queued: int = 0
    #: queued jobs parked in the future (retry backoff, enqueue-at). Split
    #: out of `queued` because deferred work is not backlog — see
    #: :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL`.
    scheduled: int = 0
    claimed: int = 0
    running: int = 0
    waiting: int = 0
    finished: int = 0
    dead_lettered: int = 0
    cancelled: int = 0
    skipped: int = 0
    total: int = 0
    backlog_oldest_age_seconds: float | None = None
    # control plane (jorb_queue); absent row = unpaused / unlimited
    paused: bool = False
    max_active_jobs: int | None = None
    rate_limit: int | None = None
    rate_period_seconds: float = 60.0
    #: The two limits above are counted PER jorb.lane, not per queue
    lane_limits: bool = False
    #: The per-owner pending limit (jorb.owner), decided at enqueue
    max_pending_per_owner: int | None = None
    #: The circuit breaker: None = off
    circuit_failure_threshold: int | None = None
    #: The rolling window its failures are counted in: None = consecutive
    circuit_failure_window_seconds: int | None = None
    circuit_recovery_seconds: float = 60.0
    circuit_probe_lease_seconds: float = 300.0

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _rerun_instead(job_id: int, state: str) -> str | None:
    """The verb that runs a job a dead-letter retry refused: a finished job
    is run again by ``rerun``; a cancelled one by ``rerun --resume``, which
    keeps the checkpoints it stopped with."""
    if state == JobState.FINISHED:
        return f"`hyper jobs jobs rerun {job_id}` runs it again"
    if state == JobState.CANCELLED:
        return f"`hyper jobs jobs rerun --resume {job_id}` runs it again from its checkpoints"
    return None


@dataclass(frozen=True, slots=True)
class JobDeadLetters:
    """The job engine's dead letters on ``db`` (``deadletters.DeadLetters``,
    reached as ``AdminAPI.dead_letters``): the dead-lettered jobs -- the
    terminal state, retries exhausted -- on a ``queue`` (``of``) and, beside
    the protocol, of a ``job_name``, newest first. A retry requeues them in
    ONE statement (``db.requeue_dead_letters``) inside the operator's
    transaction, so each job's history names ``actor`` (and ``reason``):
    each keeps its id and its checkpoints and gets a fresh error budget. A
    job that is not dead-lettered is never touched (a cancelled one is rerun,
    a finished one too)."""

    FILTER: ClassVar[str] = "queue"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "job"
    SUBSYSTEM: ClassVar[DeadLetterSubsystem] = DeadLetterSubsystem.JOBS

    db: Database

    async def list(
        self,
        *,
        of: str | None = None,
        limit: int = 100,
        job_name: str | None = None,
    ) -> Sequence[JobView]:
        selection = db.DeadLetterSelection(queue=of, job_name=job_name)
        records = await self.db.query(
            f"""
            {SELECT_JOBS_WITH_TAGS}
            WHERE {db.DEAD_LETTER_WHERE}
            ORDER BY updated_at DESC
            LIMIT $4
            """,
            *selection.params(),
            limit,
        )
        return [JobView.from_record(r) for r in records]

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        job_name: str | None = None,
        actor: Actor,
        reason: str | None = None,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        selection = db.DeadLetterSelection(
            job_ids=None if asked is None else tuple(asked),
            queue=of,
            job_name=job_name,
        )
        if dry_run:
            rows = await self.db.query(
                f"SELECT id FROM jorb WHERE {db.DEAD_LETTER_WHERE} ORDER BY id",
                *selection.params(),
            )
            taken = [int(r["id"]) for r in rows]
        else:
            async with operating.operator_transaction(self.db, actor, reason):
                taken = await db.requeue_dead_letters(self.db, selection)
        states = await states_of(self.db, "jorb", asked)
        if not dry_run:
            await count_requeued(self.SUBSYSTEM, len(taken), self.db)
        return outcome_of(
            asked,
            taken,
            states,
            noun=self.NOUN,
            dry_run=dry_run,
            instead=_rerun_instead,
        )

    def describe(self, row: JobView) -> dict[str, JSONValue]:
        return row.to_json()


@dataclass(slots=True)
class AdminAPI:
    """
    Administrative API for managing the job engine's jobs, queues, and workers.

    This API provides a clean abstraction layer for management operations,
    usable by both CLI tools and web interfaces.

    Usage:
        database = await db.open_database()
        api = AdminAPI(database)
        jobs = await api.list_jobs(queue='default', state='dead_lettered')

    Fields:
            db: the platform Database every method runs on. The caller owns
                it (opens and disconnects it). One is shared by every request
                of a process, so an AdminAPI per request costs nothing.
            priority_ceiling: the priority ceiling this deployment's workers run
                with (`hyper jobs worker --priority-ceiling`, default 1000). Schedules are refused
                above it, because a schedule mints a job on every firing and
                a job above every worker's ceiling is never claimed -- one
                bad number becomes an unbounded stream of jobs nobody runs.
                Declared here for the same reason `JobClient` takes it: the
                ceiling belongs to the worker fleet and nothing about it is
                visible from a connection.
            liveness_grace_seconds: seconds without a heartbeat before this
                API calls a worker dead (`liveness_grace_seconds` in
                jobs.toml, default 60). Declared here for exactly the
                reason `priority_ceiling` is -- it is a fact about the
                DEPLOYMENT, invisible from a connection -- and it must be
                the number `hyper jobs monitor` sweeps with, because the monitor
                ACTS on that judgement while everything reached through
                this API only reports it. The five worker-liveness methods
                below take it as their default rather than a constant, so a
                caller that configured this object cannot be contradicted by
                one of its own reads.
    """

    db: Database
    _: KW_ONLY
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    liveness_grace_seconds: float = db.DEFAULT_LIVENESS_GRACE_SECONDS

    def _grace(self, stale_after_seconds: float | None) -> float:
        """This call's liveness threshold: the argument, else this API's.

        Every method that judges a worker live takes ``None`` to mean "the
        deployment's threshold" rather than defaulting to the platform
        constant in its own signature. The difference matters exactly when a
        deployment HAS configured one: a default baked into five signatures
        makes each of them a separate chance to report liveness by a number
        `hyper jobs monitor` is not sweeping with.
        """
        return (
            self.liveness_grace_seconds
            if stale_after_seconds is None
            else stale_after_seconds
        )

    # =========================================================================
    # Job Management
    # =========================================================================

    async def list_jobs(
        self,
        queue: str | None = None,
        state: str | None = None,
        job_name: str | None = None,
        uid: int | None = None,
        idempotency_key: str | None = None,
        tags: dict[str, Any] | None = None,
        owner: str | None = None,
        limit: int = 50,
        offset: int = 0,
        order_by: str = "created_at",
        ascending: bool = False,
    ) -> list[dict[str, Any]]:
        """
        List jobs with optional filtering.

        Args:
            queue: Filter by queue name
            state: Filter by job state (queued, claimed, running, etc.)
            job_name: Filter by job class name (supports LIKE patterns)
            uid: Filter by user ID
            owner: Whose pending work the job is (the per-owner pending
                limit's key, ``enqueue(owner=)``), matched exactly.
            idempotency_key: The caller's at-most-once key, matched exactly.
                Returns at most one job, in whatever state it reached, since
                a unique index holds the key for the row's whole life; an
                empty result means the identity was never enqueued or its
                job has aged out of retention. Answered by
                `jorb_idempotency_idx` — equality is strict, so the clause
                implies the index's `idempotency_key IS NOT NULL` predicate
                without restating it.
            tags: Match jobs carrying EVERY pair given. Extra tags on the
                job do not disqualify it, so `{'region': 'eu'}` finds a job
                tagged region+customer+batch. A value matches its own type
                only (the string "7" is not the integer 7). Answered by
                jorb_tag_lookup_idx.
            limit: Maximum number of results (default: 50)
            offset: Offset for pagination (default: 0)
            order_by: Column to order by (default: created_at; one of
                views.JOB_ORDER_COLUMNS, else ValueError naming it)
            ascending: Oldest/lowest first when True (default: newest first)

        Returns:
            List of job dictionaries
        """
        # Build WHERE clauses dynamically
        where_clauses = []
        params: list[Any] = []
        param_idx = 1

        if queue:
            where_clauses.append(f"queue = ${param_idx}")
            params.append(queue)
            param_idx += 1

        if state:
            where_clauses.append(f"state = ${param_idx}")
            params.append(state)
            param_idx += 1

        if job_name:
            where_clauses.append(f"job_name LIKE ${param_idx}")
            params.append(f"%{job_name}%")
            param_idx += 1

        if uid is not None:
            where_clauses.append(f"uid = ${param_idx}")
            params.append(uid)
            param_idx += 1

        if idempotency_key is not None:
            where_clauses.append(f"idempotency_key = ${param_idx}")
            params.append(idempotency_key)
            param_idx += 1

        if owner is not None:
            where_clauses.append(f"owner = ${param_idx}")
            params.append(owner)
            param_idx += 1

        if tags:
            # Shared with the client library so the two filters cannot drift
            # into one being indexed and the other not; tags_filter_sql
            # explains how each pair stays one index range.
            clause, binds = tags_filter_sql(validate_tags(tags), param_idx)
            where_clauses.append(clause)
            params.extend(binds)
            param_idx += len(binds)

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
        # One ordering rule for every job listing: an unknown column is
        # refused by name, never replaced (views.job_ordering).
        ordering = job_ordering(order_by, ascending)

        query = f"""
            {SELECT_JOBS_WITH_TAGS}
            {where_sql}
            ORDER BY {ordering}
            LIMIT ${param_idx} OFFSET ${param_idx + 1}
        """
        params.extend([limit, offset])

        records = await self.db.query(query, *params)
        # bounded: at most `limit` rows, the statement's LIMIT; the web surface caps it
        # at REQUEST_MAX_LIMIT (JobsQuery PageLimit) and each row's tags at MAX_TAGS
        return [JobView.from_record(r).to_json() for r in records]

    async def get_job(self, job_id: int) -> dict[str, Any] | None:
        """
        Get detailed information about a specific job.

        Args:
            job_id: Job ID

        Returns:
            Job dictionary or None if not found
        """
        record = await self.db.query_one(
            f"{SELECT_JOBS_WITH_TAGS} WHERE id = $1", job_id
        )
        if not record:
            return None
        job = JobView.from_record(record).to_json()
        # A stored result (@job(result_store=...)) is a pointer in the row;
        # what it points at -- store, path, size, SHA-256 -- is shown beside
        # it, and GET /api/jobs/{id}/result reads the value itself.
        job["result_stored"] = await describe_stored(self.db, job["result"])
        return job

    # =========================================================================
    # Why is this job not running?
    # =========================================================================

    async def explain_job(
        self,
        job_id: int,
        stale_after_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Why job `job_id` is not running, as one structured answer.

        The reasons are exactly :data:`EXPLAIN_REASONS` -- every way
        ``jorb_claim()`` declines a row, plus the states a row can be in
        before it is a candidate at all -- so this cannot answer "no idea",
        and it cannot invent a cause the claim path does not have.

        THE ORDER THE CONDITIONS ARE TESTED IN is deliberately NOT
        jorb_claim's. That function checks the cheap queue-wide gates before
        it touches the job table, which is the right order for a statement
        run thousands of times a second and the wrong one for a human asking
        about ONE job: several conditions usually hold at once, and the
        useful answer is the most DURABLE of them. So this walks from the
        facts that will still be true tomorrow to the ones that are true this
        second -- the job's own row, then what an operator switched on
        (paused), then the shape of the fleet (no workers / ceiling /
        capability), and only then the two counters a draining queue moves on
        its own (concurrency, rate). Every condition is still reported; only
        which one gets to be the headline changes.

        Cost: bounded at every step, because a stuck-job question gets asked
        against the largest table in the system. The job is a primary-key
        lookup; the claim-order position counts through
        ``jorb_claim_idx (queue, priority, run_at) WHERE state = 'queued'`` and
        stops at :data:`EXPLAIN_AHEAD_LIMIT`; unfinished group members come
        from ``jorb_group_unfinished_idx`` and stop at
        :data:`EXPLAIN_GROUP_LIMIT`; in-flight and rate counts are the same
        aggregates ``inflight_stats`` and jorb_claim itself use
        (``jorb_inflight_idx``, ``jorb_claimed_at_idx``); everything about
        workers reads ``jorb_worker``, which holds one row per worker process.
        Nothing here scans a job table, and no index exists for this verb.

        Args:
            job_id: the job to explain
            stale_after_seconds: heartbeat age past which a worker is not
                counted as live (default: 60), matching `list_workers`

        Returns:
            ``{job_id, state, queue, job_name, priority, capability, app_version,
            idempotency_key, run_at, created_at, updated_at, reason, summary,
            details}``, or None when no
            such job exists -- absence is the caller's to report, exactly as
            `get_job` leaves it.
        """
        # now() once, in the database, for every span this answer reports:
        # the row's own age and the claim path's clock have to agree, and the
        # caller's wall clock is not that clock.
        row = await self.db.query_one(
            """
            SELECT j.id, j.state::text AS state, j.queue, j.job_name, j.priority,
                   j.capability, j.app_version, j.run_at, j.created_at,
                   j.updated_at,
                   j.started_at, j.finished_at, j.claimed_at, j.timeout_at,
                   j.worker_id, j.worker_host, j.worker_pid,
                   j.attempts, j.error_count, j.error_message,
                   j.cancel_requested, j.waitfor_job, j.waitfor_group,
                   j.idempotency_key, j.debounce_key, j.debounce_deadline_at,
                   j.lane, j.dag_id, j.dag_node, j.trigger_rule,
                   j.wake_on, j.wake_target, j.wake_key, j.wake_at,
                   EXTRACT(EPOCH FROM (j.wake_at - now()))::float8
                       AS wake_in_seconds,
                   EXTRACT(EPOCH FROM (j.run_at - now()))::float8
                       AS run_at_in_seconds,
                   EXTRACT(EPOCH FROM (now() - j.updated_at))::float8
                       AS in_state_seconds,
                   EXTRACT(EPOCH FROM (j.timeout_at - now()))::float8
                       AS timeout_in_seconds
              FROM jorb j
             WHERE j.id = $1
            """,
            job_id,
        )
        if row is None:
            return None

        grace = self._grace(stale_after_seconds)
        state: str = row["state"]
        if state in TERMINAL_STATES:
            reason, summary, details = AdminAPI._explain_terminal(row)
        elif state in IN_FLIGHT_STATES:
            reason, summary, details = await self._explain_inflight(row, grace)
        elif state == "waiting":
            reason, summary, details = await self._explain_waiting(row)
        else:
            reason, summary, details = await self._explain_queued(row, grace)

        return {
            "job_id": row["id"],
            "state": state,
            "queue": row["queue"],
            "job_name": row["job_name"],
            "priority": row["priority"],
            "capability": row["capability"],
            # Reported for every answer, not only the app_version_unmet one:
            # a pin is invisible in every other view of a job, and "this job
            # is pinned to a build" changes how an operator reads a `deferred`
            # or `claimable` answer too -- the next deploy may strand it.
            "app_version": row["app_version"],
            # Reported because it changes what the operator should DO about
            # the answer: a job holding an idempotency_key cannot be replaced by
            # enqueueing the same work again -- that call returns this very
            # job -- so "just re-submit it" is not available until this row
            # is gone. NULL for every job that was enqueued without one.
            "idempotency_key": row["idempotency_key"],
            "run_at": _iso(row["run_at"]),
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "reason": reason,
            "summary": summary,
            "details": details,
        }

    @staticmethod
    def _explain_terminal(row: Row) -> tuple[str, str, dict[str, Any]]:
        """A job that is not running because it is over."""
        # `finished_at` is the timestamp of the terminal write; `updated_at` is the
        # fallback for a row whose terminal transition predates it being set.
        when = _iso(row["finished_at"]) or _iso(row["updated_at"])
        details: dict[str, Any] = {
            "terminal_at": when,
            "attempts": row["attempts"],
            "error_count": row["error_count"],
        }
        state: str = row["state"]
        if state == "dead_lettered":
            details["error_message"] = row["error_message"]
            return (
                "dead_lettered",
                f"Dead-lettered at {when} after {row['attempts']} attempt(s) and is "
                f"a dead letter"
                + (f": {row['error_message']}" if row["error_message"] else "")
                + ". Requeue it with `hyper jobs dead-letters retry`.",
                details,
            )
        if state == "cancelled":
            return (
                "cancelled",
                f"Cancelled at {when}. Run it again with `hyper jobs jobs rerun "
                f"--resume` (its checkpoints kept).",
                details,
            )
        if state == "skipped":
            return (
                "skipped",
                f"Skipped by its DAG run at {when}: its trigger rule could never "
                f"be met (an upstream skipped, a branch that did not choose it, "
                f"or a short-circuit). It never ran.",
                details,
            )
        return (
            "finished",
            f"Finished successfully at {when} after {row['attempts']} "
            f"attempt(s) — there is nothing left to run. `hyper jobs jobs rerun` "
            f"runs it again (and repeats its side effects).",
            details,
        )

    async def _explain_inflight(
        self, row: Row, stale_after_seconds: float
    ) -> tuple[str, str, dict[str, Any]]:
        """A job that IS running, or has been admitted and is about to.

        Whether its worker is still alive is the whole question for a job
        that has sat in `claimed` for an hour, so the registry row is read
        (one primary-key lookup) rather than left for the operator to chase
        through `workers list`.
        """
        worker = None
        if row["worker_id"] is not None:
            worker = await self.db.query_one(
                """
                SELECT (shutdown_at IS NULL
                        AND last_seen_at > now() - make_interval(secs => $2))
                           AS live,
                       EXTRACT(EPOCH FROM (now() - last_seen_at))::float8
                           AS last_seen_age_seconds
                  FROM jorb_worker
                 WHERE id = $1
                """,
                row["worker_id"],
                stale_after_seconds,
            )

        held = float(row["in_state_seconds"] or 0.0)
        details: dict[str, Any] = {
            "worker_id": row["worker_id"],
            "worker_host": row["worker_host"],
            "worker_pid": row["worker_pid"],
            "worker_live": worker["live"] if worker else None,
            "worker_last_seen_age_seconds": (
                worker["last_seen_age_seconds"] if worker else None
            ),
            "claimed_at": _iso(row["claimed_at"]),
            "started_at": _iso(row["started_at"]),
            "timeout_at": _iso(row["timeout_at"]),
            "timeout_in_seconds": row["timeout_in_seconds"],
            "in_state_seconds": held,
        }

        who = (
            f"worker {row['worker_id']} ({row['worker_host']}:{row['worker_pid']})"
            if row["worker_id"] is not None
            else f"an UNREGISTERED worker ({row['worker_host']}:{row['worker_pid']})"
        )
        # A registered worker the registry no longer calls live is the answer
        # to "claimed an hour ago and nothing happened": the monitor requeues
        # this job once the grace expires, and saying so beats an operator
        # deciding the platform lost it.
        dead = worker is not None and not worker["live"]
        deadline = (
            f", deadline {_iso(row['timeout_at'])}"
            f" ({naturaldelta(row['timeout_in_seconds'])}"
            f"{' ago' if (row['timeout_in_seconds'] or 0) < 0 else ' away'})"
            if row["timeout_at"]
            else ", no deadline"
        )

        state: str = row["state"]
        if state == "running":
            summary = (
                f"Running on {who} since {_iso(row['started_at'])} "
                f"({naturaldelta(held)} in this state){deadline}."
            )
        else:
            summary = (
                f"Claimed by {who} at {_iso(row['claimed_at'])} "
                f"({naturaldelta(held)} ago) and has not started executing yet"
                f"{deadline}."
            )
        if dead:
            summary += (
                " That worker is NOT heartbeating: the monitor requeues its "
                "in-flight jobs once liveness_grace_seconds expires."
            )
        return (state, summary, details)

    async def _explain_waiting(self, row: Row) -> tuple[str, str, dict[str, Any]]:
        """A job parked on a dependency.

        A `waiting` row is woken by the completion path of what it waits on
        (pj.py's `enqueue-next-self-finished` / `-if-peer-group-is-finished`),
        and BOTH wakes fire only on 'finished'. So an upstream that dead-lettered or
        was cancelled leaves this job parked forever, which is the thing worth
        saying out loud rather than leaving as "waiting".

        A job PARKED on a DXE wait (``wake_on``) is answered first, whatever
        else it carries: it already ran, so a dependency it had is long met,
        and what moves it now is its wait's writer or its timeout.
        """
        if row["wake_on"] is not None:
            kind: str = row["wake_on"]
            what = {
                "message": (
                    f"a message on topic {row['wake_key']!r} in its own mailbox"
                    if row["wake_key"] is not None
                    else "a message in its own mailbox"
                ),
                "event": f"event {row['wake_key']!r} of job {row['wake_target']}",
                "job": f"job {row['wake_target']} reaching a terminal state",
                "dag_run": f"DAG run {row['wake_target']} reaching its outcome",
            }[kind]
            timeout = (
                f" Its wait times out at {_iso(row['wake_at'])} "
                f"({naturaldelta(abs(row['wake_in_seconds'] or 0.0))}"
                f"{' ago' if (row['wake_in_seconds'] or 0.0) < 0 else ' away'}), "
                "when the monitor queues it to answer the timeout."
                if row["wake_at"] is not None
                else " Its wait has no timeout."
            )
            return (
                "waiting_parked",
                f"Parked on {what}: it holds no worker, and the transaction that "
                f"writes that wakes it.{timeout}",
                {
                    "wake_on": kind,
                    "wake_target": row["wake_target"],
                    "wake_key": row["wake_key"],
                    "wake_at": _iso(row["wake_at"]),
                    "waiting_seconds": row["in_state_seconds"],
                },
            )
        if row["waitfor_job"] is not None:
            blocker = await self.db.query_one(
                "SELECT state::text AS state, job_name FROM jorb WHERE id = $1",
                row["waitfor_job"],
            )
            blocking_state = blocker["state"] if blocker else None
            details: dict[str, Any] = {
                "blocking_job_id": row["waitfor_job"],
                "blocking_job_state": blocking_state,
                "blocking_job_name": blocker["job_name"] if blocker else None,
                "waiting_seconds": row["in_state_seconds"],
            }
            if blocking_state is None:
                tail = (
                    " — that job NO LONGER EXISTS, so nothing can ever wake "
                    "this one; cancel it (`hyper jobs jobs cancel`) and run it "
                    "again (`hyper jobs jobs rerun --resume`)."
                )
            elif blocking_state in ("dead_lettered", "cancelled"):
                tail = (
                    f" — that job is {blocking_state}, and the wake fires only "
                    f"on 'finished', so this one will never start on its own."
                )
            elif blocking_state == "finished":
                tail = (
                    " — that job is already finished, so the wake was missed; "
                    "cancel this job (`hyper jobs jobs cancel`) and run it again "
                    "(`hyper jobs jobs rerun --resume`)."
                )
            else:
                tail = f" — that job is {blocking_state}."
            return (
                "waiting_on_job",
                f"Waiting on job {row['waitfor_job']}{tail}",
                details,
            )

        if row["waitfor_group"] is not None:
            # Bounded: the group is as wide as its fan-out, and the answer
            # ("is anything still unfinished?") does not need the exact tail.
            # Served by jorb_group_unfinished_idx, whose predicate this
            # subquery spells out so it can be used at all.
            unfinished = await self.db.query_val(
                """
                SELECT count(*) FROM (
                    SELECT 1 FROM jorb
                     WHERE run_group = $1
                       AND run_group IS NOT NULL
                       AND state != 'finished'
                     LIMIT $2
                ) m
                """,
                row["waitfor_group"],
                EXPLAIN_GROUP_LIMIT,
            )
            capped = unfinished >= EXPLAIN_GROUP_LIMIT
            details = {
                "blocking_group": row["waitfor_group"],
                "unfinished_members": unfinished,
                "unfinished_members_capped": capped,
                "waiting_seconds": row["in_state_seconds"],
            }
            return (
                "waiting_on_group",
                f"Waiting on group {row['waitfor_group']}: "
                f"{unfinished}{'+' if capped else ''} member(s) are not "
                f"finished yet. The whole group must reach 'finished' — a "
                f"member that crashes holds this job forever.",
                details,
            )

        if row["dag_id"] is not None:
            return await self._explain_dag_node(row)

        return (
            "waiting_unblocked",
            "Waiting on nothing: the row is 'waiting' with neither "
            "waitfor_job nor waitfor_group set, so no completion anywhere can "
            "wake it. Cancel it (`hyper jobs jobs cancel`) and run it again "
            "(`hyper jobs jobs rerun --resume`).",
            {"waiting_seconds": row["in_state_seconds"]},
        )

    async def _explain_dag_node(self, row: Row) -> tuple[str, str, dict[str, Any]]:
        """A DAG run's node parked in 'waiting': what its run's gate makes
        of it now (``jorb_dag_node_verdict``) -- its trigger rule over its
        upstream edges, counted by outcome, or the child run it waits on."""
        verdict = await self.db.query_one(NODE_VERDICT_SQL, row["id"])
        if verdict is None:
            return (
                "waiting_on_dag",
                f"Waiting in DAG run {row['dag_id']}, which no longer exists.",
                {"dag_id": row["dag_id"], "waiting_seconds": row["in_state_seconds"]},
            )
        details: dict[str, Any] = {
            "dag_id": row["dag_id"],
            "dag_node": row["dag_node"],
            "trigger_rule": row["trigger_rule"] or "all_finished",
            "verdict": verdict["verdict"],
            "upstream_failed": verdict["upstream_failed"],
            "child_run_id": verdict["child_run_id"],
            "upstreams": {
                outcome: int(verdict[outcome])
                for outcome in (
                    "finished",
                    "failed",
                    "cancelled",
                    "skipped",
                    "forced",
                    "pending",
                )
            },
            "waiting_seconds": row["in_state_seconds"],
        }
        node = row["dag_node"] or f"job {row['id']}"
        reasons = {
            "pending": "its trigger rule is not met yet: upstreams are still "
            "running or queued",
            "blocked": "its trigger rule cannot be met because an upstream "
            "dead-lettered or was cancelled (upstream_failed): retry that "
            "upstream (`hyper jobs dead-letters retry`) to revive it",
            "parked": f"it started child run {verdict['child_run_id']} and "
            "completes with it",
            "ready": "its trigger rule is met: its run's gate queues it as a "
            "max_active_jobs slot frees",
        }
        reason = reasons.get(
            verdict["verdict"],
            f"its run's gate has a {verdict['verdict']!r} verdict on it not yet "
            "acted on: the monitor's dag runs sweep settles it",
        )
        return (
            "waiting_on_dag",
            f"Node {node} of DAG run {row['dag_id']} is waiting: {reason}.",
            details,
        )

    async def _explain_queued(
        self, row: Row, stale_after_seconds: float
    ) -> tuple[str, str, dict[str, Any]]:
        """A row jorb_claim could admit — so why has nothing admitted it?

        Everything here is a condition in that function (see
        :data:`EXPLAIN_REASONS`); the order is the one the docstring of
        `explain_job` explains, and each query runs only if the answer has
        not already been found.
        """
        queue = row["queue"]

        if (row["run_at_in_seconds"] or 0.0) > 0:
            wait = float(row["run_at_in_seconds"])
            details: dict[str, Any] = {
                "run_at": _iso(row["run_at"]),
                "seconds_until_run_at": wait,
            }
            summary = (
                f"Deferred: run_at is {naturaldelta(wait)} in the future "
                f"({_iso(row['run_at'])}). This is how retry backoff, "
                f"`enqueue_at` and durable sleep are implemented — nothing is "
                f"wrong."
            )
            # A debounced row is deferred for a reason the operator can ACT
            # on, unlike backoff: the wait is being pushed out by producers
            # that are still enqueuing, so "it has been queued for ten
            # minutes" is the feature working. Say which key, and say what
            # bounds it — an uncapped window can be deferred indefinitely,
            # and that is the one case where the answer is "look at the
            # producers", not "wait".
            # `attempts == 0` is jorb_debounce_idx's predicate: a retried
            # debounced job is queued and deferred by BACKOFF, not by a
            # collapse window that closed at its first claim, and telling an
            # operator that producers are pushing it out would be a lie.
            #
            # DEFENCE IN DEPTH now rather than the only thing standing between
            # the operator and that lie: every statement that returns a row to
            # 'queued' NULLs debounce_key with it (db.REQUEUE_CLEARS_KEYS), so
            # a requeued row does not carry the key here to be misread in the
            # first place. Kept because this reads a row, not a statement --
            # a hand-written UPDATE, a row from before that rule, or a fifth
            # requeue path that forgets it all arrive here looking exactly the
            # same, and the cost of the guard is one comparison.
            if row["debounce_key"] and row["attempts"] == 0:
                capped = _iso(row["debounce_deadline_at"])
                details["debounce_key"] = row["debounce_key"]
                details["debounce_deadline_at"] = capped or "none"
                summary += (
                    f" This job is DEBOUNCED on key {row['debounce_key']!r}: "
                    f"every duplicate enqueue of that key moves run_at "
                    f"further out and replaces this row's arguments, so it "
                    f"fires once the burst stops"
                )
                summary += (
                    f" — and no later than {capped}, its cap."
                    if capped
                    else ", and nothing caps that — an unbroken stream of "
                    "producers can defer it indefinitely."
                )
            return ("deferred", summary, details)

        control = await self.db.query_one(
            """
            SELECT paused, max_active_jobs, rate_limit, rate_period_seconds,
                   lane_limits, circuit_failure_threshold, updated_at
              FROM jorb_queue WHERE name = $1
            """,
            queue,
        )
        # No control row is the common case and means unpaused/unlimited.
        paused = bool(control["paused"]) if control else False
        max_active_jobs = control["max_active_jobs"] if control else None
        rate_limit = control["rate_limit"] if control else None
        rate_period = float(control["rate_period_seconds"]) if control else 60.0
        # The LANE this job is in, and whether its queue counts by lane at
        # all. `lane_limits` on a queue with neither limit set re-scopes
        # nothing, so the two counts below stay queue-wide exactly as they
        # were -- the flag never turns a limit on.
        lane_limited = bool(control["lane_limits"]) if control else False
        lane = row["lane"]
        lane_name = f"lane {lane!r}" if lane is not None else "the NULL lane"

        if paused:
            return (
                "queue_paused",
                f"Queue {queue!r} is PAUSED: jorb_claim returns without "
                f"looking at any row, for every claimer. Resume it with "
                f"`hyper jobs queues resume {queue}`.",
                {
                    "queue": queue,
                    "paused": True,
                    "paused_since": _iso(control["updated_at"]) if control else None,
                },
            )

        # One pass over the registry, which holds one row per worker process:
        # how many are live on this queue, the highest ceiling among them, and
        # how many of them would accept THIS job's priority, capability and pin.
        fleet = await self.db.query_one(
            """
            SELECT count(*)                                   AS live,
                   max(priority_ceiling)                              AS live_priority_ceiling,
                   count(*) FILTER (WHERE priority_ceiling >= $3)     AS at_priority,
                   count(*) FILTER (
                       WHERE $4::text IS NULL OR $4 = ANY(capabilities)
                   )                                          AS capable,
                   count(*) FILTER (
                       WHERE $5::text IS NULL OR app_version = $5
                   )                                          AS versioned
              FROM jorb_worker
             WHERE queue = $1
               AND shutdown_at IS NULL
               AND last_seen_at > now() - make_interval(secs => $2)
            """,
            queue,
            stale_after_seconds,
            row["priority"],
            row["capability"],
            row["app_version"],
        )
        live = fleet["live"] or 0

        if live == 0:
            return (
                "no_live_workers",
                f"No live worker is on queue {queue!r} at all, so nothing is "
                f"calling jorb_claim for it. Start one with "
                f"`hyper jobs worker --queue {queue}`, and check `hyper jobs workers list` for "
                f"workers that registered and stopped heartbeating.",
                {
                    "queue": queue,
                    "workers_live": 0,
                    "liveness_grace_seconds": stale_after_seconds,
                },
            )

        if fleet["at_priority"] == 0:
            # The platform's quietest failure: the row is perfectly healthy
            # and every live worker is blind to it. Only reachable because
            # jorb_worker.priority_ceiling is published at registration.
            return (
                "above_worker_ceiling",
                f"This job's priority is {row['priority']}, above the ceiling of "
                f"EVERY live worker on {queue!r} (highest is "
                f"{fleet['live_priority_ceiling']}) — jorb_claim admits only "
                f"priority <= the claiming worker's --priority-ceiling, so every one of "
                f"the {live} live worker(s) is blind to it. Lower the job "
                f"(`hyper jobs jobs set-priority`) or run a worker with a "
                f"higher --priority-ceiling. Remember lower priority = more urgent.",
                {
                    "priority": row["priority"],
                    "live_priority_ceiling": fleet["live_priority_ceiling"],
                    "workers_live": live,
                    "workers_at_or_above_prio": 0,
                },
            )

        if row["capability"] is not None and fleet["capable"] == 0:
            advertised = await self.db.query_val(
                """
                SELECT coalesce(array_agg(DISTINCT c ORDER BY c), '{}')
                  FROM (
                    SELECT unnest(capabilities) AS c
                      FROM jorb_worker
                     WHERE queue = $1
                       AND shutdown_at IS NULL
                       AND last_seen_at > now() - make_interval(secs => $2)
                     LIMIT $3
                  ) s
                """,
                queue,
                stale_after_seconds,
                EXPLAIN_CAPABILITY_LIMIT,
            )
            advertised = list(advertised or [])
            return (
                "capability_unmet",
                f"This job requires capability {row['capability']!r} and none "
                f"of the {live} live worker(s) on {queue!r} advertises it "
                f"(they advertise: "
                f"{', '.join(advertised) if advertised else 'nothing'}). "
                f"Start a worker with `hyper jobs worker --queue {queue} --capabilities "
                f"{row['capability']}`.",
                {
                    "capability": row["capability"],
                    "workers_live": live,
                    "workers_with_capability": 0,
                    "advertised_capabilities": advertised,
                },
            )

        if row["app_version"] is not None and fleet["versioned"] == 0:
            # Third in the same order the sweep uses, so a job that is both
            # above the ceiling and pinned to a dead build gets the ceiling
            # answer from BOTH verbs (see UNCLAIMABLE_REASONS).
            #
            # The versions the fleet DOES advertise are the actionable half:
            # 'v3, v4' says the deploy moved past this job, and 'nothing' says
            # no worker here was started with --app-version at all -- which
            # are different mistakes with different fixes.
            advertised_versions = await self.db.query_val(
                """
                SELECT coalesce(array_agg(DISTINCT v ORDER BY v), '{}')
                  FROM (
                    SELECT app_version AS v
                      FROM jorb_worker
                     WHERE queue = $1
                       AND shutdown_at IS NULL
                       AND last_seen_at > now() - make_interval(secs => $2)
                       AND app_version IS NOT NULL
                     LIMIT $3
                  ) s
                """,
                queue,
                stale_after_seconds,
                EXPLAIN_CAPABILITY_LIMIT,
            )
            advertised_versions = list(advertised_versions or [])
            return (
                "app_version_unmet",
                f"This job is PINNED to app version {row['app_version']!r} and "
                f"none of the {live} live worker(s) on {queue!r} advertises it "
                f"(they advertise: "
                f"{', '.join(advertised_versions) if advertised_versions else 'nothing'})"
                f" — jorb_claim admits a pinned job only to a worker running "
                f"the SAME version, so it stays queued, never fails and never "
                f"reaches the dead letters. Start a worker with `hyper jobs worker --queue {queue} "
                f"--app-version {row['app_version']}`, or repin the job: "
                f"`hyper jobs jobs set-app-version {row['id']} "
                f"[VERSION|--clear]`.",
                {
                    "app_version": row["app_version"],
                    "workers_live": live,
                    "workers_with_app_version": 0,
                    "advertised_app_versions": advertised_versions,
                },
            )

        if max_active_jobs is not None:
            # The same count jorb_claim takes under the queue lock -- and on a
            # lane-limited queue that count is scoped to THIS JOB'S LANE,
            # because that is the only count that can decline this row. The
            # queue-wide total is irrelevant there and reporting it would send
            # the operator to raise a cap that is not the one binding.
            inflight = await self.db.query_val(
                f"""
                SELECT count(*) FROM jorb
                 WHERE queue = $1 AND state IN ({IN_FLIGHT_STATES_SQL})
                   AND (NOT $2 OR lane IS NOT DISTINCT FROM $3)
                """,
                queue,
                lane_limited,
                lane,
            )
            if max_active_jobs <= inflight:
                scope = (
                    f"{lane_name} of queue {queue!r}"
                    if lane_limited
                    else (f"Queue {queue!r}")
                )
                return (
                    "queue_at_max_active_jobs",
                    f"{scope} is at its concurrency cap: "
                    f"{inflight} job(s) claimed or running against a cap of "
                    f"{max_active_jobs}"
                    + (
                        " — this queue counts its limits PER lane, so "
                        "other lanes keep draining and only this one is "
                        "held back"
                        if lane_limited
                        else ""
                    )
                    + f". This job is admitted as soon as one "
                    f"of them finishes; raise the cap with "
                    f"`hyper jobs queues limits {queue} --max-active-jobs N`.",
                    {
                        "queue": queue,
                        "max_active_jobs": max_active_jobs,
                        "inflight": inflight,
                        "lane_limits": lane_limited,
                        "lane": lane,
                    },
                )

        if rate_limit is not None:
            # Admissions, not starts: jorb_claim counts claimed_at, because
            # `started` is written after the claim commits (see jorb.claimed_at).
            # Per lane on a lane-limited queue, for the reason above.
            admissions = await self.db.query_val(
                """
                SELECT count(*) FROM jorb
                 WHERE queue = $1
                   AND claimed_at > now() - make_interval(secs => $2)
                   AND (NOT $3 OR lane IS NOT DISTINCT FROM $4)
                """,
                queue,
                rate_period,
                lane_limited,
                lane,
            )
            if rate_limit <= admissions:
                scope = (
                    f"{lane_name} of queue {queue!r}"
                    if lane_limited
                    else (f"Queue {queue!r}")
                )
                return (
                    "rate_limited",
                    f"{scope} is rate limited: {admissions} job(s) "
                    f"admitted in the last {rate_period:g}s against a limit of "
                    f"{rate_limit}"
                    + (
                        " — this queue counts its limits PER lane, so "
                        "every other lane has its own window"
                        if lane_limited
                        else ""
                    )
                    + ". Claims resume as the window rolls forward; "
                    f"change it with `hyper jobs queues limits {queue} "
                    f"--rate-limit N`.",
                    {
                        "queue": queue,
                        "rate_limit": rate_limit,
                        "rate_period_seconds": rate_period,
                        "recent_admissions": admissions,
                        "lane_limits": lane_limited,
                        "lane": lane,
                    },
                )

        # The circuit breaker, read only where jorb_claim reads it: on a queue
        # whose breaker is on. A held row is not refused and not failing -- it
        # waits for the recovery window, then for one probe of its class.
        if control is not None and control["circuit_failure_threshold"] is not None:
            circuit = await self.db.query_one(
                db.CIRCUIT_OF_CLASS_SQL, queue, row["job_name"]
            )
            if circuit is not None and circuit["holding"]:
                probing = circuit["state"] == "half_open"
                window = circuit["failure_window_seconds"]
                how = (
                    f"failed {circuit['failure_count']} time(s) in a row"
                    if window is None
                    else f"failed {circuit['failure_threshold']} time(s) within "
                    f"{window}s"
                )
                summary = (
                    f"Held by the circuit breaker: {row['job_name']} on "
                    f"{queue!r} {how} and its circuit is "
                    + (
                        f"half-open, with job {circuit['probe_job_id']} running "
                        f"as the probe (lease until {_iso(circuit['probe_expires_at'])}"
                        f"). Its success closes the circuit and releases this job."
                        if probing
                        else f"open until {_iso(circuit['recovers_at'])}, when "
                        f"one claim takes a probe."
                    )
                    + " Nothing is lost: held jobs are never dead-lettered. "
                    f"`hyper jobs circuits reset {queue} "
                    f"{row['job_name']}` closes it by hand."
                )
                return (
                    "circuit_open",
                    summary,
                    {
                        "queue": queue,
                        "job_name": row["job_name"],
                        "circuit_state": circuit["state"],
                        "failure_count": circuit["failure_count"],
                        "failure_window_seconds": window,
                        "opened_at": _iso(circuit["opened_at"]),
                        "recovers_at": _iso(circuit["recovers_at"]),
                        "probe_job_id": circuit["probe_job_id"],
                        "probe_expires_at": _iso(circuit["probe_expires_at"]),
                    },
                )

        # Nothing declines it. How soon it runs is its position in claim
        # order (ORDER BY priority, run_at), counted through jorb_claim_idx and
        # bounded -- the row comparison is exactly that index's leading
        # columns, and the LIMIT stops the count at a queue depth no operator
        # needs counted exactly.
        #
        # Every claimable row on the queue counts, including ones THIS job's
        # claimer could not take (a capability it lacks, a priority above its
        # ceiling): claim order is a property of the queue, but which rows a
        # given worker may take is a property of that worker, and a number
        # computed for one worker would be wrong for the fleet.
        ahead = await self.db.query_val(
            """
            SELECT count(*) FROM (
                SELECT 1 FROM jorb
                 WHERE queue = $1
                   AND state = 'queued'
                   AND run_at <= now()
                   AND (priority, run_at) < ($2, $3)
                 LIMIT $4
            ) q
            """,
            queue,
            row["priority"],
            row["run_at"],
            EXPLAIN_AHEAD_LIMIT,
        )
        capped = ahead >= EXPLAIN_AHEAD_LIMIT
        serialised = max_active_jobs is not None or rate_limit is not None
        position = (
            "it is next in claim order"
            if ahead == 0
            else f"{ahead}{'+' if capped else ''} claimable job(s) sort ahead of it"
        )
        return (
            "claimable",
            f"Nothing is blocking it: this job is claimable RIGHT NOW on "
            f"{queue!r} ({live} live worker(s)), and {position}. If it is "
            f"still sitting here, the fleet is behind — check "
            f"`hyper jobs stats` and `hyper jobs doctor`.",
            {
                "queue": queue,
                "workers_live": live,
                "jobs_ahead": ahead,
                "jobs_ahead_capped": capped,
                # Claims on a controlled queue serialise on an advisory lock
                # and can also lose a row to SKIP LOCKED. Neither is a reason
                # (see EXPLAIN_REASONS), but both are why a claimable job on
                # such a queue can take a poll or two longer than one here.
                "queue_serialised": serialised,
                # Which lane this row would be admitted into, and whether
                # anything counts by lane -- reported even when nothing is
                # blocking, because "lane_limits is off" is the answer to
                # "why is one tenant still starving the others?".
                "lane_limits": lane_limited,
                "lane": lane,
            },
        )

    async def unclaimable_jobs(
        self,
        stale_after_seconds: float | None = None,
        scan_limit: int = UNCLAIMABLE_SCAN_LIMIT,
        sample_limit: int = UNCLAIMABLE_SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        """Every job no live worker on its queue could ever claim, per queue.

        `explain_job` answers this for ONE job an operator already suspects.
        This is the sweep: the same conditions, asked of the whole fleet
        at once, so the condition can be FOUND rather than confirmed. It is
        the platform's quietest failure -- a job above every live worker's
        ceiling, wanting a capability none of them advertises, or pinned to an
        app_version none of them runs, stays 'queued' forever. It never fails,
        never retries, never reaches the dead letters, and every other health signal
        (queue depth, worker liveness, throughput) reads normal while it sits
        there.

        THE CAUSES ARE :data:`UNCLAIMABLE_REASONS`, all of them
        :data:`EXPLAIN_REASONS` keys, and they are made DISJOINT here in the
        order that tuple declares -- which is the order `explain_job`
        headlines them: a job that is above the ceiling AND wants an
        unadvertised capability AND is pinned to a dead build is counted only
        under `above_worker_ceiling`. Two verbs that disagreed about which
        cause a job has would send the operator to the wrong remedy.

        A QUEUE WITH NO LIVE WORKERS IS DELIBERATELY NOT REPORTED. It cannot
        be: "no live worker could claim it" is trivially true of every job on
        such a queue, so including them would make this check restate the
        worker check for every idle queue in the install, and drown the
        condition it exists to find. The two are also different remedies --
        "nothing is running" is fixed by starting a worker, "workers are
        running and blind to this work" is fixed by changing what they accept
        -- and the platform already reports the first one twice (doctor's
        `workers` check, and `no_live_workers` from `jobs why`). This verb
        answers the question neither of those can: the fleet is up, and the
        work is still invisible to it. The `fleet` CTE below is what enforces
        it -- a queue with no live rows produces no group, so it never
        reaches the job table at all.

        Cost: bounded, and it never scans the job table. Live workers come
        from ``jorb_worker_live_idx``; each cause is then one LATERAL per
        queue-with-workers, stopping at `scan_limit` rows, and EVERY ARM IS
        ANSWERED FROM AN INDEX -- which this runs on the /metrics scrape timer
        (``hyperdjango_jobs_unclaimable``), not only on demand, so
        pyjobby_tests/test_metrics_scrape_cost.py plans all three.
        The ceiling arm rides ``jorb_claim_idx (queue, priority, run_at) WHERE
        state = 'queued'`` as a pure range scan (priority > ceiling is that
        index's second column), so it reads only rows it returns. The
        capability arm rides ``jorb_capability_idx``, partial on the
        capability-bearing queued rows, and the app_version arm rides
        ``jorb_app_version_idx``, partial on the pinned ones: both start from
        "the rows that carry the column at all", which on the overwhelmingly
        common install is none, and both are physically empty in a deployment
        that uses neither feature. The capability arm used to have no index
        and walked the queue's whole claimable slice to return zero -- 300k
        rows read per scrape, growing with the backlog.

        Args:
            stale_after_seconds: heartbeat age past which a worker is not
                counted as live (default: 60), matching `list_workers`
            scan_limit: most jobs counted per queue per cause
            sample_limit: most job ids named per queue per cause

        Returns:
            One record per (queue, cause) with at least one job, ordered by
            queue then cause::

                {queue, reason, count, count_capped, workers_live,
                 sample_job_ids, details}

            `details` carries the numbers the remedy needs, under the same
            keys `explain_job` uses for the same facts. Empty list is the
            healthy answer.
        """
        rows = await self.db.query(
            UNCLAIMABLE_JOBS_SQL,
            self._grace(stale_after_seconds),
            scan_limit,
            sample_limit,
            list(UNCLAIMABLE_REASONS),
        )
        report: list[dict[str, Any]] = []
        for row in rows:
            reason: str = row["reason"]
            if reason == "above_worker_ceiling":
                details: dict[str, Any] = {
                    "live_priority_ceiling": row["live_priority_ceiling"],
                    "lowest_blocked_prio": row["lowest_priority"],
                    "highest_blocked_prio": row["highest_priority"],
                }
            elif reason == "app_version_unmet":
                # Same keys `explain_job` uses for the same facts, so a doctor
                # line and a `jobs why --json` answer read alike.
                details = {
                    "missing_app_versions": list(row["missing_versions"] or []),
                    "advertised_app_versions": list(row["versions"] or []),
                }
            else:
                details = {
                    "missing_capabilities": list(row["missing_caps"] or []),
                    "advertised_capabilities": list(row["advertised"] or []),
                }
            count: int = row["blocked_count"]
            report.append(
                {
                    "queue": row["queue"],
                    "reason": reason,
                    "count": count,
                    "count_capped": count >= scan_limit,
                    "workers_live": row["workers_live"],
                    "sample_job_ids": list(row["sample_job_ids"] or []),
                    "details": details,
                }
            )
        return report

    # =========================================================================
    # One job's verbs (hyperdjango.jobs.operating): each answers its outcome
    # (.to_json() for the wire) and refuses by name -- JobNotFound (404),
    # OperatingRefused naming the state (400) -- never a status a caller has
    # to read to learn nothing happened.
    # =========================================================================

    async def retry_job(
        self, job_id: int, *, actor: Actor, reason: str | None = None
    ) -> operating.RequeueOutcome:
        """Requeue a dead-lettered or cancelled job, keeping its id and its
        checkpoints, with a fresh error budget (``operating.retry_job``)."""
        return await operating.retry_job(self.db, job_id, actor=actor, reason=reason)

    async def retry_jobs(
        self, job_ids: Sequence[int], *, actor: Actor, reason: str | None = None
    ) -> operating.ManyOutcome:
        """:meth:`retry_job` over ``job_ids`` as one statement
        (``operating.retry_jobs``): each outcome in the order asked, each
        refusal kept beside them."""
        return await operating.retry_jobs(self.db, job_ids, actor=actor, reason=reason)

    async def retry_dead_letter(
        self, job_id: int, *, actor: Actor, reason: str | None = None
    ) -> operating.RequeueOutcome:
        """Requeue one dead-lettered job by id (``operating.retry_dead_letter``):
        a job that is not dead-lettered is refused by name."""
        return await operating.retry_dead_letter(
            self.db, job_id, actor=actor, reason=reason
        )

    async def cancel_job(
        self, job_id: int, *, actor: Actor, reason: str | None = None
    ) -> operating.CancelOutcome:
        """Cancel a job wherever it is in its life: a queued or waiting one
        outright, a claimed or running one asked to stop
        (``operating.cancel_job``)."""
        return await operating.cancel_job(self.db, job_id, actor=actor, reason=reason)

    async def cancel_jobs(
        self, job_ids: Sequence[int], *, actor: Actor, reason: str | None = None
    ) -> operating.ManyOutcome:
        """:meth:`cancel_job` over ``job_ids`` as one statement
        (``operating.cancel_jobs``): each outcome in the order asked, each
        refusal kept beside them."""
        return await operating.cancel_jobs(self.db, job_ids, actor=actor, reason=reason)

    async def delete_job(self, job_id: int) -> operating.DeleteOutcome:
        """Delete a job for good, with its history (``operating.delete_job``)."""
        return await operating.delete_job(self.db, job_id)

    async def set_priority(
        self,
        job_id: int,
        priority: int,
        *,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.EditOutcome:
        """Re-prioritise a job that has not been claimed yet
        (``operating.set_priority``: a ``priority_set`` edit in its history,
        naming ``actor``). Refuses a priority above this deployment's worker
        ceiling for the same reason enqueue does -- a job no worker will claim
        is a silent black hole (see validate_priority)."""
        validate_priority(priority, self.priority_ceiling)
        return await operating.set_priority(
            self.db, job_id, priority, actor=actor, reason=reason
        )

    async def update_job_app_version(
        self,
        job_id: int,
        app_version: str | None,
        *,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.EditOutcome:
        """Re-pin (``None``: unpin) a job that has not been claimed yet
        (``operating.set_app_version`` over ``db.update_job_app_version``, the
        verb ``JobClient`` calls too, so the two cannot validate differently
        or guard on different states): an ``app_version_set`` edit in its
        history, naming ``actor``."""
        return await operating.set_app_version(
            self.db, job_id, app_version, actor=actor, reason=reason
        )

    async def delete_jobs(
        self,
        queue: str | None = None,
        state: str | Sequence[str] | None = None,
        not_updated_for_days: int | None = None,
    ) -> int:
        """
        Bulk delete jobs matching criteria.

        WARNING: This permanently deletes jobs. Use with caution.

        Args:
            queue: Only delete jobs in this queue
            state: Only delete jobs in this state, or in any of these states
            not_updated_for_days: Only delete jobs whose last state change was
                more than N days ago (quiesced work -- the filter is on
                `updated_at`, not on when the job was created)

        Returns:
            Number of jobs deleted
        """
        where_clauses = []
        params: list[Any] = []
        param_idx = 1

        if queue:
            where_clauses.append(f"queue = ${param_idx}")
            params.append(queue)
            param_idx += 1

        if state is not None:
            # One state or several, in one parameter shape each: `= ANY(...)`
            # for a list keeps the caller from having to build a predicate,
            # and the enum cast is what makes an unknown label an error here
            # instead of a silent no-match.
            if isinstance(state, str):
                where_clauses.append(f"state = ${param_idx}")
                params.append(state)
            else:
                where_clauses.append(f"state = ANY(${param_idx}::text[])")
                params.append(list(state))
            param_idx += 1

        if not_updated_for_days:
            where_clauses.append(f"updated_at < (now() - ${param_idx}::interval)")
            params.append(timedelta(days=not_updated_for_days))
            param_idx += 1

        if not where_clauses:
            raise ValueError(
                "Must specify at least one filter (queue, state, or "
                "not_updated_for_days)"
            )

        where_sql = "WHERE " + " AND ".join(where_clauses)

        return await self.db.execute(f"DELETE FROM jorb {where_sql}", *params)

    # =========================================================================
    # Queue Management
    # =========================================================================

    async def list_queues(self) -> list[dict[str, Any]]:
        """
        List all queues: every queue with jobs plus every jorb_queue
        control row, with paused/limit settings alongside.

        Returns:
            List of dicts with name, paused, max_active_jobs, rate_limit,
            rate_period_seconds, lane_limits (control fields are
            defaults when no jorb_queue row exists).
        """
        records = await self.db.query("""
            SELECT COALESCE(j.queue, q.name) AS name,
                   COALESCE(q.paused, FALSE) AS paused,
                   q.max_active_jobs,
                   q.rate_limit,
                   COALESCE(q.rate_period_seconds, 60) AS rate_period_seconds,
                   COALESCE(q.lane_limits, FALSE) AS lane_limits,
                   q.max_pending_per_owner,
                   q.circuit_failure_threshold,
                   q.circuit_failure_window_seconds,
                   COALESCE(q.circuit_recovery_seconds, 60) AS circuit_recovery_seconds,
                   COALESCE(q.circuit_probe_lease_seconds, 300)
                       AS circuit_probe_lease_seconds
            FROM (SELECT DISTINCT queue FROM jorb) j
            FULL OUTER JOIN jorb_queue q ON q.name = j.queue
            ORDER BY 1
        """)
        return records

    async def queue_stats(self, queue: str | None = None) -> list[dict[str, Any]]:
        """
        Get statistics for queues, joined with the jorb_queue control plane
        so operators see paused/limits alongside depths.

        The counts come from :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL`, the one home
        for what they mean: live states counted exactly, finished/dead-lettered/
        cancelled within the LAST HOUR (recent activity, not an all-time
        audit — the all-time count grows with the install's whole history and
        belongs to SQL), and 'queued' = claimable NOW with deferred jobs
        reported separately as 'scheduled'. backlog_oldest_age_seconds covers
        those same RUNNABLE rows only: a job deferred to next week is
        deliberately not old.

        Args:
            queue: Specific queue name, or None for all queues

        Returns:
            List of queue statistics dictionaries
        """
        records = await self.db.query(db.QUEUE_STATS_SQL, timedelta(hours=1), queue)
        ages = await self.db.query(ADMIN_BACKLOG_OLDEST_AGE_SQL, queue)

        # Aggregate by queue
        queue_stats_map: dict[str, QueueStats] = {}

        for r in records:
            q = r["queue"]
            if q not in queue_stats_map:
                queue_stats_map[q] = QueueStats(queue=q)

            stats = queue_stats_map[q]
            state = r["state"]
            count = r["n"]

            if state == "queued":
                stats.queued = count
            elif state == "scheduled":
                stats.scheduled = count
            elif state == "claimed":
                stats.claimed = count
            elif state == "running":
                stats.running = count
            elif state == "waiting":
                stats.waiting = count
            elif state == "finished":
                stats.finished = count
            elif state == "dead_lettered":
                stats.dead_lettered = count
            elif state == "cancelled":
                stats.cancelled = count
            elif state == "skipped":
                stats.skipped = count

            stats.total += count

        for a in ages:
            stats = queue_stats_map.setdefault(a["queue"], QueueStats(queue=a["queue"]))
            stats.backlog_oldest_age_seconds = a["backlog_oldest_age_seconds"]

        # Merge in the control plane (a control row without jobs still shows)
        control_where = "WHERE name = $1" if queue else ""
        control_args = [queue] if queue else []
        controls = await self.db.query(
            f"SELECT * FROM jorb_queue {control_where} ORDER BY name", *control_args
        )
        for c in controls:
            stats = queue_stats_map.setdefault(c["name"], QueueStats(queue=c["name"]))
            stats.paused = c["paused"]
            stats.max_active_jobs = c["max_active_jobs"]
            stats.rate_limit = c["rate_limit"]
            stats.rate_period_seconds = c["rate_period_seconds"]
            stats.lane_limits = c["lane_limits"]
            stats.max_pending_per_owner = c["max_pending_per_owner"]
            stats.circuit_failure_threshold = c["circuit_failure_threshold"]
            stats.circuit_failure_window_seconds = c["circuit_failure_window_seconds"]
            stats.circuit_recovery_seconds = c["circuit_recovery_seconds"]
            stats.circuit_probe_lease_seconds = c["circuit_probe_lease_seconds"]

        return [queue_stats_map[name].to_json() for name in sorted(queue_stats_map)]

    async def purge_queue(
        self,
        queue: str,
        states: Sequence[str] = PURGE_QUEUE_STATES,
        not_updated_for_days: int | None = None,
    ) -> int:
        """
        Purge (delete) jobs from a queue: the verb `JobClient.purge_queue` and
        `dead-letters purge` name the same way (`clear` is the DAG verb that
        re-runs work).

        Args:
            queue: Queue name to purge
            states: Which states to purge (default: queued and waiting -- see
                PURGE_QUEUE_STATES; deleting live claimed/running work is an
                explicit choice, never the default)
            not_updated_for_days: Only purge jobs quiesced this long (no state
                change for N days)

        Returns:
            Number of jobs deleted
        """
        return await self.delete_jobs(
            queue=queue, state=states, not_updated_for_days=not_updated_for_days
        )

    # =========================================================================
    # Queue Control Plane (jorb_queue: pause / concurrency / rate limits)
    # =========================================================================

    @staticmethod
    def _queue_control_dict(record: Row) -> dict[str, Any]:
        for key in ("created_at", "updated_at"):
            if record.get(key):
                record[key] = record[key].isoformat()
        return record

    async def list_queue_controls(self) -> list[dict[str, Any]]:
        """
        List all jorb_queue control rows.

        Queues without a row are unpaused/unlimited (defaults).

        Returns:
            List of control dictionaries
        """
        records = await self.db.query(db.QUEUE_CONTROLS_SQL)
        return [AdminAPI._queue_control_dict(r) for r in records]

    async def get_queue_control(self, name: str) -> dict[str, Any] | None:
        """
        Get the control row for one queue.

        Args:
            name: Queue name

        Returns:
            Control dictionary, or None when no row exists (defaults apply)
        """
        record = await self.db.query_one(
            "SELECT * FROM jorb_queue WHERE name = $1", name
        )
        return AdminAPI._queue_control_dict(record) if record else None

    async def set_queue_control(
        self,
        name: str,
        *,
        paused: bool | None = None,
        max_active_jobs: int | None | Unset = UNSET,
        rate_limit: int | None | Unset = UNSET,
        rate_period_seconds: float | None = None,
        lane_limits: bool | None = None,
        max_pending_per_owner: int | None | Unset = UNSET,
        circuit_failure_threshold: int | None | Unset = UNSET,
        circuit_failure_window_seconds: int | None | Unset = UNSET,
        circuit_recovery_seconds: float | None = None,
        circuit_probe_lease_seconds: float | None = None,
    ) -> QueueControlOutcome:
        """
        Upsert the jorb_queue control row, updating only the provided
        fields. The worker's claim statement enforces these live.

        Args:
            name: Queue name
            paused: Pause (True) / resume (False); None leaves it alone
            max_active_jobs: Claimed+running cap; None means unlimited
                (pass explicitly to clear); omit to leave alone. Must be
                positive.
            rate_limit: Max starts per rate period; None means unlimited
                (pass explicitly to clear); omit to leave alone. Must be
                positive.
            rate_period_seconds: Rate window in seconds (positive); None
                leaves it alone
            lane_limits: Count the two limits above PER
                jorb.lane instead of per queue; None leaves it
                alone. It re-scopes the limits and adds none of its own, so
                turning it on for a queue with neither limit set changes
                nothing.
            max_pending_per_owner: Most live jobs one jorb.owner may have
                on the queue, decided at enqueue; None means no limit (pass
                explicitly to clear); omit to leave alone. Must be positive.
            circuit_failure_threshold: Failed attempts of one job_name that
                open its circuit (in a row, or inside the failure window);
                None turns the breaker off (pass explicitly); omit to leave
                alone. Must be positive.
            circuit_failure_window_seconds: Count those failures in a
                ROLLING window of this many seconds, successes between them
                notwithstanding; None means consecutive counting (pass
                explicitly to clear); omit to leave alone. Must be positive.
            circuit_recovery_seconds: How long an open circuit holds its
                class before one claim probes it; None leaves it alone.
            circuit_probe_lease_seconds: How long a probe holds the circuit
                before a lost one lapses; None leaves it alone.

        Returns:
            The queue's controls after (``QueueControlOutcome``)

        Raises:
            ValueError: a non-positive max_active_jobs, rate_limit, rate
                period, max_pending_per_owner, threshold, failure window or
                probe lease, a negative recovery window
        """
        mc: int | None = None if isinstance(max_active_jobs, Unset) else max_active_jobs
        rl: int | None = None if isinstance(rate_limit, Unset) else rate_limit
        set_mc = not isinstance(max_active_jobs, Unset)
        set_rl = not isinstance(rate_limit, Unset)
        mpo: int | None = (
            None if isinstance(max_pending_per_owner, Unset) else max_pending_per_owner
        )
        set_mpo = not isinstance(max_pending_per_owner, Unset)
        cft: int | None = (
            None
            if isinstance(circuit_failure_threshold, Unset)
            else circuit_failure_threshold
        )
        set_cft = not isinstance(circuit_failure_threshold, Unset)
        cfw: int | None = (
            None
            if isinstance(circuit_failure_window_seconds, Unset)
            else circuit_failure_window_seconds
        )
        set_cfw = not isinstance(circuit_failure_window_seconds, Unset)
        # No limit is None (stored NULL: the claim takes no lock); 0 is not a
        # second spelling of "stop" -- pausing is.
        if mc is not None and mc <= 0:
            raise ValueError(
                f"max_active_jobs must be a positive number of jobs, got {mc!r}: "
                "pass None for no limit (pause the queue to stop its claims)"
            )
        if rl is not None and rl <= 0:
            raise ValueError(
                f"rate_limit must be a positive number of starts, got {rl!r}: "
                "pass None for no limit (pause the queue to stop its claims)"
            )
        if rate_period_seconds is not None and rate_period_seconds <= 0:
            raise ValueError(
                f"rate_period_seconds must be positive, got {rate_period_seconds!r}"
            )
        if mpo is not None and mpo <= 0:
            raise ValueError(
                f"max_pending_per_owner must be a positive number of jobs, got "
                f"{mpo!r}: pass None for no limit"
            )
        # Off is None (stored NULL: the one value jorb_claim reads to keep the
        # breaker-free claim); 0 is not a second spelling of it.
        if cft is not None and cft <= 0:
            raise ValueError(
                f"circuit_failure_threshold must be a positive number of "
                f"failures, or None for no breaker, got {cft!r}"
            )
        if cfw is not None and cfw <= 0:
            raise ValueError(
                f"circuit_failure_window_seconds must be a positive number of "
                f"seconds, got {cfw!r}: pass None to count consecutive failures"
            )
        if circuit_recovery_seconds is not None and circuit_recovery_seconds < 0:
            raise ValueError(
                f"circuit_recovery_seconds must be >= 0, got {circuit_recovery_seconds!r}"
            )
        if circuit_probe_lease_seconds is not None and circuit_probe_lease_seconds <= 0:
            raise ValueError(
                f"circuit_probe_lease_seconds must be positive, got "
                f"{circuit_probe_lease_seconds!r}"
            )

        record = await self.db.query_one(
            """
            INSERT INTO jorb_queue
                (name, paused, max_active_jobs, rate_limit, rate_period_seconds,
                 lane_limits, max_pending_per_owner,
                 circuit_failure_threshold, circuit_recovery_seconds,
                 circuit_probe_lease_seconds, circuit_failure_window_seconds)
            VALUES ($1, COALESCE($2, FALSE), $3, $4, COALESCE($5, 60),
                    COALESCE($8, FALSE), $9, $11, COALESCE($13, 60),
                    COALESCE($14, 300), $15)
            ON CONFLICT (name) DO UPDATE SET
                paused = COALESCE($2, jorb_queue.paused),
                max_active_jobs = CASE WHEN $6 THEN $3
                                       ELSE jorb_queue.max_active_jobs END,
                rate_limit = CASE WHEN $7 THEN $4
                                  ELSE jorb_queue.rate_limit END,
                rate_period_seconds =
                    COALESCE($5, jorb_queue.rate_period_seconds),
                lane_limits = COALESCE($8, jorb_queue.lane_limits),
                max_pending_per_owner = CASE WHEN $10 THEN $9
                                    ELSE jorb_queue.max_pending_per_owner END,
                circuit_failure_threshold = CASE WHEN $12 THEN $11
                                    ELSE jorb_queue.circuit_failure_threshold END,
                circuit_recovery_seconds =
                    COALESCE($13, jorb_queue.circuit_recovery_seconds),
                circuit_probe_lease_seconds =
                    COALESCE($14, jorb_queue.circuit_probe_lease_seconds),
                circuit_failure_window_seconds = CASE WHEN $16 THEN $15
                                ELSE jorb_queue.circuit_failure_window_seconds END,
                updated_at = now()
            RETURNING *
            """,
            name,
            paused,
            mc,
            rl,
            rate_period_seconds,
            set_mc,
            set_rl,
            lane_limits,
            mpo,
            set_mpo,
            cft,
            set_cft,
            circuit_recovery_seconds,
            circuit_probe_lease_seconds,
            cfw,
            set_cfw,
        )
        return QueueControlOutcome.from_row(record)

    # =========================================================================
    # Per-owner pending work and circuit breakers
    # =========================================================================

    async def pending_for_owner(self, queue: str, owner: str) -> dict[str, Any]:
        """One owner's live jobs on one queue, beside the queue's limit.

        Returns:
            {"queue", "owner", "pending", "limit"} -- ``limit`` None when the
            queue sets no max_pending_per_owner.
        """
        pending: int = await self.db.query_val(db.PENDING_FOR_OWNER_SQL, queue, owner)
        limit: int | None = await self.db.query_val(
            "SELECT max_pending_per_owner FROM jorb_queue WHERE name = $1", queue
        )
        return {"queue": queue, "owner": owner, "pending": pending, "limit": limit}

    async def list_circuits(
        self, queue: str | None = None, *, include_closed: bool = True
    ) -> list[dict[str, Any]]:
        """Every circuit breaker row (``jorb_circuit``), with whether it is
        holding its class's jobs right now and how many it holds.

        Args:
            queue: one queue's circuits, or None for every queue
            include_closed: False lists only open and half-open circuits

        Returns:
            One dict per circuit: queue, job_name, state, failure_count,
            last_failure_at, opened_at, probe_job_id, probe_expires_at,
            probes_taken, holding (the claim skips the class now),
            recovers_at (when an open circuit may next be probed), queued_jobs
            (the class's queued jobs, for a circuit that is not closed)
        """
        rows = await self.db.query(db.LIST_CIRCUITS_SQL, queue, include_closed)
        return [
            {
                key: value.isoformat() if isinstance(value, datetime) else value
                for key, value in row.items()
            }
            for row in rows
        ]

    async def reset_circuit(self, queue: str, job_name: str) -> CircuitReset:
        """Close one circuit by hand: its count to zero, any probe lease
        released, its held jobs claimable on the next claim. The operator's
        "the dependency is back, stop waiting". ``CircuitNotFound`` when the
        class has no circuit on the queue.
        """
        n = await self.db.execute(db.RESET_CIRCUIT_SQL, queue, job_name)
        if n == 0:
            raise CircuitNotFound(queue, job_name)
        return CircuitReset(queue=queue, job_name=job_name)

    async def pause_queue(self, name: str) -> QueueControlOutcome:
        """
        Pause a queue: workers stop claiming from it immediately.

        Args:
            name: Queue name

        Returns:
            The queue's controls after (``QueueControlOutcome``)
        """
        return await self.set_queue_control(name, paused=True)

    async def resume_queue(self, name: str) -> QueueControlOutcome:
        """
        Resume a paused queue.

        Args:
            name: Queue name

        Returns:
            The queue's controls after (``QueueControlOutcome``)
        """
        return await self.set_queue_control(name, paused=False)

    # =========================================================================
    # Worker Management
    # =========================================================================

    async def list_workers(
        self,
        stale_after_seconds: float | None = None,
        include_dead_for_seconds: float = 3600.0,
    ) -> list[dict[str, Any]]:
        """
        List workers from the jorb_worker registry: live workers plus
        recently-shut-down ones, with their currently claimed job (if any).

        A worker is live when shutdown_at IS NULL and its heartbeat
        (last_seen_at) is recent; heartbeats arrive every ~10s.

        `not_claiming` is the live worker that is nonetheless doing nothing:
        abandoned job threads fill its pool, so it refuses to claim while
        heartbeating perfectly. It is derived here rather than left to every
        caller because `live` alone reads as healthy, which is the whole
        problem -- see `job_thread_stats`.

        Args:
            stale_after_seconds: Heartbeat age past which a worker counts
                as stale rather than live (default: 60)
            include_dead_for_seconds: Show workers that shut down within
                this window (default: 3600)

        Returns:
            List of worker dictionaries
        """
        records = await self.db.query(
            f"""
            SELECT w.id, w.host, w.pid, w.queue, w.capabilities,
                   w.app_version, w.version,
                   w.started_at, w.last_seen_at, w.shutdown_at,
                   w.job_threads, w.job_threads_abandoned,
                   EXTRACT(EPOCH FROM (now() - w.last_seen_at))::float
                       AS last_seen_age_seconds,
                   (w.shutdown_at IS NULL
                    AND w.last_seen_at > now() - make_interval(secs => $1))
                       AS live,
                   (w.shutdown_at IS NULL
                    AND w.last_seen_at > now() - make_interval(secs => $1)
                    AND w.job_threads > 0
                    AND w.job_threads_abandoned >= w.job_threads)
                       AS not_claiming,
                   j.id AS current_job_id,
                   j.job_name AS current_job_name,
                   j.state AS current_job_state
            FROM jorb_worker w
            LEFT JOIN LATERAL (
                SELECT id, job_name, state FROM jorb
                WHERE worker_id = w.id AND state IN ({IN_FLIGHT_STATES_SQL})
                ORDER BY id
                LIMIT 1
            ) j ON TRUE
            WHERE w.shutdown_at IS NULL
               OR w.shutdown_at > now() - make_interval(secs => $2)
            ORDER BY w.id
            """,
            self._grace(stale_after_seconds),
            include_dead_for_seconds,
        )

        for data in records:
            data["capabilities"] = list(data["capabilities"] or [])
            for key in ("started_at", "last_seen_at", "shutdown_at"):
                if data.get(key):
                    data[key] = data[key].isoformat()
        return records

    async def worker_stats(
        self, stale_after_seconds: float | None = None
    ) -> dict[str, Any]:
        """
        Aggregate worker registry statistics.

        Args:
            stale_after_seconds: Heartbeat age past which a worker counts
                as stale rather than live (default: 60)

        Returns:
            Dictionary with live/stale/shutdown counts and per-queue live
            worker counts
        """
        grace = self._grace(stale_after_seconds)
        summary = await self.db.query_one(
            """
            SELECT
                COUNT(*) AS total_registered,
                COUNT(*) FILTER (
                    WHERE shutdown_at IS NULL
                      AND last_seen_at > now() - make_interval(secs => $1)
                ) AS live,
                COUNT(*) FILTER (
                    WHERE shutdown_at IS NULL
                      AND last_seen_at <= now() - make_interval(secs => $1)
                ) AS stale,
                COUNT(*) FILTER (WHERE shutdown_at IS NOT NULL) AS shutdown
            FROM jorb_worker
            """,
            grace,
        )

        per_queue = await self.db.query(
            """
            SELECT queue, COUNT(*) AS live
            FROM jorb_worker
            WHERE shutdown_at IS NULL
              AND last_seen_at > now() - make_interval(secs => $1)
            GROUP BY queue
            ORDER BY queue
            """,
            grace,
        )

        return {
            "workers_live": summary["live"] or 0,
            "stale_workers": summary["stale"] or 0,
            "shutdown_workers": summary["shutdown"] or 0,
            "total_registered": summary["total_registered"] or 0,
            "per_queue": {r["queue"]: r["live"] for r in per_queue},
        }

    # =========================================================================
    # Metrics & Monitoring
    # =========================================================================

    async def backlog_stats(self, queue: str | None = None) -> dict[str, Any]:
        """
        Claimable backlog: how much work is waiting, and how long the head
        of each queue has been waiting for it.

        Depth alone does not say whether the fleet is keeping up -- a deep
        queue that drains in seconds is healthy, a shallow one whose oldest
        job has sat for 40 minutes is not. Both numbers together do.

        Only CLAIMABLE work counts: `run_at` gates claimability, so a job
        deliberately scheduled for next week is not backlog and must not
        raise the alarm.

        Age is measured from `run_at`, not `created_at`, for the same reason
        the count is: it answers "how long has the head of this queue been
        READY and unclaimed". A job enqueued for next week that came due two
        seconds ago has been waiting two seconds, not seven days -- and a
        retry that just finished its backoff has been waiting since the
        backoff ended, not since its first attempt. For a plain enqueue the
        two are identical, because `run_at` defaults to the insert time.

        Cost: `queue` and `run_at` both live in the partial index
        `jorb_claim_idx (queue, priority, run_at) WHERE state = 'queued'`, so
        this is an INDEX-ONLY scan (measured at 20k rows: 12 buffers, zero
        heap fetches, against 572 buffers for the sequential scan that
        `MIN(created_at)` forces -- `created_at` is not in any claim index, so
        asking for it means visiting the heap row of every queued job).
        Work is proportional to the backlog, never to table size: the
        hundreds of millions of terminal rows are not in this index at all.

        Args:
            queue: Restrict to one queue (optional)

        Returns:
            Dictionary with per-queue depth/age plus the fleet-wide totals
        """
        per_queue = {
            b.queue: {
                "backlog_depth": b.backlog_depth,
                "backlog_oldest_age_seconds": b.backlog_oldest_age_seconds,
            }
            for b in await metrics.read_backlog(self.db, queue)
        }
        return {
            "per_queue": per_queue,
            "backlog_depth": sum(q["backlog_depth"] for q in per_queue.values()),
            "backlog_oldest_age_seconds": max(
                (q["backlog_oldest_age_seconds"] for q in per_queue.values()),
                default=0.0,
            ),
        }

    async def inflight_stats(
        self,
        queue: str | None = None,
        stuck_after_seconds: float = metrics.DEFAULT_STUCK_AFTER_SECONDS,
    ) -> dict[str, Any]:
        """
        Work a worker is holding right now, and how much of it looks wedged.

        In-flight count alone cannot tell "busy" from "wedged": both look
        like a big number. Splitting out the jobs whose last state change is
        older than `stuck_after_seconds` does.

        Cost: every column referenced (state, updated_at) lives in the partial
        index `jorb_inflight_idx (state, updated_at) WHERE state IN ('claimed',
        'running')`, so this is an index-only scan bounded by the size of
        the worker fleet -- not by the table. Passing `queue` adds a heap
        recheck (queue is not in that index) but keeps the same bound.

        Args:
            queue: Restrict to one queue (optional)
            stuck_after_seconds: In-flight age past which a job counts as stuck

        Returns:
            Dictionary with in-flight, stuck, and oldest in-flight age
        """
        level = await metrics.read_inflight(self.db, queue, stuck_after_seconds)
        return {
            "inflight": level.inflight,
            "stuck": level.stuck,
            "stuck_after_seconds": level.stuck_after_seconds,
            "inflight_oldest_age_seconds": level.inflight_oldest_age_seconds,
        }

    async def job_thread_stats(
        self, stale_after_seconds: float | None = None
    ) -> dict[str, Any]:
        """
        Workers that are alive and claiming nothing, and how close the rest
        of the fleet is to joining them.

        This is the saturation signal none of the others can carry. A
        synchronous job that exceeds its deadline leaves a thread that
        nothing can interrupt; enough of them fill the worker's pool, and the
        worker then refuses to claim rather than admit a job it could not
        start. It keeps heartbeating throughout -- so `worker_stats` counts
        it live, `inflight_stats` sees no work from it (indistinguishable
        from an idle worker), and `backlog_stats` shows only the queue
        backing up, with nothing to say which worker stopped pulling from it.

        `max_abandoned` is the approach, and it is the number worth alerting
        on before `not_claiming` moves: a worker holding 7 abandoned threads
        of 8 is one timed-out job away from doing nothing at all.

        Cost: `jorb_worker` has one row per worker process, so this is
        bounded by the size of the fleet at any table size, and the live
        predicate is the one `jorb_worker_live_idx` is built for. No job rows
        are read.

        Args:
            stale_after_seconds: Heartbeat age past which a worker is not
                counted here at all (default: 60) -- a worker that stopped
                beating is the monitor's problem, not this one's

        Returns:
            Dictionary with the live workers reporting a pool, how many of
            them are refusing to claim, and the abandoned-thread totals
        """
        level = await metrics.read_job_threads(
            self.db, self._grace(stale_after_seconds)
        )
        return {
            "workers": level.workers,
            "not_claiming": level.not_claiming,
            "abandoned": level.abandoned,
            "max_abandoned": level.max_abandoned,
        }

    async def storage_stats(self) -> dict[str, Any]:
        """
        On-disk footprint and autovacuum health for the job tables.

        At a million jobs an hour the platform churns roughly four million
        dead tuples an hour, and whether autovacuum is keeping up with that
        is a survival question, not a curiosity: once the dead-tuple ratio
        runs away the hot table bloats, the indexes stop fitting in cache,
        and the claim path -- which is the whole product -- slows down.

        Cost: catalog and statistics views only (`pg_stat_user_tables`,
        `pg_total_relation_size`). No job rows are read at any table size.

        Scoped to the schema the job tables resolve in (`current_schema()`):
        a database holding several job engine schemas -- a test run, a schema per
        tenant -- has one `jorb` per schema, and an unscoped read reported
        whichever of them came last.

        Returns:
            Dictionary with per-table byte counts and jorb's dead-tuple ratio
        """
        tables: dict[str, Any] = {
            t.table: {
                "total_bytes": t.total_bytes,
                "table_bytes": t.table_bytes,
                "index_bytes": t.index_bytes,
                "live_tuples": t.live_tuples,
                "dead_tuples": t.dead_tuples,
                "dead_tuple_ratio": t.dead_tuple_ratio,
                "last_autovacuum": _iso(t.last_autovacuum),
                "last_autoanalyze": _iso(t.last_autoanalyze),
            }
            for t in await metrics.read_footprint(self.db)
        }

        jorb = tables.get("jorb", {})
        return {
            "tables": tables,
            "total_bytes": sum(t["total_bytes"] for t in tables.values()),
            "dead_tuple_ratio": float(jorb.get("dead_tuple_ratio", 0.0)),
        }

    async def notify_queue_usage(self) -> float:
        """
        Fraction (0.0-1.0) of PostgreSQL's shared async-NOTIFY queue in use.

        This is the platform's sharpest cliff. The job engine fires ~5 notifications
        per job lifecycle (enqueue, claim, start, state-change feed,
        completion) -- about 1,400/second at a million jobs an hour -- and
        the shared queue drains only as fast as the SLOWEST connected
        listener. One wedged dashboard or websocket client that stops
        reading fills it, and at 1.0 EVERY transaction that issues a NOTIFY
        fails: no job can be enqueued or completed anywhere in the system.
        An observability client takes down job processing.

        It is a cliff, not a gradient -- fine until it is a total outage --
        so it is worth a metric of its own even though it never appears in
        latency or throughput until the moment everything stops.

        Cost: one C function call. No table or catalog access.

        Returns:
            Usage fraction, 0.0 (empty) to 1.0 (full; NOTIFY now failing)
        """
        return await metrics.read_notify_queue_usage(self.db)

    async def get_stats(
        self,
        since: datetime | None = None,
        queue: str | None = None,
        stuck_after_seconds: float = metrics.DEFAULT_STUCK_AFTER_SECONDS,
    ) -> dict[str, Any]:
        """
        Get system metrics.

        Two kinds of number live here and they must not be confused:

        * RATES (``*_per_second``) are measured over the ``since`` window and
          are therefore comparable across window sizes. The pair that
          matters most is ``throughput_per_second`` versus
          ``arrival_rate_per_second``: sustained arrivals above completions
          is the definition of falling behind, and no single number can say
          that.
        * LEVELS (backlog, in-flight, footprint, NOTIFY usage) are instants,
          not window aggregates -- "how deep is it right now".

        The window is applied through the two indexes the schema actually
        keeps, because /metrics is scraped on a timer against a table with
        hundreds of millions of rows and a scan here turns the monitoring
        into the outage:

        * completions are found by ``COALESCE(finished_at, updated_at)`` over the
          terminal states, which is exactly `jorb_retention_idx`;
        * arrivals are found by ``created_at``, which is `jorb_created_at_idx`.

        Neither is `updated_at`: the schema deliberately does NOT index it
        (every state transition rewrites it, so an index there taxes the
        write path forever to speed up one read per scrape).

        Args:
            since: Start of the reporting window (default: last 24h)
            queue: Filter by queue (optional)
            stuck_after_seconds: In-flight age past which a job counts as stuck

        Returns:
            Dictionary with metrics
        """
        if since is None:
            since = utc_now() - timedelta(hours=24)

        # Completions: every job that REACHED a terminal state in the window.
        #
        # Terminal, not finished-only: a crash loop keeps the fleet perfectly
        # busy while `finished` collapses, and calling that "throughput
        # collapse" sends the operator to look for missing workers. What the
        # arrival rate must be compared against is the rate at which work
        # LEAVES the system, however it leaves.
        #
        # The two latencies are the ones an operator acts on separately: how
        # long jobs WAIT to be picked up (a capacity signal) versus how long
        # they RUN once picked up (a code signal). Measuring either as
        # `updated_at - created_at` would blend them together -- along with the
        # backoff between every retry -- and hide which is the problem.
        #
        # `attempts - 1` is the attempts a job burned beyond its first, so
        # summing it over the window's completions is retry pressure in the
        # same unit as everything else here: work per second the fleet did
        # twice. The same reader the /metrics rates come from.
        completions = await metrics.read_completions(self.db, since, queue)

        # Arrivals: the jobs that ENTERED the system in the window, grouped
        # by where they are now. That cohort view is what makes the state
        # counts actionable at a scrape interval ("of the million that
        # arrived this hour, 40k are still queued") rather than a census of
        # all history.
        #
        # `scheduled` IS SPLIT OUT OF `queued`, exactly as db.QUEUE_STATS_SQL
        # splits it, because they are the same word everywhere else in the
        # platform and mean opposite things to an operator. A `queued` row with
        # `run_at` in the future is PARKED -- it is retry backoff, an
        # `enqueue_at`, a durable sleep -- and nothing is wrong with it; a
        # `queued` row that is due and unclaimed is BACKLOG, and something may
        # be. Folded together, "40k queued" made a fleet with 40k timers look
        # like a fleet 40k jobs behind, and this endpoint was the only surface
        # that did it: `hyper jobs queues`, the web queues table and QUEUE_STATS
        # all reported them apart.
        #
        # In the GROUP BY rather than as a second statement, so the split and
        # the counts come from ONE snapshot -- two statements can disagree by a
        # row that moved between them, and a `queued` count arithmetic'd down
        # by a number from a later snapshot can go negative.
        arrivals = await metrics.read_arrivals(self.db, since, queue)

        params: list[Any] = [since]
        queue_sql = ""
        if queue:
            params.append(queue)
            queue_sql = "AND queue = $2"

        # Top error job classes, over the same completion window as the
        # crash count they explain.
        top_errors = await self.db.query(
            f"""
            SELECT
                job_name,
                COUNT(*) as error_count,
                MAX(error_message) as latest_error
            FROM jorb
            WHERE state = 'dead_lettered'
              AND COALESCE(finished_at, updated_at) >= $1 {queue_sql}
            GROUP BY job_name
            ORDER BY error_count DESC
            LIMIT 10
        """,
            *params,
        )

        backlog = await self.backlog_stats(queue=queue)
        inflight = await self.inflight_stats(
            queue=queue, stuck_after_seconds=stuck_after_seconds
        )
        storage = await self.storage_stats()
        job_threads = await self.job_thread_stats()
        notify_usage = await self.notify_queue_usage()

        period_end = utc_now()
        window_seconds = max((period_end - since).total_seconds(), 0.0)
        arrival_count = sum(a.count for a in arrivals)

        return {
            "period_start": since.isoformat(),
            "period_end": period_end.isoformat(),
            "window_seconds": window_seconds,
            "queue": queue,
            "state_counts": {a.state: a.count for a in arrivals},
            "finished_count": completions.finished,
            "dead_lettered_count": completions.dead_lettered,
            "cancelled_count": completions.cancelled,
            "skipped_count": completions.skipped,
            # --- rates over `since`..now, per second ---
            # Throughput against arrivals is THE question at a million jobs
            # an hour: sustained arrivals above completions is the definition
            # of falling behind, and neither number alone can say it.
            "terminal_count": completions.terminal,
            "throughput_per_second": metrics.per_second(
                completions.terminal, window_seconds
            ),
            "arrival_count": arrival_count,
            "arrival_rate_per_second": metrics.per_second(
                arrival_count, window_seconds
            ),
            # Attempts beyond the first, burned by jobs that completed in the
            # window. Counted at completion because that is when the total is
            # known; a job still cycling through retries lands in this number
            # when it finally settles.
            "retry_count": completions.retries,
            "retry_rate_per_second": metrics.per_second(
                completions.retries, window_seconds
            ),
            # 'dead_lettered' is terminal and IS where the dead letters are, so crashes
            # inside the window are exactly dead-letter growth -- the earliest signal
            # of a bad deploy.
            "dead_lettered_per_second": metrics.per_second(
                completions.dead_lettered, window_seconds
            ),
            "avg_duration_seconds": completions.avg_duration_seconds,
            "avg_wait_seconds": completions.avg_wait_seconds,
            "max_wait_seconds": completions.max_wait_seconds,
            # --- levels, measured now (not window aggregates) ---
            "backlog": backlog,
            "inflight": inflight,
            "storage": storage,
            # Capacity that is registered and heartbeating but claiming
            # nothing. Sits beside the other levels because it explains them:
            # a backlog that will not drain with a live fleet is this.
            "job_threads": job_threads,
            "notify_queue_usage": notify_usage,
            "top_errors": [
                {
                    "job_name": r["job_name"],
                    "error_count": r["error_count"],
                    "latest_error": r["latest_error"],
                }
                for r in top_errors
            ],
        }

    # =========================================================================
    # Dead letters
    # =========================================================================

    @property
    def dead_letters(self) -> JobDeadLetters:
        """This deployment's dead-lettered jobs, through the platform's
        dead-letter protocol (:class:`JobDeadLetters`: ``list``, ``retry``);
        :meth:`purge_dead_letters` deletes them."""
        return JobDeadLetters(self.db)

    async def purge_dead_letters(
        self, selection: db.DeadLetterSelection, *, dry_run: bool = False
    ) -> list[int]:
        """
        Delete the dead-lettered jobs ``selection`` names (their history,
        steps and tags go with them) and return their ids; ``dry_run``
        deletes nothing and returns the ids that would go.

        WARNING: permanent — the dead letter was the record of what failed.
        """
        if dry_run:
            rows = await self.db.query(
                f"SELECT id FROM jorb WHERE {db.DEAD_LETTER_WHERE} ORDER BY id",
                *selection.params(),
            )
            return [r["id"] for r in rows]
        rows = await self.db.query(
            f"DELETE FROM jorb WHERE {db.DEAD_LETTER_WHERE} RETURNING id",
            *selection.params(),
        )
        return sorted(r["id"] for r in rows)

    # =========================================================================
    # History & DXE Steps
    # =========================================================================

    async def get_job_history(
        self, job_id: int, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """
        Get the transition trail for a job, oldest first.

        Every state transition is trigger-recorded in jorb_history, so this
        includes per-attempt detail (worker, epoch, errors) across retries
        of the same row.

        Args:
            job_id: Job ID
            limit: Most transitions to return, oldest first (None: the
                platform's page ceiling, ``REQUEST_MAX_LIMIT``). One job's history is not a
                bound: a durable machine parked for a month accumulates
                transitions without limit, and a caller that asks for "the
                history" should not be able to ask for a gigabyte of it by
                accident. Pass a bigger number deliberately.

        Returns:
            List of history dictionaries (created_at serialized as ISO string)
        """
        records = await self.db.query(
            """
            SELECT id, job_id, created_at, event, actor_id, actor_via, detail
            FROM jorb_history
            WHERE job_id = $1
            ORDER BY id
            LIMIT $2
            """,
            job_id,
            max_limit() if limit is None else limit,
        )

        for data in records:
            data["created_at"] = data["created_at"].isoformat()
        return records

    async def get_job_steps(
        self, job_id: int, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """
        Get a job's DXE step checkpoints, ordered by step sequence.

        Args:
            job_id: Job ID
            limit: Most checkpoints to return, in step order (None: the
                platform's page ceiling, ``REQUEST_MAX_LIMIT``). Bounded for the same reason
                as get_job_history: a long-running durable machine writes a
                checkpoint per step, forever.

        Returns:
            List of step dictionaries (timestamps serialized as ISO
            strings; duration_seconds computed for finished steps)
        """
        records = await self.db.query(
            """
            SELECT job_id, step_seq, name, output, error, run_epoch,
                   started_at, finished_at,
                   EXTRACT(EPOCH FROM (finished_at - started_at))::float
                       AS duration_seconds
            FROM jorb_step
            WHERE job_id = $1
            ORDER BY step_seq
            LIMIT $2
            """,
            job_id,
            max_limit() if limit is None else limit,
        )

        for data in records:
            for key in ("started_at", "finished_at"):
                if data.get(key):
                    data[key] = data[key].isoformat()
        return records

    async def rerun_job(
        self,
        job_id: int,
        fresh: bool = True,
        *,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.RequeueOutcome:
        """
        RE-RUN a terminal job — including one that already FINISHED, whose
        side effects it will repeat. That is what the verb means everywhere
        (db.rerun_job, the websocket rerun action, `hyper jobs jobs rerun`);
        `retry` is the verb that refuses finished jobs.

        By default the run is fresh: the job's DXE checkpoints AND its durable
        streams are deleted so it actually re-executes from step 1 and streams
        from seq 0 (a position is one past the highest that key holds, so
        keeping the rows would concatenate the two runs into one stream). Pass
        fresh=False to RESUME instead — both are kept, completed steps
        fast-forward and their stream writes append nothing, which is how an
        interrupted durable job is continued. Either way the same row is
        requeued with its error budget reset.

        Args:
            job_id: Job ID
            fresh: True (default) restarts from step 1 with an empty stream;
                False resumes from the recorded checkpoints and streams

        Returns:
            The ``operating.RequeueOutcome`` (``fresh`` says which mode ran);
            ``JobNotFound`` / ``OperatingRefused`` (not in a terminal state)
            refuse by name.
        """
        return await operating.rerun_job(
            self.db, job_id, fresh=fresh, actor=actor, reason=reason
        )

    async def fork_job(
        self,
        job_id: int,
        *,
        from_step: int = 1,
        queue: str | None = None,
        priority: int | None = None,
        kwargs_override: dict[str, Any] | None = None,
        app_version: str | None = None,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.ForkOutcome:
        """
        FORK a job: create a NEW job that re-executes this one's work from
        `from_step`, with steps 1..from_step-1 copied in as checkpoints so
        they fast-forward instead of running again.

        The third verb, and the only one that does not reuse the row:
        `retry` and `rerun` requeue the SAME job (same id, same history),
        while a fork leaves the source completely alone — any state, running
        included — and gives the work a new identity. That is what makes it
        the incident verb: fix the code, fork the dead-lettered job from the step
        that broke, and the expensive prefix is not paid twice.

        Args:
            job_id: the job to fork FROM
            from_step: 1-based step the fork EXECUTES first; 1 (the default)
                copies nothing and re-runs everything under a new id
            queue: run the fork on another queue (default: the source's)
            priority: run the fork at another priority (default: the source's)
            kwargs_override: replace the job's arguments wholesale (default:
                the source's kwargs)
            app_version: pin the FORK to a code version (default: None —
                unpinned, whatever the source was). Not inherited on purpose:
                a fork is how work is re-run under NEW code, so the source's
                pin would strand it (see db.fork_job)

        Returns:
            The ``operating.ForkOutcome`` -- its job_id is the NEW job.

        Raises:
            operating.JobNotFound: no such job (the unified 404)
            db.ForkRefused: from_step below 1, or past the source's recorded
                step count + 1
            ValueError: a priority above this deployment's worker ceiling, or
                an empty/over-long app_version
        """
        if priority is not None:
            # Same guard as enqueue and set-priority, for the same reason: a
            # job above every live worker's ceiling is never claimed, never
            # fails and never shows up anywhere. A fork is enqueued work.
            validate_priority(priority, self.priority_ceiling)
        return await operating.fork_job(
            self.db,
            job_id,
            from_step=from_step,
            queue=queue,
            priority=priority,
            kwargs_override=kwargs_override,
            app_version=app_version,
            actor=actor,
            reason=reason,
        )

    async def fork_job_from_failure(
        self,
        job_id: int,
        *,
        queue: str | None = None,
        priority: int | None = None,
        kwargs_override: dict[str, Any] | None = None,
        app_version: str | None = None,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.ForkOutcome:
        """
        fork_job() from the first step whose checkpoint recorded an error.

        The common case of the incident verb, so the operator does not have
        to read `jobs steps` and count. Refuses (db.ForkRefused) when no step
        recorded a failure — a job that dead-lettered outside its steps has no
        failing step to start from, and guessing one would fast-forward work
        that never ran.
        """
        if priority is not None:
            validate_priority(priority, self.priority_ceiling)
        return await operating.fork_job(
            self.db,
            job_id,
            from_failure=True,
            queue=queue,
            priority=priority,
            kwargs_override=kwargs_override,
            app_version=app_version,
            actor=actor,
            reason=reason,
        )

    async def list_forks(self, job_id: int, limit: int | None = None) -> list[int]:
        """
        The ids forked FROM this job, oldest first.

        The other direction of `jorb.forked_from`, which is the direction an
        operator asks in ("did anyone already fork this incident?"). Bounded
        like every other per-job listing, and served by the partial
        `jorb_forked_from_idx` without spelling its predicate out: equality
        is strict, so `forked_from = $1` already implies
        `forked_from IS NOT NULL`.

        Best-effort, exactly like the column: a fork whose source was reaped
        by retention has its `forked_from` set to NULL and stops being
        listed here, while its own history row keeps the source id.
        """
        return [
            r["id"]
            for r in await self.db.query(
                "SELECT id FROM jorb WHERE forked_from = $1 ORDER BY id LIMIT $2",
                job_id,
                max_limit() if limit is None else limit,
            )
        ]

    # =========================================================================
    # DAGs: definitions, runs, triggers, backfills
    # =========================================================================
    #
    # A declared DAG's NAME is its identity on every surface (the CLI, the
    # web admin's routes, this API), as a schedule's is; a run is its id.
    # Per-DAG numbers live here, never in a metric label.

    async def list_dag_definitions(self) -> list[dict[str, Any]]:
        """Every declared DAG (``jorb_dag_definition``) with its node count
        and how many of its runs are running and queued."""
        rows: list[dict[str, Any]] = await self.db.query(DAG_DEFINITIONS_SQL)
        # The node count is read off the spec here, never by a JSON path in
        # the statement: the spec is a document the database only stores.
        return [
            {**row, "nodes": len(DagSpec.from_json(row["spec"]).nodes)} for row in rows
        ]

    async def get_dag_definition(self, name: str) -> dict[str, Any] | None:
        """The declared DAG ``name`` (its spec, version, limits and params
        schema), or None."""
        return await self.db.query_one(
            "SELECT * FROM jorb_dag_definition WHERE name = $1", name
        )

    async def list_sla_misses(
        self, name: str | None = None, limit: int = 100
    ) -> list[SlaMissRecord]:
        """The SLA misses recorded (``jorb_sla_miss``), newest first -- DAG
        ``name``'s when given -- at most ``limit``: each the run (and node,
        for a node's SLA) that was not finished by its SLA instant, what it was
        doing then, whether the run is still going (an OPEN miss), and the
        on_sla_miss job it enqueued."""
        return await list_sla_misses(self.db, dag_name=name, limit=limit)

    async def dag_versions(self, name: str) -> list[dict[str, Any]]:
        """The graph versions DAG ``name``'s runs were built from, newest
        first: each ``spec_hash`` with how many runs it built and the first
        and last of them."""
        rows: list[dict[str, Any]] = await self.db.query(DAG_VERSIONS_SQL, name)
        return rows

    async def set_dag_limits(
        self,
        name: str,
        *,
        max_active_runs: int | None | Unset = UNSET,
        max_active_jobs: int | None | Unset = UNSET,
    ) -> dict[str, Any]:
        """Set DAG ``name``'s run limits (None: unlimited; a limit left UNSET
        is not touched) and admit what the new room allows. A declared DAG's
        queue writes its declaration again when it next starts.
        ValueError for an unknown DAG or a limit that is not one."""
        sets: list[str] = []
        params: list[Any] = [name]
        for column, value in (
            ("max_active_runs", max_active_runs),
            ("max_active_jobs", max_active_jobs),
        ):
            if isinstance(value, Unset):
                continue
            params.append(check_run_limit(column, value))
            sets.append(f"{column} = ${len(params)}")
        if not sets:
            raise ValueError("set_dag_limits needs max_active_runs or max_active_jobs")
        row = await self.db.query_one(
            f"UPDATE jorb_dag_definition SET {', '.join(sets)}, updated_at = now() "
            "WHERE name = $1 RETURNING *",
            *params,
        )
        if row is None:
            raise ValueError(f"DAG {name!r} not found")
        await self.db.query_val("SELECT jorb_admit_dag_runs($1)", row["id"])
        return row

    async def list_dag_runs(
        self,
        name: str | None = None,
        state: DagRunState | None = None,
        limit: int = 50,
    ) -> list[DagRun]:
        """DAG runs, newest first (:func:`hyperdjango.jobs.dags.list_dag_runs`,
        the one shape of a run)."""
        return await list_dag_runs(self.db, name, state, limit)

    async def get_dag_run(
        self,
        dag_id: int,
        *,
        jobs_offset: int = 0,
        jobs_limit: int = DEFAULT_RUN_JOBS_PAGE,
    ) -> DagRunDetail | None:
        """Run ``dag_id`` in full, its jobs paged
        (:func:`hyperdjango.jobs.dags.get_dag_run`, the one reader of a run
        the client, the web and the CLI share); None when it does not exist."""
        return await get_dag_run(
            self.db, dag_id, jobs_offset=jobs_offset, jobs_limit=jobs_limit
        )

    async def trigger_dag(
        self,
        name: str,
        *,
        params: dict[str, Any] | None = None,
        logical_at: datetime | None = None,
    ) -> DagRunCreated:
        """Start a run of DAG ``name`` (``JobClient.trigger_dag``, the same
        verb and answer): :class:`~hyperdjango.jobs.dags.DagRunCreated`,
        ``created`` False when a run for that logical instant already existed
        and was answered."""
        client = JobClient(self.db, priority_ceiling=self.priority_ceiling)
        return await client.trigger_dag(
            check_dag_name(name), params=params, logical_at=logical_at
        )

    async def create_backfill(
        self,
        name: str,
        *,
        start: datetime,
        end: datetime,
        max_active_runs: int,
        schedule: str | None = None,
        params: dict[str, Any] | None = None,
        created_by: Actor,
    ) -> dict[str, Any]:
        """Backfill DAG ``name`` over ``[start, end]`` on its schedule's ticks
        (``hyperdjango.jobs.backfills.create_backfill``), its first runs
        started now; the backfill with its progress."""
        backfill_id = await create_backfill(
            JobClient(self.db, priority_ceiling=self.priority_ceiling),
            name,
            start=start,
            end=end,
            max_active_runs=max_active_runs,
            schedule=schedule,
            params=params,
            created_by=created_by,
        )
        row = await self.get_backfill(backfill_id)
        if row is None:
            raise LookupError(f"backfill {backfill_id} vanished as it was created")
        return row

    async def list_backfills(
        self, name: str | None = None, limit: int = 100, *, asset: str | None = None
    ) -> list[dict[str, Any]]:
        """Backfills, newest first, with their progress (one DAG's when
        ``name`` is given, those of selections holding ``asset`` when it is)."""
        return await list_backfills(
            self.db, dag_name=name, asset_key=asset, limit=limit
        )

    async def get_backfill(self, backfill_id: int) -> dict[str, Any] | None:
        """Backfill ``backfill_id`` with its progress, or None."""
        rows = await list_backfills(self.db, backfill_id=backfill_id, limit=1)
        return rows[0] if rows else None

    async def cancel_backfill(
        self, backfill_id: int, *, actor: Actor, reason: str | None = None
    ) -> dict[str, Any]:
        """Cancel running backfill ``backfill_id``: no further run is created,
        and every live job of its live runs is cancelled (the cancel verb's
        rules: a running one is asked to stop). LookupError when it is not
        running."""
        live_jobs = await cancel_backfill(self.db, backfill_id)
        if live_jobs:
            await self.cancel_jobs(live_jobs, actor=actor, reason=reason)
        row = await self.get_backfill(backfill_id)
        if row is None:
            raise LookupError(f"backfill {backfill_id} not found")
        return row

    # =========================================================================
    # Assets (hyperdjango.jobs.assets): the catalog, materialize, backfill,
    # observe, dynamic partitions
    # =========================================================================
    #
    # An asset's KEY is its identity on every surface; per-asset numbers live
    # here, never in a metric label. The reads are asset_catalog's.

    async def list_assets(
        self,
        *,
        group: str | None = None,
        stale_only: bool = False,
        unfresh_only: bool = False,
    ) -> list[AssetSummary]:
        """Every declared asset with its partitions, last materialization,
        freshness, staleness, check status and in-flight materializations
        (``asset_catalog.list_assets``)."""
        return await list_assets(
            self.db, group=group, stale_only=stale_only, unfresh_only=unfresh_only
        )

    async def asset_detail(self, key: str, *, limit: int = 20) -> AssetDetail:
        """Asset ``key`` whole -- lineage, checks, newest events, automation
        decisions, freshness misses (``AssetNotDeclared`` when unknown)."""
        return await asset_detail(self.db, key, limit=limit)

    async def asset_lineage(
        self, key: str, *, upstream: bool = True, downstream: bool = True
    ) -> Lineage:
        """Asset ``key``'s lineage up and/or down."""
        return await lineage(self.db, key, upstream=upstream, downstream=downstream)

    async def asset_events(
        self,
        key: str,
        *,
        partition: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> AssetEventPage:
        """One keyset page of asset ``key``'s materializations and
        observations, newest first; ``cursor`` is the previous page's
        ``next_cursor``."""
        return await asset_events(
            self.db, key, partition=partition, cursor=cursor, limit=limit
        )

    async def asset_event_value(self, key: str, event_id: int) -> JSONValue:
        """Asset ``key``'s event ``event_id``'s value whole, a stored one read
        back from its store and checked (``asset_catalog.asset_event_value``):
        ``AssetEventNotFound`` for no such event of the asset,
        ``StoredResultMissing`` / ``StoredResultCorrupt`` for a stored object
        gone or changed."""
        return await asset_event_value(self.db, key, event_id)

    async def asset_partitions(
        self, key: str, *, offset: int = 0, limit: int = 100
    ) -> PartitionPage:
        """One page of asset ``key``'s partitions (newest first) with their
        status."""
        return await partition_page(self.db, key, offset=offset, limit=limit)

    async def asset_check_results(
        self, key: str, *, check: str | None = None, limit: int = 50
    ) -> list[CheckResultView]:
        """Asset ``key``'s check answers, newest first."""
        return await check_results(self.db, key, check=check, limit=limit)

    async def freshness_misses(
        self, key: str | None = None, *, limit: int = 50
    ) -> list[FreshnessMissView]:
        """Freshness misses, newest first (one asset's when ``key``)."""
        return await freshness_misses(self.db, key=key, limit=limit)

    async def materialize_assets(
        self, keys: Sequence[str], *, partition: str | None = None
    ) -> dict[str, JSONValue]:
        """Start one run materializing ``keys`` (and their checks) for
        ``partition`` (``asset_runs.materialize_assets``): ``{dag_id, keys,
        partition}``. ``MaterializationRefused`` / ``PartitionKeyRefused`` /
        ``AssetNotDeclared`` refuse by name."""
        client = JobClient(self.db, priority_ceiling=self.priority_ceiling)
        created = await materialize_assets(client, keys, partition=partition)
        return {"dag_id": created.dag_id, "keys": list(keys), "partition": partition}

    async def backfill_assets(
        self,
        keys: Sequence[str],
        *,
        max_active_runs: int,
        start: datetime | None = None,
        end: datetime | None = None,
        partitions: Sequence[str] | None = None,
        missing_only: bool = False,
        stale_only: bool = False,
        created_by: Actor,
    ) -> dict[str, Any]:
        """Backfill the asset selection ``keys`` over its partitions
        (``backfills.create_asset_backfill``); the backfill with its progress."""
        backfill_id = await create_asset_backfill(
            JobClient(self.db, priority_ceiling=self.priority_ceiling),
            keys,
            max_active_runs=max_active_runs,
            start=start,
            end=end,
            partitions=partitions,
            missing_only=missing_only,
            stale_only=stale_only,
            created_by=created_by,
        )
        row = await self.get_backfill(backfill_id)
        if row is None:
            raise LookupError(f"backfill {backfill_id} vanished as it was created")
        return row

    async def observe_asset(
        self,
        key: str,
        *,
        partition: str | None = None,
        data_version: str | None = None,
        metadata: dict[str, JSONValue] | None = None,
    ) -> int:
        """Record an observation of asset ``key`` (``asset_store.record_observation``);
        its event's id."""
        return await record_observation(
            self.db,
            key,
            partition=partition,
            data_version=data_version,
            metadata=metadata,
        )

    async def add_dynamic_partitions(self, name: str, keys: Sequence[str]) -> list[str]:
        """Add ``keys`` to dynamic partitions set ``name``; the new ones."""
        return await add_dynamic_partitions(self.db, name, keys)

    # =========================================================================
    # Operating runs: clear, rerun, mark, cancel (hyperdjango.jobs.operating)
    # =========================================================================
    #
    # Each takes the ACTOR it is recorded under (jorb_history.actor_id /
    # actor_via, an audit.Actor): audit.actor_of(request) on the web,
    # audit.CLI_ACTOR from the CLI.

    async def clear_dag_run(
        self,
        dag_id: int,
        *,
        nodes: Sequence[str],
        downstream: bool = True,
        only_failed: bool = False,
        fresh: bool = True,
        cancel_running: bool = False,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.ClearOutcome:
        """Put run ``dag_id``'s ``nodes`` (and, with ``downstream``, every
        node after them) back to be released again by its gate
        (``operating.clear_dag_run``); what it did. ``DagRunNotFound`` /
        ``OperatingRefused`` refuse by name."""
        return await operating.clear_dag_run(
            self.db,
            dag_id,
            nodes=nodes,
            downstream=downstream,
            only_failed=only_failed,
            fresh=fresh,
            cancel_running=cancel_running,
            actor=actor,
            reason=reason,
        )

    async def rerun_dag_run(
        self,
        dag_id: int,
        *,
        only_failed: bool = False,
        fresh: bool = True,
        cancel_running: bool = False,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.ClearOutcome:
        """Run ``dag_id`` again in place: every node (or only its failed
        ones) cleared, the run back through admission
        (``operating.rerun_dag_run``)."""
        return await operating.rerun_dag_run(
            self.db,
            dag_id,
            only_failed=only_failed,
            fresh=fresh,
            cancel_running=cancel_running,
            actor=actor,
            reason=reason,
        )

    async def mark_job(
        self,
        job_id: int,
        state: JobState | str,
        *,
        result: JSONValue = None,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.MarkOutcome:
        """Set job ``job_id``'s outcome by hand -- finished (with
        ``result``), dead_lettered or skipped (``operating.mark_job``)."""
        return await operating.mark_job(
            self.db, job_id, state, result=result, actor=actor, reason=reason
        )

    async def mark_dag_node(
        self,
        dag_id: int,
        node: str,
        state: JobState | str,
        *,
        result: JSONValue = None,
        actor: Actor,
        reason: str | None = None,
    ) -> operating.MarkOutcome:
        """:meth:`mark_job` on run ``dag_id``'s node ``node``, by name."""
        return await operating.mark_dag_node(
            self.db, dag_id, node, state, result=result, actor=actor, reason=reason
        )

    async def cancel_dag_run(
        self, dag_id: int, *, actor: Actor, reason: str | None = None
    ) -> operating.CancelRunOutcome:
        """Cancel every live job of run ``dag_id`` and of its child runs
        (``operating.cancel_dag_run``)."""
        return await operating.cancel_dag_run(
            self.db, dag_id, actor=actor, reason=reason
        )

    async def get_job_logs(
        self,
        job_id: int,
        *,
        attempt: int | None = None,
        after: int = 0,
        limit: int = DEFAULT_LINES_PER_READ,
    ) -> AttemptLogPage:
        """Job ``job_id``'s attempt log: ``attempt``'s (None: its newest
        attempt that logged) lines past seq ``after``, at most ``limit``,
        with ``next_after``, the attempts that logged and how many lines each
        dropped (``attempt_logs.read_attempt_log``)."""
        return await read_attempt_log(
            self.db, job_id, attempt=attempt, after=after, limit=limit
        )

    async def dag_grid(self, name: str, *, limit: int = 25) -> dict[str, Any]:
        """DAG ``name``'s newest ``limit`` runs against its nodes: ``nodes``
        (the current spec's names, then any an older run had), ``runs``
        (newest first: dag_id, state, logical instant, and each node's state in
        that run -- a mapped node's own, never its children's)."""
        definition = await self.get_dag_definition(name)
        if definition is None:
            raise LookupError(f"DAG {name!r} not found")
        runs = await self.db.query(DAG_GRID_RUNS_SQL, definition["id"], limit)
        cells = await self.db.query(DAG_GRID_CELLS_SQL, [r["dag_id"] for r in runs])
        names = [node.name for node in DagSpec.from_json(definition["spec"]).nodes]
        by_run: dict[int, dict[str, str]] = {r["dag_id"]: {} for r in runs}
        for cell in cells:
            by_run[cell["dag_id"]][cell["dag_node"]] = cell["state"]
            if cell["dag_node"] not in names:
                names.append(cell["dag_node"])
        return {
            "name": name,
            "nodes": names,
            "runs": [
                {
                    "dag_id": r["dag_id"],
                    "state": r["state"],
                    "logical_at": _iso(r["logical_at"]),
                    "trigger": r["trigger"],
                    "cells": by_run[r["dag_id"]],
                }
                for r in runs
            ],
        }

    async def dag_run_view(
        self, dag_id: int, *, offset: int = 0, limit: int = 100
    ) -> RunView | None:
        """Run ``dag_id`` as its page draws it (``run_views``): the run, its
        graph (at most ``MAX_GRAPH_NODES`` nodes drawn), the page of its jobs
        ``[offset, offset + limit)`` as gantt rows, its child runs; None when
        it does not exist. Every read is bounded: the nodes by the graph's
        cap, the jobs by the page."""
        run = await dag_run(self.db, dag_id)
        if run is None:
            return None
        span = await self.db.query_one(RUN_SPAN_SQL, dag_id)
        total_nodes = int(span["nodes"])
        if total_nodes > MAX_GRAPH_NODES:
            graph = layout_graph((), (), {}, total_nodes)
        else:
            nodes = await self.db.query(RUN_NODES_SQL, dag_id, MAX_GRAPH_NODES)
            edges = [
                (int(e["job_id"]), int(e["depends_on"]))
                for e in await self.db.query(RUN_NODE_EDGES_SQL, dag_id)
            ]
            children = {
                row["dag_node"]: (int(row["finished"]), int(row["total"]))
                for row in await self.db.query(RUN_MAPPED_COUNTS_SQL, dag_id)
            }
            graph = layout_graph(nodes, edges, children, total_nodes)
        page = await self.db.query(RUN_JOBS_PAGE_SQL, dag_id, limit, offset)
        child_runs = [
            DagRun.of(c) for c in await self.db.query(DAG_CHILD_RUNS_SQL, dag_id)
        ]
        return RunView(
            run=run,
            graph=graph,
            rows=gantt_rows(page, span["span_start"], span["span_end"]),
            total_jobs=run.total_jobs,
            offset=offset,
            limit=limit,
            child_runs=tuple(child_runs),
        )

    async def enqueue_job(
        self,
        job_name: str,
        *,
        kwargs: dict[str, JSONValue] | None = None,
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        run_in_seconds: float | None = None,
        timeout_seconds: float | None = None,
        owner: str | None = None,
        idempotency_key: str | None = None,
        pending_key: str | None = None,
        lane: str | None = None,
        tags: dict[str, TagValue] | None = None,
        actor: Actor,
        reason: str | None = None,
    ) -> int:
        """Enqueue one job by name, written by the client every application
        uses (its validation, this deployment's priority ceiling, owner
        admission) in the operator's transaction, so the job's ``enqueued``
        history row names ``actor`` (and ``reason``); its id -- the existing
        job's for an ``idempotency_key`` already held. What ``POST /api/jobs``
        and ``hyper jobs jobs enqueue`` do."""
        client = JobClient(self.db, priority_ceiling=self.priority_ceiling)
        async with operating.operator_transaction(self.db, actor, reason):
            job_id: int = await client.enqueue(
                validate_job_name(job_name, loaded=False),
                queue=queue,
                priority=priority,
                run_in_seconds=run_in_seconds,
                timeout_seconds=timeout_seconds,
                owner=owner,
                idempotency_key=idempotency_key,
                pending_key=pending_key,
                lane=lane,
                tags=tags,
                job_kwargs=dict(kwargs or {}),
            )
        return job_id

    # =========================================================================
    # Schedule Management
    # =========================================================================

    async def list_schedules(
        self,
        enabled: bool | None = None,
        queue: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """
        List recurring schedules with optional filtering.

        Args:
            enabled: Filter by enabled status (True/False/None for all)
            queue: Filter by queue name
            limit: Maximum number of results (default: 100)
            offset: Offset for pagination (default: 0)

        Returns:
            List of schedule dictionaries
        """
        where_clauses = []
        params: list[Any] = []
        param_idx = 1

        if enabled is not None:
            where_clauses.append(f"enabled = ${param_idx}")
            params.append(enabled)
            param_idx += 1

        if queue:
            where_clauses.append(f"queue = ${param_idx}")
            params.append(queue)
            param_idx += 1

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        query = f"""
            SELECT * FROM jorb_schedule
            {where_sql}
            ORDER BY name ASC
            LIMIT ${param_idx} OFFSET ${param_idx + 1}
        """
        params.extend([limit, offset])

        records = await self.db.query(query, *params)
        return records

    async def get_schedule(self, name: str) -> dict[str, Any] | None:
        """The schedule named ``name``, or None.

        A schedule's NAME is its identity on every surface -- the CLI, the
        web admin's routes, this API and a declared schedule -- and the
        numeric id is internal (the key a schedule's log rows and fired jobs
        point at)."""
        return await self.db.query_one(
            "SELECT * FROM jorb_schedule WHERE name = $1", name
        )

    async def create_schedule(
        self, spec: ScheduleSpec, *, created_by: Actor
    ) -> dict[str, Any]:
        """Create the recurring schedule ``spec`` declares (``ScheduleSpec``:
        what it fires, when, and every option a schedule has), recorded as
        ``created_by``'s; the row written.

        THE create verb, for every surface -- code (``JobQueue.schedule`` and
        its declared sync), the front (``POST /api/schedules``), the CLI
        (``schedules add``) -- each of which builds the one spec. The scheduler
        only fires and advances schedules; it has no create of its own,
        because a second INSERT is a second set of checks. The checks that
        need what this object holds (the deployment's ``priority_ceiling``)
        are here; the spec has checked its own shape (one target, one timing,
        ``params`` only for a DAG) where it was built.

        Raises:
            ValueError: a priority above the ceiling, an invalid job_name or
                DAG name; :class:`ScheduleNameTaken` (a ValueError) when the
                name is already a schedule's.
        """
        # Refuse an unclaimable priority before the row exists: a schedule
        # that fires into nothing is worse than one that never existed.
        # `JobClient` refuses this at enqueue against the same ceiling -- a
        # schedule writes `jorb.priority` on every firing without passing
        # through the client.
        validate_priority(spec.priority, self.priority_ceiling)
        # The workers import this string. Shape-check it at the door -- see
        # validate_job_name for what that does and does not buy.
        if spec.job_name is not None:
            validate_job_name(spec.job_name)
        if spec.dag_name is not None:
            check_dag_name(spec.dag_name)
        timing = spec.timing
        tenant_kind, tenant_id, tenant_hierarchy, tenant_slug = TenantColumns.of(
            _checked_tenant(spec.tenant)
        ).as_params()
        # Evaluated against the DATABASE clock (one clock domain per
        # decision, like update_schedule below and the firing loop): a
        # creating host whose clock lags would otherwise write a schedule
        # that is already due and fires the instant it is created.
        db_now = await self.db.query_val("SELECT now()")
        next_run_at = timing.next_after(db_now)

        try:
            record: Row = await self.db.query_one(
                """
            INSERT INTO jorb_schedule (
                name, description, job_name, kwargs, queue, priority, capability,
                cron, timezone, enabled,
                max_active_runs, jitter_seconds, backfill_limit,
                backpressure_threshold, disable_after_failures,
                next_run_at, created_by_id, created_by_via,
                every_seconds, anchor,
                tenant_kind, tenant_id, tenant_hierarchy, tenant_slug,
                dag_name
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10,
                $11, $12, $13, $14, $15,
                $16, $17, $18,
                $19, $20,
                $21, $22, $23, $24,
                $25
            )
            RETURNING *
        """,
                spec.name,
                spec.description,
                spec.job_name,
                spec.arguments,
                spec.queue,
                spec.priority,
                spec.capability,
                timing.cron,
                timing.timezone,
                spec.enabled,
                spec.max_active_runs,
                spec.jitter_seconds,
                spec.backfill_limit,
                spec.backpressure_threshold,
                spec.disable_after_failures,
                next_run_at,
                created_by.id,
                created_by.via.value,
                timing.every_seconds,
                timing.anchor,
                tenant_kind,
                tenant_id,
                tenant_hierarchy,
                tenant_slug,
                spec.dag_name,
            )
        except IntegrityError as e:
            if _is_schedule_name_taken(e):
                raise ScheduleNameTaken(spec.name) from e
            raise

        return record

    async def update_schedule(self, name: str, **updates: Any) -> dict[str, Any]:
        """
        Update existing schedule.

        Args:
            name: The schedule's name (its identity)
            **updates: Fields to update (name -- a rename --, description,
                cron, etc.)

        Returns:
            Updated schedule dictionary
        """
        # A tenant is given as the reference (or None) and stored as its
        # columns -- the four together, never one of them alone.
        if "tenant" in updates:
            columns = TenantColumns.of(_checked_tenant(updates.pop("tenant")))
            (
                updates["tenant_kind"],
                updates["tenant_id"],
                updates["tenant_hierarchy"],
                updates["tenant_slug"],
            ) = columns.as_params()

        # Allowed fields for update
        allowed_fields = {
            "name",
            "description",
            "job_name",
            "dag_name",
            "kwargs",
            "queue",
            "priority",
            "capability",
            "cron",
            "every_seconds",
            "anchor",
            "timezone",
            "tenant_kind",
            "tenant_id",
            "tenant_hierarchy",
            "tenant_slug",
            "enabled",
            "max_active_runs",
            "jitter_seconds",
            "backfill_limit",
            "backpressure_threshold",
            "disable_after_failures",
            "consecutive_failures",  # Allow resetting failure counter
            "consecutive_job_failures",  # ...and the jobs' one
            "disabled_reason",  # the engine's; cleared by enable
        }

        # Filter to only allowed fields
        updates = {k: v for k, v in updates.items() if k in allowed_fields}

        if not updates:
            raise ValueError("No valid fields to update")

        # Priority is an updatable field, so this is the second door onto
        # jorb_schedule.priority and it gets the same lock as create_schedule:
        # raising an existing schedule out of every worker's reach mints the
        # same unbounded stream of unclaimable jobs.
        if "priority" in updates:
            validate_priority(updates["priority"], self.priority_ceiling)

        # The second door onto jorb_schedule.job_name, and it gets the same
        # shape check as create_schedule: a schedule pointed at a new class by
        # update is just as imported as one created pointing at it.
        if updates.get("job_name") is not None:
            validate_job_name(updates["job_name"])
        if updates.get("dag_name") is not None:
            check_dag_name(updates["dag_name"])

        # If the timing changed, recalculate next_run_at
        timing_fields = ("cron", "every_seconds", "anchor", "timezone")
        if any(timing in updates for timing in timing_fields):
            schedule = await self.get_schedule(name)
            if not schedule:
                raise ScheduleNotFound(name)

            # Naming one form switches to it: a cron expression clears the
            # interval and its anchor, an interval clears the cron expression
            # (and keeps the row's anchor, else counts from the epoch).
            if updates.get("cron") is not None:
                updates.setdefault("every_seconds", None)
                updates.setdefault("anchor", None)
            if updates.get("every_seconds") is not None:
                updates.setdefault("cron", None)
            cron = updates.get("cron", schedule["cron"])
            every_seconds = updates.get("every_seconds", schedule["every_seconds"])
            anchor = updates.get("anchor", schedule["anchor"])
            timezone = updates.get("timezone", schedule["timezone"])
            timing = _timing_of(cron, timezone, every_seconds, anchor)
            updates["cron"] = timing.cron
            updates["every_seconds"] = timing.every_seconds
            updates["anchor"] = timing.anchor

            # AGAINST THE DATABASE'S CLOCK, not this process's. `next_run_at` is
            # compared to the database's NOW() by every scheduler that reads
            # it, so an admin host whose clock lags writes a next_run_at the
            # database already considers due -- the schedule fires immediately,
            # for a tick it may have fired seconds ago, and the per-tick
            # pending key does not collapse the pair once the earlier job has
            # been claimed. Same mechanism as the firing path's advance
            # (scheduler.ScheduleManager.calculate_next_run_at), same fix.
            #
            # Anchored on the database clock ALONE, and deliberately not
            # clamped up to the existing next_run_at: moving a schedule EARLIER is
            # what an operator changing `0 3 * * *` to `*/5 * * * *` is asking
            # for, and refusing it would be a different bug.
            db_now = await self.db.query_val("SELECT now()")
            updates["next_run_at"] = timing.next_after(db_now)

        # Build UPDATE query dynamically
        set_clauses = []
        params = []
        param_idx = 1

        for field, value in updates.items():
            set_clauses.append(f"{field} = ${param_idx}")
            params.append(value)
            param_idx += 1

        # Always update 'updated_at' timestamp (jorb_schedule.updated_at is
        # timestamptz, so NOW() is the correct value here)
        set_clauses.append("updated_at = NOW()")

        params.append(name)

        query = f"""
            UPDATE jorb_schedule
            SET {", ".join(set_clauses)}
            WHERE name = ${param_idx}
            RETURNING *
        """

        try:
            record = await self.db.query_one(query, *params)
        except IntegrityError as e:
            if _is_schedule_name_taken(e):
                raise ScheduleNameTaken(updates["name"]) from e
            raise

        if not record:
            raise ScheduleNotFound(name)

        return record

    async def delete_schedule(self, name: str) -> ScheduleDeleted:
        """
        Delete recurring schedule.

        Args:
            name: The schedule's name (its identity)

        Returns:
            The ``ScheduleDeleted`` outcome; ``ScheduleNotFound`` for none.
        """
        deleted = await self.db.execute(
            "DELETE FROM jorb_schedule WHERE name = $1", name
        )

        if deleted == 0:
            raise ScheduleNotFound(name)

        return ScheduleDeleted(name=name)

    async def enable_schedule(self, name: str) -> ScheduleSwitched:
        """
        Enable a disabled schedule.

        Args:
            name: The schedule's name (its identity)

        Returns:
            The ``ScheduleSwitched`` outcome; ``ScheduleNotFound`` for none.
        """
        record = await self.update_schedule(
            name,
            enabled=True,
            # Both failure counters start again, and the reason the engine
            # disabled it (if it did) no longer holds once an operator says so.
            consecutive_failures=0,
            consecutive_job_failures=0,
            disabled_reason=None,
        )
        return ScheduleSwitched(
            name=record["name"],
            enabled=record["enabled"],
            next_run_at=record["next_run_at"],
        )

    async def run_schedule_now(self, name: str) -> dict[str, Any]:
        """Fire the enabled schedule ``name`` now -- once, under the
        scheduler's row lock, exactly as its next tick would be fired, then on
        to its following tick -- and return ``{"name", "job_id"}``: the job
        this firing made or, when the schedule runs one job at a time and one
        is already in flight, that one. An operator's "run it now". A
        schedule that fires a DAG answers ``{"name", "dag_id"}``: the run.

        Refused by name (``ValueError``): a schedule that does not exist, one
        that is paused (enable it first), and one whose backpressure or
        circuit breaker held the firing with nothing in flight.
        """
        schedule = await self.get_schedule(name)
        if schedule is None:
            raise ScheduleNotFound(name)
        schedule_id = int(schedule["id"])
        fires_dag = schedule["dag_name"] is not None
        latest_sql = LATEST_SCHEDULED_RUN_SQL if fires_dag else LATEST_SCHEDULED_JOB_SQL
        in_flight_sql = (
            SCHEDULE_RUN_IN_FLIGHT_SQL if fires_dag else SCHEDULE_IN_FLIGHT_SQL
        )
        answer_key = "dag_id" if fires_dag else "job_id"
        before = int(await self.db.query_val(latest_sql, schedule_id))
        due = await self.db.query_val(
            "UPDATE jorb_schedule SET next_run_at = NOW(), updated_at = NOW() "
            "WHERE id = $1 AND enabled RETURNING id",
            schedule_id,
        )
        if due is None:
            raise ValueError(f"Schedule {name!r} is disabled: enable it first")
        # THIS schedule, not every due one: firing the database's other due
        # schedules here would judge them against this API's ceiling.
        await Scheduler(self.db, priority_ceiling=self.priority_ceiling).fire_schedule(
            schedule_id
        )
        # Another scheduler (a queue's housekeeping thread, a scheduler
        # process) may hold the row mid-firing, and the firing skips a locked
        # row: wait for that transaction before reading what was fired.
        async with self.db.transaction():
            await self.db.query_val(
                "SELECT id FROM jorb_schedule WHERE id = $1 FOR UPDATE", schedule_id
            )
        fired = int(await self.db.query_val(latest_sql, schedule_id))
        if fired > before:
            return {"name": name, answer_key: fired}
        in_flight = await self.db.query_val(in_flight_sql, schedule_id)
        if in_flight is not None:
            return {"name": name, answer_key: int(in_flight)}
        raise ValueError(
            f"Schedule {name!r} fired no job (its backpressure or circuit "
            "breaker held it: see its history)"
        )

    async def disable_schedule(self, name: str) -> ScheduleSwitched:
        """
        Disable an enabled schedule.

        Args:
            name: The schedule's name (its identity)

        Returns:
            The ``ScheduleSwitched`` outcome; ``ScheduleNotFound`` for none.
        """
        # An operator's disable: no engine reason (the doctor reports only the
        # schedules the ENGINE disabled).
        record = await self.update_schedule(name, enabled=False, disabled_reason=None)
        return ScheduleSwitched(
            name=record["name"],
            enabled=record["enabled"],
            next_run_at=record["next_run_at"],
        )

    async def get_schedule_history(
        self,
        name: str,
        limit: int = 100,
        offset: int = 0,
        result_filter: ScheduleResult | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get execution history for a schedule.

        Args:
            name: The schedule's name (its identity)
            limit: Maximum number of results (default: 100)
            offset: Offset for pagination (default: 0)
            result_filter: Filter by result ('fired', 'failed', 'skipped')

        Returns:
            List of execution log dictionaries
        """
        where_clauses = ["schedule_id = (SELECT id FROM jorb_schedule WHERE name = $1)"]
        params: list[Any] = [name]
        param_idx = 2

        if result_filter:
            where_clauses.append(f"result = ${param_idx}")
            params.append(result_filter)
            param_idx += 1

        where_sql = "WHERE " + " AND ".join(where_clauses)

        query = f"""
            SELECT * FROM jorb_schedule_log
            {where_sql}
            ORDER BY id DESC
            LIMIT ${param_idx} OFFSET ${param_idx + 1}
        """
        params.extend([limit, offset])

        records = await self.db.query(query, *params)
        return records

    async def get_schedule_stats(self) -> list[dict[str, Any]]:
        """
        Get execution statistics for all schedules.

        Returns:
            List of schedule statistics
        """
        records = await self.db.query("""
            SELECT
                id,
                name,
                enabled,
                cron,
                every_seconds,
                anchor,
                timezone,
                queue,
                next_run_at,
                last_run_at,
                last_fired_at,
                last_failed_at,
                run_count,
                fired_count,
                failed_count,
                skipped_count,
                consecutive_failures,
                consecutive_job_failures,
                disabled_reason,
                CASE
                    WHEN fired_count + failed_count = 0 THEN NULL
                    ELSE ROUND(
                        (fired_count::numeric / (fired_count + failed_count)) * 100,
                        2
                    )
                END as fired_rate_pct
            FROM jorb_schedule
            ORDER BY name ASC
        """)

        return records
