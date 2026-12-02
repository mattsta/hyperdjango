"""The job engine's read shapes, shared by every surface.

:class:`JobView` is one job; :func:`job_ordering` is the one rule for how a
job listing may be ordered. ``JobClient`` and ``AdminAPI`` both read jobs
through them, so a job read from the client, the admin API, the web and the
CLI is the same object with the same fields, and a listing ordered by a
column that is not offered is refused by name on every surface (one listing
used to fall back to ``created_at`` in silence -- "the wrong order with
nothing to say so" -- while the other refused).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any, Final

from .enqueue_rules import TagValue
from .tags import tags_of

#: One result row: the platform driver returns rows as plain dicts.
type Row = dict[str, Any]

#: The columns a job listing may be ordered by (each indexed or cheap on the
#: listing's filters).
JOB_ORDER_COLUMNS: Final = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "run_at",
        "started_at",
        "finished_at",
        "priority",
        "state",
        "queue",
    }
)


def job_ordering(order_by: str, ascending: bool) -> str:
    """The ``ORDER BY`` body for a job listing: ``order_by`` one of
    :data:`JOB_ORDER_COLUMNS`, else ValueError naming it and the choices --
    never a silent fallback to another order."""
    if order_by not in JOB_ORDER_COLUMNS:
        raise ValueError(
            f"order_by must be one of {sorted(JOB_ORDER_COLUMNS)}, got {order_by!r}"
        )
    # The id breaks ties, so a page boundary is stable.
    direction = "ASC" if ascending else "DESC"
    return f"{order_by} {direction}, id {direction}"


@dataclass
class JobView:
    """One job as every surface reads it: every ``jorb`` column, its tags,
    real ``datetime`` instants. THE job shape -- ``JobClient.get_job`` /
    ``get_job_by_identity`` / ``get_jobs`` and ``AdminAPI.get_job`` /
    ``list_jobs`` all build it from one ``SELECT_JOBS_WITH_TAGS`` row
    (:meth:`from_record`), and :meth:`to_json` is its wire form (the HTTP
    API's, the CLI's ``--json``).

    Gate: tests/test_jobs_one_job_shape.py (one job class; one ordering rule)."""

    id: int
    state: str
    queue: str
    job_name: str
    kwargs: dict
    priority: int
    run_at: datetime
    created_at: datetime
    updated_at: datetime
    attempts: int
    error_count: int
    capability: str | None = None
    # the code version this job is PINNED to: only a worker advertising the
    # same one claims it, NULL for unpinned work (see hyperdjango/jobs/models.py JobRecord)
    app_version: str | None = None
    uid: int | None = None
    # the caller's own labels (customer/tenant/region/batch), read from the
    # job's jorb_tag rows -- the one field that is not a jorb column; {} when
    # unset
    tags: dict[str, TagValue] | None = None
    run_group: int | None = None
    waitfor_job: int | None = None
    waitfor_group: int | None = None
    pending_key: str | None = None
    # the caller's at-most-once name for this work, unique across every state
    # for as long as the row survives retention (see hyperdjango/jobs/models.py JobRecord)
    idempotency_key: str | None = None
    # the caller's name for a burst of enqueues collapsed onto this one row;
    # held only while the row is queued (see hyperdjango/jobs/models.py JobRecord)
    debounce_key: str | None = None
    # the ceiling collapse may not defer this row past, NULL when the caller
    # accepted unbounded deferral (see hyperdjango/jobs/models.py JobRecord)
    debounce_deadline_at: datetime | None = None
    # the caller's fair-share LANE (a tenant, an account), enforced only on a
    # queue with jorb_queue.lane_limits (see hyperdjango/jobs/models.py JobRecord)
    lane: str | None = None
    # whose pending work this is, counted against jorb_queue.max_pending_per_owner
    # at enqueue (see hyperdjango/jobs/models.py JobRecord)
    owner: str | None = None
    worker_pid: int | None = None
    worker_host: str | None = None
    result: dict | None = None
    error_message: str | None = None
    error_backtrace: str | None = None
    admin_data: dict | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    timeout_at: datetime | None = None
    dag_id: int | None = None
    #: Its node name in its DAG run (None outside a declared run).
    dag_node: str | None = None
    #: A DAG node's control flow (see hyperdjango/jobs/models.py JobRecord):
    #: its trigger rule (None: all_finished), parked on a failed upstream,
    #: the branch it chose, its short-circuit, whether it skips everything
    #: after it, and a mapped node's argument, child index and child count.
    trigger_rule: str | None = None
    upstream_failed: bool = False
    branch: list[str] | None = None
    short_circuit: bool = False
    skips_downstream: bool = False
    map_over: str | None = None
    map_source: str | None = None
    map_index: int | None = None
    map_count: int | None = None
    #: A scheduled job's data interval start (the previous tick).
    interval_start: datetime | None = None
    #: A materialization run's node (hyperdjango.jobs.asset_runs): the asset it
    #: materializes or checks, and the asset partition.
    asset_key: str | None = None
    asset_partition: str | None = None
    #: A job PARKED on a DXE wait (see hyperdjango/jobs/models.py JobRecord):
    #: what it waits on (message, event, job, dag_run), the job or run it
    #: waits on, the event key or message topic, and when the wait times out.
    wake_on: str | None = None
    wake_target: int | None = None
    wake_key: str | None = None
    wake_at: datetime | None = None
    run_epoch: int = 0
    cancel_requested: bool = False
    worker_id: int | None = None
    claimed_at: datetime | None = None
    # someone has waited on this job; the demand signal that switches its
    # jorb_done/jorb_event notifications on (see hyperdjango/jobs/models.py JORB_NOTIFY)
    awaited: bool = False
    # this attempt was admitted by the circuit-aware claim, so its outcome
    # counts on its circuit breaker (see hyperdjango/jobs/models.py JobRecord)
    circuit_guarded: bool = False
    # the recurring schedule that fired this job, NULL for a job anyone
    # enqueued directly (see hyperdjango/jobs/models.py JobRecord)
    schedule_id: int | None = None
    # the tick of that schedule this job was fired for, NULL like schedule_id
    scheduled_at: datetime | None = None
    # the job this one was forked from, NULL for every job that is not a
    # fork AND for a fork whose source has since been reaped (the reference
    # is ON DELETE SET NULL — see hyperdjango/jobs/models.py JobRecord)
    forked_from: int | None = None
    # a fork's origin: the step it executes first and how many checkpoints
    # were copied, NULL for every job that is not a fork; kept when the
    # source is reaped
    fork_from_step: int | None = None
    fork_steps_copied: int | None = None
    # the tenant the job runs inside (hyperdjango.tenantref.TenantColumns):
    # kind and id NULL together for an unscoped job
    tenant_kind: str | None = None
    tenant_id: int | None = None
    tenant_hierarchy: list[int] | None = None
    tenant_slug: str = ""
    # the enqueuing span's W3C traceparent, NULL when there was none
    trace: str | None = None
    # FALSE once an attempt of a non-idempotent job class started running
    idempotent: bool = True
    # the result, retry and timeout policy the worker and monitor read. A
    # NULL retry option is one the enqueue did not name, on a job that has
    # not run yet: the job class's declared setting, else the worker's
    # default (the worker stamps what it resolved when the job first runs).
    # A NULL timeout_seconds defers to the job class / the worker, always.
    save_result: bool = True
    use_result_from: int | None = None
    retry_strategy: str | None = None
    max_attempts: int | None = None
    # seconds, fractional (DOUBLE PRECISION); retry_backoff is the
    # exponential strategy's multiplier
    retry_delay_seconds: float | None = None
    max_retry_delay_seconds: float | None = None
    retry_backoff: float | None = None
    timeout_seconds: float | None = None
    on_timeout: str | None = None

    @classmethod
    def from_record(cls, record: Row) -> JobView:
        """Build a JobView from a ``tags.SELECT_JOBS_WITH_TAGS`` row: every
        jorb column, and the job's tags from the jorb_tag arrays beside them
        (a row without those arrays is refused -- a job read that skipped
        its tags would report a tagged job as untagged).

        Unknown columns are ignored rather than raising. This mirrors a
        `SELECT *`, so `cls(**dict(record))` meant that adding ANY column to
        jorb broke every endpoint that returns a job -- list, get, and the
        dead letters -- at runtime, in production, far from the change that caused it.
        That has happened twice.

        Silently dropping a column would hide the drift instead, so
        pyjobby_tests/test_admin_api.py asserts JobView covers every column jorb has:
        the schema and this dataclass are kept in step by a test that fails
        loudly at the right moment, not by an exception in a live request.
        """
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in record.items() if k in known}
        values["tags"] = tags_of(record)
        return cls(**values)

    def to_json(self) -> dict[str, Any]:
        """This job as JSON-serialisable data: every datetime as ISO 8601.

        DRIVEN BY THE VALUE'S TYPE, not by a list of which fields are
        timestamps. The list was hand-kept beside a dataclass that gains a
        field whenever ``jorb`` gains a column, and the two drifted the way a
        hand-kept list always does: a new timestamp column serialised as a
        ``datetime`` object, which every JSON response then died on -- at
        runtime, in the endpoint, far from the field that was added.
        ``from_record`` above already refuses to be hand-kept for the same
        reason; this is the other half of it.
        """
        return {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in asdict(self).items()
        }


__all__ = ["JOB_ORDER_COLUMNS", "JobView", "job_ordering"]
