"""The job engine's web admin, on the platform front.

The routes :func:`install_web_admin` puts on the service's ``HyperApp``
(``services/pyjobby/app.py``): the HTML pages (``/``, ``/jobs``,
``/jobs/{id}``, ``/queues``, ``/workers``, ``/dead-letters``, ``/schedules``,
``/dags``, ``/dags/{name}``, ``/dag-runs/{id}``, ``/backfills``, and the asset
catalog's ``/assets`` and ``/assets/{key}`` -- :mod:`hyperdjango.jobs.asset_pages`,
with its ``/api/assets...`` routes), the JSON API
under ``/api/*`` (its DAG routes: ``/api/dags``, ``/api/dags/{name}``,
``/api/dags/{name}/runs``, ``/api/dags/{name}/grid``,
``/api/dags/{name}/trigger``, ``/api/dags/{name}/limits``,
``/api/dags/{name}/backfills``, ``/api/dag-runs/{id}`` and its
``clear``/``rerun``/``cancel``/``nodes/{node}/mark``, ``/api/backfills``,
``/api/backfills/{id}/cancel``, ``/api/sla-misses``) with its htmx fragments
(``?format=html``), the admin actions -- every acting verb the CLI has (the
operator's acts on runs and jobs recorded with the signed-in account as their
actor, :mod:`hyperdjango.jobs.operating`) -- and the Prometheus scrape at
``/metrics``. They used to be their own aiohttp server (``pj-web``), bound to
localhost and authenticating nobody; they are now served behind the
platform's sign-in, and what a signed-in account may do is the RBAC of
:mod:`hyperdjango.jobs.access`:

    every page                                   Require.permission(VIEW)
    every read (``GET /api/*``)                 Require.permission(VIEW)
    ``GET /metrics``                            the platform's scrape token
    every action (POST, PATCH, DELETE)          Require.permission(OPERATE)

An anonymous browser asking for a page is sent to the sign-in page; an
anonymous API caller is answered 401 before a handler runs; a signed-in one
without the permission, 403. The actions are unsafe methods on a session
cookie, so the web stack's CSRF check applies to every one of them -- the
admin's own htmx buttons send the token (``base.html``), a cross-site form
does not have it.

Request parsing is the platform's: path ids are ``{job_id:int}`` (a segment
that is not an integer names no route -- the unified 404) bounded by the
table's key column; query strings are :class:`~hyperdjango.body.QueryParams`
models; the schedule form is a typed body. Malformed or out-of-range input is
the unified 400 naming the parameter; nothing is silently clamped, because a
clamped limit or offset silently returns the wrong page. "Does not exist" is
always 404.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Final

from hyperdjango import HyperApp, Response
from hyperdjango.audit import actor_of
from hyperdjango.body import (
    MAX_ECHOED_PARAM_LENGTH,
    QueryParams,
)
from hyperdjango.clock import utc_now
from hyperdjango.conf import NONE_LITERAL, get_setting
from hyperdjango.database import Database
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.limits import IN_LIST, PageLimit, PageOffset, bounded_row_id, max_limit
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_loads
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.request import Request
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
from hyperdjango.tenantref import TenantKind, TenantRef
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.fields import Field as VField

from . import db, operating
from .access import OPERATE, VIEW
from .admin_api import (
    PURGE_QUEUE_STATES,
    UNSET,
    AdminAPI,
    ScheduleNameTaken,
    Unset,
    validate_job_name,
)
from .asset_pages import install_asset_routes
from .attempt_logs import DEFAULT_LINES_PER_READ
from .dags import NODE_NAME, DagNotDeclared, check_dag_name, dag_run
from .db import DEFAULT_LIVENESS_GRACE_SECONDS, BoundDatabase, DagRunState, JobState
from .enqueue_rules import (
    DEFAULT_PRIORITY,
    DEFAULT_PRIORITY_CEILING,
    MAX_KEY_LENGTH,
    MAX_TIMEOUT_SECONDS,
    TagValue,
    validate_tags,
)
from .lifecycle import MARKABLE_STATES
from .models import Backfill, Dag, JobRecord
from .operating import DagRunNotFound, JobNotFound
from .schedule_spec import ScheduleSpec
from .stored_results import StoredResultCorrupt, StoredResultMissing, resolve_stored

# =============================================================================
# Bounds
# =============================================================================

#: The largest id a job row can carry: the key column's own range
#: (BIGSERIAL), read from the model.
JOB_ID_CEILING: Final = row_id_ceiling(JobRecord)
#: ...and a DAG run's and a backfill's (their own BIGSERIAL keys).
DAG_RUN_ID_CEILING: Final = row_id_ceiling(Dag)
BACKFILL_ID_CEILING: Final = row_id_ceiling(Backfill)
#: ``jorb.priority`` and the schedule's integer columns are INTEGER.
INT4_MIN, INT4_MAX = INTEGER_COLUMN_RANGES["INTEGER"]
#: ``jorb_schedule.tenant_id`` is BIGINT (``TenantColumns``).
INT8_MIN, INT8_MAX = INTEGER_COLUMN_RANGES["BIGINT"]
#: The tenant kinds the schedule form offers, in declaration order.
TENANT_KIND_VALUES: Final = tuple(kind.value for kind in TenantKind)
# jorb_queue.name is free-form text and pausing an unknown queue inserts a row
# (see queue_pause), so the name a caller can store is bounded.
MAX_QUEUE_NAME_LENGTH: Final = 255
# A schedule is addressed by its NAME on every route (its identity on every
# surface; the numeric id is internal), and the form refuses a longer one, so
# a longer ``{name}`` segment names no schedule and is refused before a query.
MAX_SCHEDULE_NAME_LENGTH: Final = 255
# A declared DAG is addressed by its NAME too, bounded by the name's own rule
# (hyperdjango.jobs.dags.DAG_NAME).
MAX_DAG_NAME_LENGTH: Final = 255
# A schedule's description is stored in jorb_schedule and rendered in every
# schedules listing: bounded, so one form post cannot grow every listing by
# the body limit.
MAX_SCHEDULE_DESCRIPTION_LENGTH: Final = 2000
# A listing's page is ``limit: PageLimit`` (1..REQUEST_MAX_LIMIT) and its skip
# ``offset: PageOffset`` (0..REQUEST_MAX_OFFSET): the platform's declared
# ceilings, read where they are enforced (hyperdjango.limits), so an operator
# lowering them for a public edge bounds the job admin too.
# The most runs one DAG's grid shows (each run is a column of the grid, each
# node a row: the page is runs x nodes cells).
MAX_GRID_RUNS: Final = 100
# The widest metrics window. This is a *cost* bound, not a datetime bound: the
# windowed statements are index-backed only while the window is small, because
# they ride time-ordered indexes whose whole value is that they stop early.
# Ask for a century and the planner correctly gives up and reads the entire
# jorb table. 90 days is longer than any retention policy this system ships
# with.
MAX_SINCE_HOURS: Final = 24 * 90
# How long any one statement of an admin request may run before the server
# cancels it (the statement_timeout of the request's transaction). See
# admin_api() for why the admin surface bounds its statements when the
# workers deliberately do not.
REQUEST_STATEMENT_TIMEOUT_SECONDS: Final = 30.0


# =============================================================================
# The routes' declared inputs
# =============================================================================


class Format(StrEnum):
    """What a listing answers with: JSON, or the htmx fragment for it."""

    JSON = "json"
    HTML = "html"


class FormatQuery(QueryParams):
    format: Format = VField(default=Format.JSON)


class JobsQuery(QueryParams):
    """Every query parameter ``/api/jobs`` reads, and nothing else.

    Every filter ``AdminAPI.list_jobs`` answers with an index is reachable:
    queue, state, the at-most-once ``idempotency_key`` and ``tag`` pairs.
    An unknown parameter is a 400 naming it (``QueryParams``):
    ``?idempotency_ke=x`` once answered with every job in the queue.
    """

    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)
    # Parsed against the JobState enum by job_state(): an unknown state would
    # otherwise reach PostgreSQL as a filter no row can match, and the
    # caller's typo would read as an empty queue.
    state: str | None = None
    # An empty value is "not filtering": `?idempotency_key=` is a form field
    # nobody filled in, and no job holds the empty string as its identity.
    idempotency_key: str | None = None
    tag: list[str] = VField(default_factory=list)
    limit: PageLimit = 50
    offset: PageOffset = 0
    format: Format = VField(default=Format.JSON)


class TrailQuery(QueryParams):
    """A job's history or steps: paged, because a durable job parked for a
    month has an unbounded trail and "one job's history" is not a bound.
    Unsaid, the page is the platform's ceiling (``REQUEST_MAX_LIMIT``)."""

    limit: PageLimit | None = None


class DeadLettersQuery(QueryParams):
    limit: PageLimit = 100
    format: Format = VField(default=Format.JSON)


class StatsQuery(QueryParams):
    since_hours: int = VField(default=24, ge=0, le=MAX_SINCE_HOURS)
    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)
    format: Format = VField(default=Format.JSON)


class SchedulesQuery(QueryParams):
    format: Format = VField(default=Format.JSON)
    # A bool read by the platform's parser (conf.parse_bool): "flase" is a
    # 400 naming the field, never read as False.
    enabled: bool | None = None
    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)


class ScheduleHistoryQuery(QueryParams):
    limit: PageLimit = 50


class DagRunsQuery(QueryParams):
    """One DAG's runs: in one state, at most ``limit``."""

    state: DagRunState | None = None
    limit: PageLimit = 50


class BackfillsQuery(QueryParams):
    """Backfills: one DAG's (``name``) or those of selections holding one
    asset (``asset``), at most ``limit``."""

    name: str | None = VField(default=None, max_length=MAX_DAG_NAME_LENGTH)
    asset: str | None = VField(default=None, max_length=128)
    limit: PageLimit = 50
    #: JSON, or the backfills page's fragment (progress bars, cancel buttons).
    format: Format = VField(default=Format.JSON)


class SlaMissesQuery(QueryParams):
    """SLA misses: one DAG's, at most ``limit``, newest first."""

    name: str | None = VField(default=None, max_length=MAX_DAG_NAME_LENGTH)
    limit: PageLimit = 50
    format: Format = VField(default=Format.JSON)


class DagTriggerIn(BaseModel):
    """``POST /api/dags/{name}/trigger``: the run's params (a JSON object)
    and the logical instant it is for (ISO 8601 with its offset; empty:
    now)."""

    params: dict[str, JSONValue] = VField(default_factory=dict)
    logical_at: str = VField(default="", max_length=64)


class BackfillIn(BaseModel):
    """``POST /api/dags/{name}/backfills``: the range (ISO 8601 instants with
    their offsets), how many runs may be live, the schedule whose ticks to
    walk when the DAG has several, and the runs' params (default: that
    schedule's kwargs)."""

    start: str = VField(min_length=1, max_length=64)
    end: str = VField(min_length=1, max_length=64)
    max_active_runs: int = VField(default=1, ge=1, le=INT4_MAX)
    schedule: str | None = VField(default=None, max_length=MAX_SCHEDULE_NAME_LENGTH)
    params: dict[str, JSONValue] | None = None


#: The longest reason an operator's act carries into the history.
MAX_REASON_LENGTH: Final = 1000


class EnqueueIn(BaseModel):
    """``POST /api/jobs``: one job by name, as ``hyper jobs jobs enqueue``
    takes it."""

    model_config = {"extra": "forbid"}

    job_name: str = VField(min_length=1, max_length=1024)
    kwargs: dict[str, JSONValue] = VField(default_factory=dict)
    queue: str = VField(
        default="default", min_length=1, max_length=MAX_QUEUE_NAME_LENGTH
    )
    priority: int = VField(default=DEFAULT_PRIORITY, ge=INT4_MIN, le=INT4_MAX)
    run_in_seconds: float | None = VField(default=None, ge=0)
    timeout_seconds: float | None = VField(default=None, gt=0, le=MAX_TIMEOUT_SECONDS)
    owner: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)
    idempotency_key: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)
    pending_key: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)
    lane: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)
    tags: dict[str, JSONValue] | None = None


class RerunIn(BaseModel):
    """``POST /api/jobs/{id}/rerun``: fresh (default) or resumed."""

    model_config = {"extra": "forbid"}

    resume: bool = False


class ForkIn(BaseModel):
    """``POST /api/jobs/{id}/fork``: what ``hyper jobs jobs fork`` takes."""

    model_config = {"extra": "forbid"}

    from_step: int | None = VField(default=None, ge=1, le=INT4_MAX)
    from_failure: bool = False
    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)
    priority: int | None = VField(default=None, ge=INT4_MIN, le=INT4_MAX)
    app_version: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)
    kwargs: dict[str, JSONValue] | None = None


class PriorityIn(BaseModel):
    """``POST /api/jobs/{id}/priority``."""

    model_config = {"extra": "forbid"}

    priority: int = VField(ge=INT4_MIN, le=INT4_MAX)


class AppVersionIn(BaseModel):
    """``POST /api/jobs/{id}/app-version``: the pin, or null to clear it."""

    model_config = {"extra": "forbid"}

    app_version: str | None = VField(default=None, max_length=MAX_KEY_LENGTH)


class MarkIn(BaseModel):
    """``POST /api/jobs/{id}/mark`` and ``POST
    /api/dag-runs/{id}/nodes/{node}/mark``: the outcome (finished,
    dead_lettered or skipped), a finished job's result, and why."""

    model_config = {"extra": "forbid"}

    state: JobState
    result: JSONValue = None
    reason: str | None = VField(default=None, max_length=MAX_REASON_LENGTH)


class ClearIn(BaseModel):
    """``POST /api/dag-runs/{id}/clear``: the nodes, and how."""

    model_config = {"extra": "forbid"}

    nodes: Annotated[list[str], IN_LIST]
    downstream: bool = True
    only_failed: bool = False
    resume: bool = False
    cancel_running: bool = False
    reason: str | None = VField(default=None, max_length=MAX_REASON_LENGTH)


class RerunRunIn(BaseModel):
    """``POST /api/dag-runs/{id}/rerun``."""

    model_config = {"extra": "forbid"}

    only_failed: bool = False
    resume: bool = False
    cancel_running: bool = False
    reason: str | None = VField(default=None, max_length=MAX_REASON_LENGTH)


class ReasonIn(BaseModel):
    """An act whose only input is why (``POST /api/dag-runs/{id}/cancel``)."""

    model_config = {"extra": "forbid"}

    reason: str | None = VField(default=None, max_length=MAX_REASON_LENGTH)


class QueueLimitsIn(BaseModel):
    """``PATCH /api/queues/{queue}/limits``: what ``hyper jobs queues
    limits`` takes. A limit is an integer or ``"none"``; one absent is left
    as it is."""

    model_config = {"extra": "forbid"}

    max_active_jobs: int | str | None = None
    rate_limit: int | str | None = None
    rate_period_seconds: float | None = VField(default=None, gt=0)
    lane_limits: bool | None = None
    max_pending_per_owner: int | str | None = None
    circuit_failure_threshold: int | str | None = None
    circuit_failure_window_seconds: int | str | None = None
    circuit_recovery_seconds: float | None = VField(default=None, gt=0)
    circuit_probe_lease_seconds: float | None = VField(default=None, gt=0)


class DagLimitsIn(BaseModel):
    """``PATCH /api/dags/{name}/limits``: an integer or ``"none"`` each;
    one absent is left as it is."""

    model_config = {"extra": "forbid"}

    max_active_runs: int | str | None = None
    max_active_jobs: int | str | None = None


class QueuePurgeIn(BaseModel):
    """``POST /api/queues/{queue}/purge``: delete the queue's jobs in these
    states (default: not started), optionally only those idle that long."""

    model_config = {"extra": "forbid"}

    states: list[JobState] = VField(
        default_factory=lambda: [JobState(s) for s in PURGE_QUEUE_STATES]
    )
    not_updated_for_days: int | None = VField(default=None, ge=0, le=INT4_MAX)


class DeadLetterSelectionIn(BaseModel):
    """``POST /api/dead-letters/retry|purge``: the dead letters among
    ``job_ids``, on ``queue``, of ``job_name`` -- every condition given. No
    condition is refused unless ``all`` says every dead letter is meant."""

    model_config = {"extra": "forbid"}

    job_ids: Annotated[list[int], IN_LIST] | None = None
    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)
    job_name: str | None = VField(default=None, max_length=1024)
    all: bool = False
    dry_run: bool = False


class LogsQuery(QueryParams):
    """``GET /api/jobs/{id}/logs``: one attempt's lines past seq ``after``
    (a page's ``next_after``)."""

    attempt: int | None = VField(default=None, ge=1, le=INT4_MAX)
    after: int = VField(default=0, ge=0, le=INT8_MAX)
    limit: PageLimit = DEFAULT_LINES_PER_READ
    format: Format = VField(default=Format.JSON)


class GridQuery(QueryParams):
    """``GET /api/dags/{name}/grid``: the newest ``limit`` runs."""

    limit: int = VField(default=25, ge=1, le=MAX_GRID_RUNS)
    format: Format = VField(default=Format.JSON)


class RunPageQuery(QueryParams):
    """``GET /api/dag-runs/{id}`` (and the run page): its format, and with
    ``format=html`` the page of its jobs the table shows."""

    format: Format = VField(default=Format.JSON)
    offset: PageOffset = 0
    limit: PageLimit = 100


class CircuitsQuery(QueryParams):
    """The circuit breakers: one queue's, or every queue's."""

    queue: str | None = VField(default=None, max_length=MAX_QUEUE_NAME_LENGTH)
    format: Format = VField(default=Format.JSON)


class ScheduleIn(BaseModel):
    """The schedule form (``schedules.html``): a urlencoded post or JSON.

    A missing or empty required field, or a number that is not an integer,
    is the unified 400 naming the field before the handler runs; whether the
    job class, cron expression and priority are acceptable is
    ``AdminAPI.create_schedule``'s to judge (its ``ValueError`` is a 400
    too), because every surface that creates a schedule shares that verb.

    The timing is ``cron`` OR ``every_seconds`` (any positive number of
    seconds, ``schedules add --every-seconds``) with an optional ``anchor`` (an ISO
    8601 instant with its offset), exactly one of the two; a form's empty
    field is the one not chosen. ``tenant_kind`` / ``tenant_id`` name the
    tenant every fired job runs inside (a kind without an id is refused; an
    id alone is a plain tenant). Each refusal is the unified 400 naming its
    field.

    Every option a schedule has is here -- the fields of
    :class:`~hyperdjango.jobs.schedule_spec.ScheduleSpec`, which the handler
    builds: ``job_name`` or ``dag_name``, ``kwargs`` (a job) or ``params``
    (a DAG run), ``capability``, ``timezone``, ``enabled``.
    """

    name: str = VField(min_length=1, max_length=MAX_SCHEDULE_NAME_LENGTH)
    # Exactly one target: the job each tick enqueues, or the declared DAG each
    # tick starts a run of (ScheduleSpec refuses both or neither, by name).
    job_name: str = VField(default="", max_length=1024)
    dag_name: str = VField(default="", max_length=MAX_DAG_NAME_LENGTH)
    # A job's arguments by name, or a DAG run's params: a JSON body's
    # objects, or the page form's textareas (their text read as one).
    kwargs: dict[str, JSONValue] = VField(default_factory=dict)
    params: dict[str, JSONValue] = VField(default_factory=dict)
    capability: str | None = VField(default=None, max_length=255)
    timezone: str = VField(default="UTC", min_length=1, max_length=64)
    enabled: bool = True
    cron: str = VField(default="", max_length=255)
    every_seconds: float | None = VField(default=None, gt=0)
    anchor: str = VField(default="", max_length=64)
    tenant_kind: str = VField(default="", max_length=16)
    tenant_id: int | None = VField(default=None, ge=INT8_MIN, le=INT8_MAX)
    queue: str = VField(
        default="default", min_length=1, max_length=MAX_QUEUE_NAME_LENGTH
    )
    priority: int = VField(default=DEFAULT_PRIORITY, ge=INT4_MIN, le=INT4_MAX)
    description: str | None = VField(
        default=None, max_length=MAX_SCHEDULE_DESCRIPTION_LENGTH
    )
    max_active_runs: int = VField(default=1, ge=INT4_MIN, le=INT4_MAX)
    jitter_seconds: int = VField(default=0, ge=INT4_MIN, le=INT4_MAX)
    backfill_limit: int = VField(default=0, ge=INT4_MIN, le=INT4_MAX)
    backpressure_threshold: int = VField(default=1000, ge=INT4_MIN, le=INT4_MAX)
    disable_after_failures: int = VField(default=5, ge=INT4_MIN, le=INT4_MAX)


# =============================================================================
# Parsing the parts a declaration cannot say
# =============================================================================


def _bad_request(name: str, message: str) -> HTTPException:
    """The unified 400 naming ``name``, the shape ``limits`` refuses with."""
    return HTTPException(400, message, errors={name: [message]})


@dataclass(slots=True)
class ScheduleFormParts:
    """What the schedule form says that its fields do not type: the timing
    (a cron expression, or an interval and its anchor) and the tenant."""

    cron: str | None
    every_seconds: float | None
    anchor: datetime | None
    tenant: TenantRef | None

    def __init__(
        self,
        cron: str | None,
        every_seconds: float | None,
        anchor: datetime | None,
        tenant: TenantRef | None,
    ) -> None:
        """The generated signature, written out: built once per request."""
        self.cron = cron
        self.every_seconds = every_seconds
        self.anchor = anchor
        self.tenant = tenant


def schedule_form_parts(body: ScheduleIn) -> ScheduleFormParts:
    """The form's timing and tenant, or the unified 400 naming the field --
    the refusals ``hyper jobs schedules add`` makes of its arguments."""
    if bool(body.job_name) == bool(body.dag_name):
        message = (
            "a schedule fires a job or a DAG: give exactly one of job_name and dag_name"
        )
        raise HTTPException(
            400, message, errors={"job_name": [message], "dag_name": [message]}
        )
    cron = body.cron.strip() or None
    every = body.every_seconds
    if (cron is None) == (every is None):
        message = (
            "give exactly one timing: a cron expression, or every_seconds"
            if cron is None
            else "a schedule has a cron expression OR every_seconds, not both"
        )
        raise HTTPException(
            400, message, errors={"cron": [message], "every_seconds": [message]}
        )
    anchor: datetime | None = None
    if body.anchor.strip():
        if every is None:
            raise _bad_request(
                "anchor",
                "anchor counts every_seconds' ticks; a cron expression has none",
            )
        try:
            anchor = datetime.fromisoformat(body.anchor.strip())
        except ValueError as e:
            raise _bad_request(
                "anchor", f"anchor {body.anchor!r} is not an ISO 8601 instant: {e}"
            ) from e
        if anchor.tzinfo is None:
            raise _bad_request(
                "anchor",
                f"anchor {body.anchor!r} names no instant: give its offset "
                "(2026-01-01T02:00:00+00:00)",
            )
    tenant: TenantRef | None = None
    kind_text = body.tenant_kind.strip()
    if body.tenant_id is None:
        if kind_text:
            raise _bad_request(
                "tenant_id",
                f"tenant_kind {kind_text!r} names no tenant: give tenant_id",
            )
    else:
        try:
            kind = TenantKind(kind_text) if kind_text else TenantKind.TENANT
        except ValueError as e:
            raise _bad_request(
                "tenant_kind",
                f"tenant_kind {kind_text!r} is not one of "
                f"{', '.join(k.value for k in TenantKind)}",
            ) from e
        tenant = TenantRef(body.tenant_id, kind=kind)
    return ScheduleFormParts(cron, every, anchor, tenant)


def limit_field(name: str, value: int | str | None) -> int | None | Unset:
    """A limit a body sets: absent (None) leaves it alone, ``none`` is no
    limit, anything else is the integer it spells -- or the unified 400
    naming ``name``. ``none`` is the one spelling of "no limit", as on the
    command line (``queues limits --max-active-jobs none``)."""
    if value is None:
        return UNSET
    if isinstance(value, bool):
        raise _bad_request(name, f"{name} is an integer or 'none', got {value!r}")
    if isinstance(value, int):
        return value
    if value == NONE_LITERAL:
        return None
    try:
        return int(value)
    except ValueError:
        raise _bad_request(
            name,
            f"{name} is an integer or 'none', got {value[:MAX_ECHOED_PARAM_LENGTH]!r}",
        ) from None


def dag_id_in_range(dag_id: int) -> int:
    """A DAG run id the router parsed, bounded by ``jorb_dag.id``'s range."""
    return bounded_row_id(dag_id, name="dag_id", hi=DAG_RUN_ID_CEILING, lo=0)


def job_id_in_range(job_id: int) -> int:
    """A job id the router parsed, bounded by ``jorb.id``'s range.

    Zero is allowed through: it is a well-formed id no row holds, so it is a
    404 like any other missing job, not a malformed request.
    """
    return bounded_row_id(job_id, name="job_id", hi=JOB_ID_CEILING, lo=0)


def instant_field(name: str, raw: str) -> datetime:
    """``raw`` as an aware instant, or the unified 400 naming ``name``."""
    try:
        value = datetime.fromisoformat(raw.strip())
    except ValueError as e:
        raise _bad_request(
            name, f"{name} {raw!r} is not an ISO 8601 instant: {e}"
        ) from e
    if value.tzinfo is None:
        raise _bad_request(
            name,
            f"{name} {raw!r} names no instant: give its offset "
            "(2026-11-01T02:00:00+00:00)",
        )
    return value


def dag_name_in_range(name: str) -> str:
    """The ``{name}`` path segment of a DAG route, or the 400 when it is no
    DAG name at all."""
    try:
        return check_dag_name(name)
    except ValueError as e:
        raise _bad_request("name", str(e)) from e


def schedule_name_in_range(name: str) -> str:
    """The ``{name}`` path segment, or the 400 if it is over-long."""
    if len(name) > MAX_SCHEDULE_NAME_LENGTH:
        raise _bad_request(
            "name",
            f"Invalid schedule name: longer than {MAX_SCHEDULE_NAME_LENGTH} characters",
        )
    return name


def job_state(raw: str | None) -> str | None:
    """The ``state`` filter parsed against the JobState enum, or the 400
    naming the states it may be. An empty value is "not filtering"."""
    if not raw:
        return None
    try:
        return str(db.JobState(raw))
    except ValueError:
        valid = ", ".join(s.value for s in db.JobState)
        raise _bad_request(
            "state",
            f"Invalid state: {raw[:MAX_ECHOED_PARAM_LENGTH]!r} "
            f"(expected one of: {valid})",
        ) from None


def queue_name_in_range(queue: str) -> str:
    """The ``{queue}`` path segment, or the 400 if it is over-long."""
    if len(queue) > MAX_QUEUE_NAME_LENGTH:
        raise _bad_request(
            "queue",
            f"Invalid queue name: longer than {MAX_QUEUE_NAME_LENGTH} characters",
        )
    return queue


def parse_tags(pairs: list[str]) -> dict[str, TagValue] | None:
    """Repeated ``tag=key=value`` parameters as a tags filter, or the 400.

    THE ENCODING IS THE CLI's, written for a URL. ``hyper jobs jobs list --tag
    customer=acme --tag region=eu`` is ``?tag=customer%3Dacme&tag=region%3Deu``
    -- one parameter per pair, repeated, because that is what `--tag`
    repeated means and because a single packed parameter would need a
    separator that cannot appear in a tag value. Repetition ANDs: the filter
    matches jobs CONTAINING every pair, so extra tags on the job are fine.

    Values go through JSON first, exactly as `cli.parse_tags` does, so a tag
    stored as a number or a boolean is reachable (``tag=batch%3D7`` finds the
    number 7) and anything JSON does not recognise stays the plain string it
    looked like. A value that must be the *string* "7" is written the way
    JSON writes it: ``tag=batch%3D%227%22``.

    Not shared with `cli.parse_tags` on purpose: that one reports a malformed
    pair through `fail()`, which exits the process -- right for a command,
    fatal for a server that has to answer 400 and stay up. The syntax it
    accepts is deliberately identical, so an operator moving a filter from
    the shell into the dashboard is not learning a second one.
    """
    if not pairs:
        return None
    tags: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise _bad_request(
                "tag",
                f"Malformed tag {pair[:MAX_ECHOED_PARAM_LENGTH]!r}: expected "
                f"key=value, url-encoded (tag=customer%3Dacme)",
            )
        try:
            value: Any = fast_json_loads(raw)
        except ValueError:
            value = raw  # a bare word, which is the common case
        if isinstance(value, dict | list):
            # The same shape enqueue_rules.validate_tags refuses downstream,
            # refused here so it is a 400 naming the pair rather than a
            # ValueError escaping list_jobs as a 500.
            raise _bad_request(
                "tag",
                f"Malformed tag {pair[:MAX_ECHOED_PARAM_LENGTH]!r}: tag values "
                f"must be a string, number, boolean or null, not an object or "
                f"an array",
            )
        tags[key] = value
    try:
        # A filter no stored tag could match -- too many, a key or text past
        # its bound, an integer past 64 bits -- is the 400 too, by the one
        # rule the enqueue applies.
        return validate_tags(tags)
    except ValueError as refused:
        raise _bad_request(
            "tag", f"Malformed tag: {str(refused)[:MAX_ECHOED_PARAM_LENGTH]}"
        ) from refused


# =============================================================================
# One request's AdminAPI
# =============================================================================


@dataclass(frozen=True, slots=True)
class WebAdminSettings:
    """What the deployment declares that the admin surface judges by.

    priority_ceiling: the priority ceiling this fleet's workers run with (`hyper jobs worker
        --priority-ceiling`, default 1000). Schedules are refused above it, because
        every firing of such a schedule mints a job nobody claims.
    liveness_grace_seconds: seconds without a heartbeat before the workers
        page calls a worker dead (`liveness_grace_seconds` in jobs.toml).
        It has to be the number `hyper jobs monitor` sweeps with: this page is where
        an operator looks to decide whether a worker is gone.
    live_url: the pages' link to the live dashboard (empty: none).
    """

    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    liveness_grace_seconds: float = DEFAULT_LIVENESS_GRACE_SECONDS
    #: Where the pages' "Live" link goes: the front's own dashboard
    #: (``/live``), the standalone feed server's (``hyper jobs web
    #: --live-url``), or nowhere (empty: no link).
    live_url: str = "/live"


@asynccontextmanager
async def admin_api(
    settings: WebAdminSettings, database: Database
) -> AsyncIterator[AdminAPI]:
    """One request's AdminAPI, inside one transaction on the front's jobs
    ``database`` (the application's own, or the one ``JOB_ENGINE_DATABASE_URL``
    names: ``front.install_front``) whose every statement is bounded by
    :data:`REQUEST_STATEMENT_TIMEOUT_SECONDS`.

    The bound is set HERE and not on the Database: workers legitimately hold
    a statement for as long as a job takes, so a database-wide default would
    kill real work. An admin request is the opposite -- every statement on
    this surface answers a dashboard, and one that cannot answer in 30
    seconds is either a bug or an attack. Either way it must not keep a
    pooled connection. A statement cut off at the bound raises out of the
    block and the request's transaction rolls back.

    A handler raises out of this block rather than catching a database error
    inside it: a failed statement aborts the transaction, and the block's
    COMMIT is then a rollback.
    """
    async with database.transaction(
        statement_timeout_seconds=REQUEST_STATEMENT_TIMEOUT_SECONDS
    ):
        yield AdminAPI(
            database,
            priority_ceiling=settings.priority_ceiling,
            liveness_grace_seconds=settings.liveness_grace_seconds,
        )


async def job_or_404(api: AdminAPI, job_id: int) -> dict[str, Any]:
    """The job row, or the 404 -- so "no such job" is a 404 on every route
    (400 is reserved for malformed input)."""
    job = await api.get_job(job_id)
    if not job:
        raise HTTPException(404, f"Job {job_id} not found")
    return job


async def dag_or_404(api: AdminAPI, name: str) -> dict[str, Any]:
    """The declared DAG's definition row, or the 404."""
    definition = await api.get_dag_definition(name)
    if definition is None:
        raise HTTPException(404, f"DAG {name!r} not found")
    return definition


async def schedule_or_404(api: AdminAPI, name: str) -> dict[str, Any]:
    """The schedule row, or the 404."""
    schedule = await api.get_schedule(name)
    if not schedule:
        raise HTTPException(404, f"Schedule {name!r} not found")
    return schedule


async def with_display_state(
    api: AdminAPI, jobs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add the state name the platform actually uses to each job row.

    `jorb.state` has no 'scheduled' value: a job parked in the future --
    retry backoff, enqueue-at -- is stored as `queued` with `run_at` ahead
    of now. Rendering that enum raw put a `queued` badge on work nothing will
    claim for an hour, so a table of deferred retries read as a backlog, and
    it disagreed with the queues table one page over, which counts those
    rows as `scheduled` (db.QUEUE_STATS_SQL) like `hyper jobs queues` and the
    /metrics scrape do.

    The cutoff is the DATABASE's clock, one `SELECT now()`, and not this
    process's: `run_at` was written by the database, every other surface
    compares it against `now()` there. Only asked when there are rows to
    badge.
    """
    if not jobs:
        return jobs
    now = await api.db.query_val("SELECT now()")
    for job in jobs:
        job["display_state"] = (
            "scheduled"
            if job["state"] == "queued" and datetime.fromisoformat(job["run_at"]) > now
            else job["state"]
        )
    return jobs


# =============================================================================
# The routes
# =============================================================================

#: Who may read, and who may act. Each is the whole guard of its routes. A
#: page sends an anonymous browser to the sign-in page (with ``next``) where
#: an API route answers 401.
SIGN_IN_PAGE: Final = "/auth/login"
PAGE = (Require.authenticated(redirect_url=SIGN_IN_PAGE), Require.permission(VIEW))
READ = (Require.authenticated(), Require.permission(VIEW))
ACT = (Require.authenticated(), Require.permission(OPERATE))


def install_web_admin(
    app: HyperApp, settings: WebAdminSettings, jobs_db: BoundDatabase
) -> PrometheusSink:
    """Put the JSON API, its fragments, the actions and ``/metrics`` on
    ``app``, every route reading ``jobs_db`` (the front's jobs database, bound
    at startup). Returns the Prometheus sink serving ``/metrics``.

    The fragments render ``fragments/*.html`` through ``app``'s template
    engine (``app.py`` points it at the packaged templates).
    """

    def fragment(template: str, **context: Any) -> Response:
        """A packaged fragment, autoescaped: every value goes in raw."""
        return app.render(template, context)

    def queues_table(stats: list[dict[str, Any]]) -> Response:
        """The queues fragment: three routes swap it into #queues-table."""
        return fragment("fragments/queues_table.html", stats=stats)

    def dead_letters_table(jobs: list[dict[str, Any]]) -> Response:
        """The dead letters fragment: two routes swap it into
        #dead-letters-table."""
        return fragment("fragments/dead_letters_table.html", jobs=jobs)

    def schedules_table(schedules: list[dict[str, Any]]) -> Response:
        """The schedules fragment: every schedule route swaps it in."""
        return fragment("fragments/schedules_table.html", schedules=schedules)

    async def schedules_listing(q: SchedulesQuery) -> Response:
        async with admin_api(settings, jobs_db.database) as api:
            schedules = await api.list_schedules(
                enabled=q.enabled, queue=q.queue or None
            )
            if q.format is Format.HTML:
                return schedules_table(schedules)
            return Response.json(schedules)

    # ── Pages ───────────────────────────────────────────────────────────────

    def page(request: Request, template: str, title: str, **context: Any) -> Response:
        """A page: base.html's shell (nav, the one stylesheet, the one htmx
        tag) around the page's fragments, with the signed-in account and the
        CSRF token the htmx actions echo (``csrf_header``)."""
        return app.render(
            template,
            {
                "title": title,
                "active": request.path,
                "csrf_header": get_setting("CSRF_HEADER_NAME"),
                "live_url": settings.live_url,
                **context,
            },
            request=request,
        )

    @app.get("/")
    @guard(*PAGE)
    async def index(request: Request) -> Response:
        return page(request, "index.html", "Dashboard")

    @app.get("/jobs")
    @guard(*PAGE)
    async def jobs_page(request: Request) -> Response:
        return page(request, "jobs.html", "Jobs")

    @app.get("/queues")
    @guard(*PAGE)
    async def queues_page(request: Request) -> Response:
        """Queue depths plus the pause/resume controls."""
        return page(request, "queues.html", "Queues")

    @app.get("/workers")
    @guard(*PAGE)
    async def workers_page(request: Request) -> Response:
        """The jorb_worker registry."""
        return page(request, "workers.html", "Workers")

    @app.get("/dead-letters")
    @guard(*PAGE)
    async def dead_letters_page(request: Request) -> Response:
        """Terminal dead-lettered jobs (retries exhausted)."""
        return page(request, "dead_letters.html", "Dead letters")

    @app.get("/schedules")
    @guard(*PAGE)
    async def schedules_page(request: Request) -> Response:
        """The schedules, and the form that states the fleet's ceiling."""
        return page(
            request,
            "schedules.html",
            "Schedules",
            priority_ceiling=settings.priority_ceiling,
            tenant_kinds=TENANT_KIND_VALUES,
        )

    # ── Prometheus ──────────────────────────────────────────────────────────

    # The platform's exposition: the telemetry registry's own series, then
    # every scrape-time collector -- the job engine's are registered at the front's
    # startup (hyperdjango.jobs.metrics.register_jobs_collectors). Each collector is
    # cached for its ttl, bounded by its timeout and isolated: one whose query
    # fails is absent from this scrape while the rest are served.
    sink = PrometheusSink()
    # The scrape is a MACHINE's route: gated by the platform's scrape token
    # (TELEMETRY_SCRAPE_TOKEN, `Authorization: Scrape <token>`), which
    # Prometheus can present and `hyper doctor` presents too — a sign-in it
    # cannot hold. Anything else is the unified 404 (a gated route is not
    # advertised); with no token configured it is served only with DEBUG on.
    app.mount_metrics(sink.handler)

    # ── Jobs ────────────────────────────────────────────────────────────────

    @app.get("/api/jobs")
    @guard(*READ)
    async def jobs_list(request: Request, q: JobsQuery) -> Response:
        """List jobs (JSON or the jobs fragment)."""
        tags = parse_tags(q.tag)
        state = job_state(q.state)
        async with admin_api(settings, jobs_db.database) as api:
            jobs = await api.list_jobs(  # bounded: q.limit <= REQUEST_MAX_LIMIT, q.offset <= REQUEST_MAX_OFFSET (PageLimit/PageOffset)
                queue=q.queue,
                state=state,
                idempotency_key=q.idempotency_key or None,
                tags=tags,
                limit=q.limit,
                offset=q.offset,
            )
            if q.format is Format.HTML:
                return fragment(
                    "fragments/jobs_table.html",
                    jobs=await with_display_state(api, jobs),
                )
            return Response.json(jobs)

    @app.get("/api/jobs/{job_id:int}")
    @guard(*READ)
    async def job_get(request: Request, job_id: int) -> Response:
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            return Response.json(await job_or_404(api, job_id))

    @app.get("/api/jobs/{job_id:int}/result")
    @guard(*READ)
    async def job_result(request: Request, job_id: int) -> Response:
        """The job's result as its task returned it: a stored result read
        from its store and checked against its size and SHA-256 (a missing
        object 404, a changed one 409), an inline result as it is."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            job = await job_or_404(api, job_id)
            try:
                value = await resolve_stored(api.db, job["result"])
            except StoredResultMissing as missing:
                return Response.error(404, str(missing))
            except StoredResultCorrupt as corrupt:
                return Response.error(409, str(corrupt))
        return Response.json(value)

    @app.get("/api/jobs/{job_id:int}/history")
    @guard(*READ)
    async def job_history(request: Request, job_id: int, q: TrailQuery) -> Response:
        """A job's transition history (jorb_history, oldest first), paged."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            await job_or_404(api, job_id)
            return Response.json(await api.get_job_history(job_id, limit=q.limit))

    @app.get("/api/jobs/{job_id:int}/steps")
    @guard(*READ)
    async def job_steps(request: Request, job_id: int, q: TrailQuery) -> Response:
        """A job's DXE step checkpoints (jorb_step, in sequence order), paged
        for the same reason as the history: a long-running durable machine
        writes a checkpoint per step, without limit."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            await job_or_404(api, job_id)
            return Response.json(await api.get_job_steps(job_id, limit=q.limit))

    @app.post("/api/jobs/{job_id:int}/retry")
    @guard(*ACT)
    async def job_retry(request: Request, job_id: int) -> Response:
        """Retry a job (404 if it does not exist, 400 if its state forbids it)."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.retry_job(job_id, actor=actor_of(request))
        return Response.json(outcome.to_json())

    @app.post("/api/jobs/{job_id:int}/cancel")
    @guard(*ACT)
    async def job_cancel(request: Request, job_id: int) -> Response:
        """Cancel a job (404 if it does not exist, 400 if it is terminal)."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.cancel_job(job_id, actor=actor_of(request))
        return Response.json(outcome.to_json())

    @app.delete("/api/jobs/{job_id:int}")
    @guard(*ACT)
    async def job_delete(request: Request, job_id: int) -> Response:
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.delete_job(job_id)
        return Response.json(outcome.to_json())

    # ── Queues ──────────────────────────────────────────────────────────────

    @app.get("/api/queues")
    @guard(*READ)
    async def queues_list(request: Request, q: FormatQuery) -> Response:
        """Queue statistics, with the paused/limit control-plane columns."""
        async with admin_api(settings, jobs_db.database) as api:
            stats = await api.queue_stats()
            if q.format is Format.HTML:
                return queues_table(stats)
            return Response.json(stats)

    @app.get("/api/queues/{queue}/stats")
    @guard(*READ)
    async def queue_stats(request: Request, queue: str) -> Response:
        queue = queue_name_in_range(queue)
        async with admin_api(settings, jobs_db.database) as api:
            return Response.json(await api.queue_stats(queue=queue))

    @app.post("/api/queues/{queue}/pause")
    @guard(*ACT)
    async def queue_pause(request: Request, queue: str, q: FormatQuery) -> Response:
        """Pause a queue (workers stop claiming from it immediately).

        Queues are implicit -- they exist because a job names them -- so
        pausing a queue that has never been used is *deliberately* allowed:
        it is how an operator stops work before the first job is enqueued.
        The upsert therefore creates the jorb_queue control row on demand,
        and the queue name is length-bounded (MAX_QUEUE_NAME_LENGTH).
        """
        queue = queue_name_in_range(queue)
        async with admin_api(settings, jobs_db.database) as api:
            control = await api.pause_queue(queue)
            if q.format is Format.HTML:
                return queues_table(await api.queue_stats())
            return Response.json(control.to_json())

    @app.post("/api/queues/{queue}/resume")
    @guard(*ACT)
    async def queue_resume(request: Request, queue: str, q: FormatQuery) -> Response:
        """Resume a paused queue (creates the control row if absent, exactly
        like queue_pause, and bounds the queue name the same way)."""
        queue = queue_name_in_range(queue)
        async with admin_api(settings, jobs_db.database) as api:
            control = await api.resume_queue(queue)
            if q.format is Format.HTML:
                return queues_table(await api.queue_stats())
            return Response.json(control.to_json())

    # ── Circuit breakers ────────────────────────────────────────────────────

    def circuits_table(circuits: list[dict[str, Any]]) -> Response:
        """The circuits fragment: listed and reset routes swap it into
        #circuits-table."""
        return fragment("fragments/circuits_table.html", circuits=circuits)

    @app.get("/api/circuits")
    @guard(*READ)
    async def circuits_list(request: Request, q: CircuitsQuery) -> Response:
        """The per-(queue, job_name) circuit breakers (jorb_circuit), with
        whether each is holding its class's jobs right now."""
        async with admin_api(settings, jobs_db.database) as api:
            circuits = await api.list_circuits(q.queue or None)
            if q.format is Format.HTML:
                return circuits_table(circuits)
            return Response.json(circuits)

    @app.post("/api/circuits/{queue}/{job_name}/reset")
    @guard(*ACT)
    async def circuit_reset(
        request: Request, queue: str, job_name: str, q: FormatQuery
    ) -> Response:
        """Close one circuit by hand; its held jobs are claimed on the next
        claim. 404 when the (queue, job_name) has no circuit."""
        queue = queue_name_in_range(queue)
        try:
            job_name = validate_job_name(job_name)
        except ValueError as exc:
            raise _bad_request("job_name", str(exc)) from exc
        async with admin_api(settings, jobs_db.database) as api:
            reset = await api.reset_circuit(queue, job_name)
            if q.format is Format.HTML:
                return circuits_table(await api.list_circuits())
            return Response.json(reset.to_json())

    # ── Workers ─────────────────────────────────────────────────────────────

    @app.get("/api/workers")
    @guard(*READ)
    async def workers_list(request: Request, q: FormatQuery) -> Response:
        """Workers from the jorb_worker registry."""
        async with admin_api(settings, jobs_db.database) as api:
            workers = await api.list_workers()
            if q.format is Format.HTML:
                return fragment("fragments/workers_table.html", workers=workers)
            return Response.json(workers)

    @app.get("/api/workers/stats")
    @guard(*READ)
    async def workers_stats(request: Request, q: FormatQuery) -> Response:
        async with admin_api(settings, jobs_db.database) as api:
            stats = await api.worker_stats()
            if q.format is Format.HTML:
                return fragment("fragments/worker_stats.html", stats=stats)
            return Response.json(stats)

    # ── Dead letters ────────────────────────────────────────────────────────

    @app.get("/api/dead-letters")
    @guard(*READ)
    async def dead_letters_list(request: Request, q: DeadLettersQuery) -> Response:
        """The dead-lettered jobs (the terminal dead-lettered state)."""
        async with admin_api(settings, jobs_db.database) as api:
            letters = api.dead_letters
            jobs = [letters.describe(j) for j in await letters.list(limit=q.limit)]
            if q.format is Format.HTML:
                return dead_letters_table(jobs)
            return Response.json(jobs)

    @app.post("/api/dead-letters/{job_id:int}/retry")
    @guard(*ACT)
    async def dead_letter_retry(
        request: Request, job_id: int, q: FormatQuery
    ) -> Response:
        """Requeue a dead-lettered job (the same row, errors reset): its
        ``RequeueOutcome``. 404 if the job does not exist, 400 if it exists
        but is not dead-lettered (``AdminAPI.retry_dead_letter`` refuses by
        name, decided by the statement)."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.retry_dead_letter(job_id, actor=actor_of(request))
            if q.format is Format.HTML:
                # Refresh the dead letters table for the htmx buttons.
                letters = api.dead_letters
                return dead_letters_table(
                    [letters.describe(j) for j in await letters.list(limit=100)]
                )
        return Response.json(outcome.to_json())

    # ── Stats (the JSON / fragment view, not the Prometheus scrape) ─────────

    @app.get("/api/stats")
    @guard(*READ)
    async def stats_view(request: Request, q: StatsQuery) -> Response:
        # jorb timestamps are timestamptz, so this window bound is AWARE: a
        # naive value is refused on a timestamptz bind by the platform driver.
        since = utc_now() - timedelta(hours=q.since_hours)
        async with admin_api(settings, jobs_db.database) as api:
            # `state_counts` already reports deferred rows as 'scheduled'
            # rather than 'queued' -- the split is in get_stats' GROUP BY,
            # so every surface that calls it agrees.
            stats = await api.get_stats(since=since, queue=q.queue)
            if q.format is Format.HTML:
                return fragment("fragments/stats.html", stats=stats)
            return Response.json(stats)

    # ── Schedules ───────────────────────────────────────────────────────────

    @app.get("/api/schedules")
    @guard(*READ)
    async def schedules_list(request: Request, q: SchedulesQuery) -> Response:
        return await schedules_listing(q)

    @app.get("/api/schedules/{name}")
    @guard(*READ)
    async def schedule_get(request: Request, name: str) -> Response:
        name = schedule_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            return Response.json(await schedule_or_404(api, name))

    @app.post("/api/schedules")
    @guard(*ACT)
    async def schedule_create(
        request: Request, body: ScheduleIn, q: FormatQuery
    ) -> Response:
        """Create a schedule: 201 with the schedule as JSON (the row
        ``AdminAPI.create_schedule`` wrote), 400 for a refused field, 409 for
        a taken name -- or, with ``format=html`` (the schedules page's form),
        the refreshed schedules fragment. An API caller is answered in JSON:
        the fragment used to be every caller's answer."""
        # The try is OUTSIDE the request's transaction (see admin_api): a
        # duplicate name is a failed INSERT, which aborts the transaction, so
        # it is answered once the block has rolled back.
        parts = schedule_form_parts(body)
        try:
            spec = ScheduleSpec(
                name=body.name,
                job_name=body.job_name or None,
                dag_name=body.dag_name or None,
                cron=parts.cron,
                every_seconds=parts.every_seconds,
                anchor=parts.anchor,
                timezone=body.timezone,
                tenant=parts.tenant,
                queue=body.queue,
                kwargs=body.kwargs,
                params=body.params,
                priority=body.priority,
                capability=body.capability or None,
                enabled=body.enabled,
                description=body.description,
                max_active_runs=body.max_active_runs,
                jitter_seconds=body.jitter_seconds,
                backfill_limit=body.backfill_limit,
                backpressure_threshold=body.backpressure_threshold,
                disable_after_failures=body.disable_after_failures,
            )
            async with admin_api(settings, jobs_db.database) as api:
                created = await api.create_schedule(spec, created_by=actor_of(request))
                if q.format is not Format.HTML:
                    return Response.json(created, status=201)
                return schedules_table(await api.list_schedules())
        except ScheduleNameTaken:
            return Response.error(409, f"Schedule {body.name!r} already exists")
        except ValueError as e:
            return Response.error(400, str(e))

    @app.post("/api/schedules/{name}/enable")
    @guard(*ACT)
    async def schedule_enable(
        request: Request, name: str, q: SchedulesQuery
    ) -> Response:
        """Enable a schedule: the schedule as JSON (404 for none), or with
        ``format=html`` (the schedules page's buttons) the refreshed listing."""
        name = schedule_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            schedule = await api.enable_schedule(name)
        if q.format is Format.HTML:
            return await schedules_listing(q)
        return Response.json(schedule.to_json())

    @app.post("/api/schedules/{name}/disable")
    @guard(*ACT)
    async def schedule_disable(
        request: Request, name: str, q: SchedulesQuery
    ) -> Response:
        """Disable a schedule: its ScheduleSwitched as JSON (404 for none),
        or with ``format=html`` the refreshed listing."""
        name = schedule_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            schedule = await api.disable_schedule(name)
        if q.format is Format.HTML:
            return await schedules_listing(q)
        return Response.json(schedule.to_json())

    @app.delete("/api/schedules/{name}")
    @guard(*ACT)
    async def schedule_delete(
        request: Request, name: str, q: SchedulesQuery
    ) -> Response:
        """Delete a schedule: ``{name, deleted}`` (404 for none), or with
        ``format=html`` the refreshed listing."""
        name = schedule_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            deleted = await api.delete_schedule(name)
        if q.format is Format.HTML:
            return await schedules_listing(q)
        return Response.json(deleted.to_json())

    @app.get("/api/schedules/{name}/history")
    @guard(*READ)
    async def schedule_history(
        request: Request, name: str, q: ScheduleHistoryQuery
    ) -> Response:
        """A schedule's execution log. Deliberately does not check that the
        schedule exists: an unknown name answers 200 with an empty log, the
        same as a schedule that has never run."""
        name = schedule_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            return Response.json(await api.get_schedule_history(name, limit=q.limit))

    # ── DAGs ────────────────────────────────────────────────────────────────

    @app.get("/api/dags")
    @guard(*READ)
    async def dags_list(request: Request, q: FormatQuery) -> Response:
        """Every declared DAG with its node count and live runs (JSON, or
        the DAGs page's fragment)."""
        async with admin_api(settings, jobs_db.database) as api:
            definitions = await api.list_dag_definitions()
        if q.format is Format.HTML:
            return fragment("fragments/dags_table.html", dags=definitions)
        return Response.json(definitions)

    @app.get("/api/dags/{name}")
    @guard(*READ)
    async def dag_get(request: Request, name: str) -> Response:
        """One declared DAG: its definition and the versions its runs were
        built from."""
        name = dag_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            definition = await dag_or_404(api, name)
            versions = await api.dag_versions(name)
        return Response.json({**definition, "versions": versions})

    @app.get("/api/dags/{name}/runs")
    @guard(*READ)
    async def dag_runs(request: Request, name: str, q: DagRunsQuery) -> Response:
        """One DAG's runs, newest first, with their stored state."""
        name = dag_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            await dag_or_404(api, name)
            runs = await api.list_dag_runs(name, q.state, limit=q.limit)
        return Response.json([r.to_json() for r in runs])

    @app.post("/api/dags/{name}/trigger")
    @guard(*ACT)
    async def dag_trigger(request: Request, name: str, body: DagTriggerIn) -> Response:
        """Start a run: 201 with ``{dag_id, created}`` (``DagRunCreated``, the
        answer of every surface's trigger; 200 when a
        run for that logical instant already existed and is answered), 404
        for an undeclared DAG, 400 for refused params."""
        name = dag_name_in_range(name)
        logical_at = (
            instant_field("logical_at", body.logical_at)
            if body.logical_at.strip()
            else None
        )
        try:
            async with admin_api(settings, jobs_db.database) as api:
                outcome = await api.trigger_dag(
                    name, params=body.params, logical_at=logical_at
                )
        except DagNotDeclared as e:
            return Response.error(404, str(e))
        except ValueError as e:
            return Response.error(400, str(e))
        return Response.json(outcome.to_json(), status=201 if outcome.created else 200)

    @app.get("/api/dag-runs/{dag_id:int}")
    @guard(*READ)
    async def dag_run_get(request: Request, dag_id: int, q: RunPageQuery) -> Response:
        """One run (``DagRunDetail``: its state, identity, interval, params,
        the graph it was built from and ONE PAGE of its jobs, ``offset`` /
        ``limit`` -- a mapped node gives a run thousands, so JSON pages them as
        the page does) -- or, with ``format=html``, the run page's fragment
        (graph, gantt and the same page of its jobs, with the operator's
        actions for one who may act)."""
        dag_id = dag_id_in_range(dag_id)
        if q.format is Format.HTML:
            return await run_fragment(request, dag_id, q.offset, q.limit)
        async with admin_api(settings, jobs_db.database) as api:
            run = await api.get_dag_run(
                dag_id, jobs_offset=q.offset, jobs_limit=q.limit
            )
        if run is None:
            raise HTTPException(404, f"DAG run {dag_id} not found")
        return Response.json(run.to_json())

    @app.get("/api/backfills")
    @guard(*READ)
    async def backfills_list(request: Request, q: BackfillsQuery) -> Response:
        """Backfills with their progress, newest first (JSON, or the
        backfills page's fragment)."""
        async with admin_api(settings, jobs_db.database) as api:
            rows = await api.list_backfills(q.name, limit=q.limit, asset=q.asset)
        if q.format is Format.HTML:
            return backfills_table(request, rows)
        return Response.json(rows)

    @app.get("/api/sla-misses")
    @guard(*READ)
    async def sla_misses_list(request: Request, q: SlaMissesQuery) -> Response:
        """SLA misses, newest first: each run (or node) not finished by its
        SLA instant, what it was doing then, and whether its run is still
        going (``open``)."""
        async with admin_api(settings, jobs_db.database) as api:
            misses = await api.list_sla_misses(q.name, limit=q.limit)
        return Response.json([m.to_json() for m in misses])

    @app.post("/api/dags/{name}/backfills")
    @guard(*ACT)
    async def backfill_create(
        request: Request, name: str, body: BackfillIn
    ) -> Response:
        """Backfill a DAG over a range of its schedule's ticks: 201 with the
        backfill and its progress, 404 for an undeclared DAG, 400 for a range
        or a schedule it refuses."""
        name = dag_name_in_range(name)
        start = instant_field("start", body.start)
        end = instant_field("end", body.end)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                await dag_or_404(api, name)
                row = await api.create_backfill(
                    name,
                    start=start,
                    end=end,
                    max_active_runs=body.max_active_runs,
                    schedule=body.schedule,
                    params=body.params,
                    created_by=actor_of(request),
                )
        except ValueError as e:
            return Response.error(400, str(e))
        return Response.json(row, status=201)

    @app.post("/api/backfills/{backfill_id:int}/cancel")
    @guard(*ACT)
    async def backfill_cancel(request: Request, backfill_id: int) -> Response:
        """Cancel a running backfill and its live runs (404 when it is not
        running)."""
        backfill_id = bounded_row_id(
            backfill_id, name="backfill_id", hi=BACKFILL_ID_CEILING, lo=0
        )
        try:
            async with admin_api(settings, jobs_db.database) as api:
                row = await api.cancel_backfill(backfill_id, actor=actor_of(request))
        except LookupError as e:
            return Response.error(404, str(e))
        return Response.json(row)

    # ── Operating (every acting verb the CLI has) ───────────────────────────
    #
    # Each is the AdminAPI verb the CLI calls, behind jobs.operate; the
    # operator's acts on runs and jobs are recorded with the signed-in
    # account (an API key's owner) as their actor. A refusal is the unified
    # 400 naming why, "does not exist" the 404 -- answered once the
    # request's transaction has rolled back (see admin_api).

    def can_operate(request: Request) -> bool:
        """Whether the signed-in account may act: the pages show the action
        buttons only to it (the routes refuse everyone else anyway)."""
        return request.user.has_perm(OPERATE)

    def backfills_table(request: Request, rows: list[dict[str, Any]]) -> Response:
        return fragment(
            "fragments/backfills_table.html",
            backfills=rows,
            can_operate=can_operate(request),
        )

    async def run_fragment(
        request: Request, dag_id: int, offset: int = 0, limit: int = 100
    ) -> Response:
        """The run page's fragment: graph, gantt, one page of its jobs."""
        async with admin_api(settings, jobs_db.database) as api:
            view = await api.dag_run_view(dag_id, offset=offset, limit=limit)
        if view is None:
            raise HTTPException(404, f"DAG run {dag_id} not found")
        return fragment(
            "fragments/dag_run.html", view=view, can_operate=can_operate(request)
        )

    async def operated(
        request: Request,
        q: FormatQuery,
        dag_id: int,
        act: Callable[
            [AdminAPI],
            Awaitable[
                operating.ClearOutcome
                | operating.MarkOutcome
                | operating.CancelRunOutcome
            ],
        ],
    ) -> Response:
        """Run one act on run ``dag_id`` in the request's transaction; its
        outcome (JSON), or the refreshed run fragment (``format=html``, what
        the run page's buttons ask for)."""
        try:
            async with admin_api(settings, jobs_db.database) as api:
                outcome = await act(api)
        except (DagRunNotFound, JobNotFound) as missing:
            return Response.error(404, str(missing))
        except ValueError as refused:
            return Response.error(400, str(refused))
        if q.format is Format.HTML:
            return await run_fragment(request, dag_id)
        return Response.json(outcome.to_json())

    @app.post("/api/jobs")
    @guard(*ACT)
    async def job_enqueue(request: Request, body: EnqueueIn) -> Response:
        """Enqueue one job by name (``hyper jobs jobs enqueue``): 201 with
        ``{job_id, queue, job_name}``, 400 for a refused name or argument."""
        try:
            # The enqueue's own rule for a job's tags (string, number,
            # boolean or null values, bounded), refused by name as a 400.
            tags = None if body.tags is None else validate_tags(dict(body.tags))
            async with admin_api(settings, jobs_db.database) as api:
                job_id = await api.enqueue_job(
                    body.job_name,
                    kwargs=body.kwargs,
                    queue=body.queue,
                    priority=body.priority,
                    run_in_seconds=body.run_in_seconds,
                    timeout_seconds=body.timeout_seconds,
                    owner=body.owner,
                    idempotency_key=body.idempotency_key,
                    pending_key=body.pending_key,
                    lane=body.lane,
                    tags=tags,
                    actor=actor_of(request),
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(
            {"job_id": job_id, "queue": body.queue, "job_name": body.job_name},
            status=201,
        )

    @app.post("/api/jobs/{job_id:int}/rerun")
    @guard(*ACT)
    async def job_rerun(request: Request, job_id: int, body: RerunIn) -> Response:
        """Re-run a terminal job, a finished one included (``jobs rerun``):
        fresh, or ``resume`` from its checkpoints. 404 for no such job, 400
        when its state forbids it."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.rerun_job(
                job_id, fresh=not body.resume, actor=actor_of(request)
            )
        return Response.json(outcome.to_json())

    @app.post("/api/jobs/{job_id:int}/fork")
    @guard(*ACT)
    async def job_fork(request: Request, job_id: int, body: ForkIn) -> Response:
        """Fork a job into a new one starting at a step (``jobs fork``): 201
        with the fork, 404 for no such job, 400 for a step it refuses."""
        job_id = job_id_in_range(job_id)
        if body.from_failure and body.from_step is not None:
            raise _bad_request("from_step", "give from_step or from_failure, not both")
        try:
            async with admin_api(settings, jobs_db.database) as api:
                if body.from_failure:
                    fork = await api.fork_job_from_failure(
                        job_id,
                        queue=body.queue,
                        priority=body.priority,
                        kwargs_override=body.kwargs,
                        app_version=body.app_version,
                        actor=actor_of(request),
                    )
                else:
                    fork = await api.fork_job(
                        job_id,
                        from_step=body.from_step or 1,
                        queue=body.queue,
                        priority=body.priority,
                        kwargs_override=body.kwargs,
                        app_version=body.app_version,
                        actor=actor_of(request),
                    )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(fork.to_json(), status=201)

    @app.post("/api/jobs/{job_id:int}/priority")
    @guard(*ACT)
    async def job_priority(request: Request, job_id: int, body: PriorityIn) -> Response:
        """Re-prioritise a job not yet claimed (``jobs set-priority``): 404
        for no such job, 400 above the fleet's ceiling or once claimed."""
        job_id = job_id_in_range(job_id)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                outcome = await api.set_priority(
                    job_id, body.priority, actor=actor_of(request)
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(outcome.to_json())

    @app.post("/api/jobs/{job_id:int}/app-version")
    @guard(*ACT)
    async def job_app_version(
        request: Request, job_id: int, body: AppVersionIn
    ) -> Response:
        """Re-pin (``app_version``) or unpin (null) a job not yet claimed
        (``jobs set-app-version``): 404 for no such job, 400 once claimed."""
        job_id = job_id_in_range(job_id)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                outcome = await api.update_job_app_version(
                    job_id, body.app_version, actor=actor_of(request)
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(outcome.to_json())

    @app.post("/api/jobs/{job_id:int}/mark")
    @guard(*ACT)
    async def job_mark(
        request: Request, job_id: int, body: MarkIn, q: FormatQuery
    ) -> Response:
        """Set a job's outcome by hand (``jobs mark``): finished (with
        ``result``), dead_lettered or skipped. 404 for no such job, 400 for
        a refusal (in flight, already so, a child run or children still
        going). With ``format=html`` the job page's fragment."""
        job_id = job_id_in_range(job_id)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                outcome = await api.mark_job(
                    job_id,
                    body.state,
                    result=body.result,
                    actor=actor_of(request),
                    reason=body.reason,
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        if q.format is Format.HTML:
            return await job_fragment(request, job_id)
        return Response.json(outcome.to_json())

    @app.get("/api/jobs/{job_id:int}/logs")
    @guard(*READ)
    async def job_logs(request: Request, job_id: int, q: LogsQuery) -> Response:
        """What a job logged in one attempt (the newest that logged, unless
        ``attempt``): ``{job_id, attempt, attempts, dropped, entries,
        next_after}``, the lines past seq ``after`` -- or the job page's log
        fragment."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            await job_or_404(api, job_id)
            log_page = await api.get_job_logs(
                job_id, attempt=q.attempt, after=q.after, limit=q.limit
            )
        if q.format is Format.HTML:
            return fragment("fragments/job_logs.html", page=log_page)
        return Response.json(log_page.to_json())

    @app.patch("/api/queues/{queue}/limits")
    @guard(*ACT)
    async def queue_limits(
        request: Request, queue: str, body: QueueLimitsIn
    ) -> Response:
        """Set a queue's limits and circuit breaker (``queues limits``):
        each limit an integer or ``"none"``, one absent left alone. The
        queue's control row after; 400 for a value it refuses."""
        queue = queue_name_in_range(queue)
        limits = {
            name: limit_field(name, value)
            for name, value in (
                ("max_active_jobs", body.max_active_jobs),
                ("rate_limit", body.rate_limit),
                ("max_pending_per_owner", body.max_pending_per_owner),
                ("circuit_failure_threshold", body.circuit_failure_threshold),
                (
                    "circuit_failure_window_seconds",
                    body.circuit_failure_window_seconds,
                ),
            )
        }
        try:
            async with admin_api(settings, jobs_db.database) as api:
                control = await api.set_queue_control(
                    queue,
                    max_active_jobs=limits["max_active_jobs"],
                    rate_limit=limits["rate_limit"],
                    rate_period_seconds=body.rate_period_seconds,
                    lane_limits=body.lane_limits,
                    max_pending_per_owner=limits["max_pending_per_owner"],
                    circuit_failure_threshold=limits["circuit_failure_threshold"],
                    circuit_failure_window_seconds=limits[
                        "circuit_failure_window_seconds"
                    ],
                    circuit_recovery_seconds=body.circuit_recovery_seconds,
                    circuit_probe_lease_seconds=body.circuit_probe_lease_seconds,
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(control.to_json())

    @app.post("/api/queues/{queue}/purge")
    @guard(*ACT)
    async def queue_purge(request: Request, queue: str, body: QueuePurgeIn) -> Response:
        """Delete a queue's jobs in ``states`` (default: not started)
        (``queues purge``): ``{queue, deleted}``."""
        queue = queue_name_in_range(queue)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                deleted = await api.purge_queue(
                    queue,
                    states=[state.value for state in body.states],
                    not_updated_for_days=body.not_updated_for_days,
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json({"queue": queue, "deleted": deleted})

    def dead_letter_selection(body: DeadLetterSelectionIn) -> db.DeadLetterSelection:
        selection = db.DeadLetterSelection(
            job_ids=None if body.job_ids is None else tuple(body.job_ids),
            queue=body.queue,
            job_name=body.job_name,
        )
        if selection.everything and not body.all:
            raise _bad_request(
                "all",
                "name the dead letters (job_ids, queue, job_name), or say all: "
                "true to act on every one",
            )
        return selection

    @app.post("/api/dead-letters/retry")
    @guard(*ACT)
    async def dead_letters_retry(
        request: Request, body: DeadLetterSelectionIn
    ) -> Response:
        """Requeue the dead letters a selection names, one statement
        (``dead-letters retry``): the platform's ``RetryOutcome`` --
        ``{dry_run, taken, refused}``."""
        selection = dead_letter_selection(body)
        async with admin_api(settings, jobs_db.database) as api:
            outcome = await api.dead_letters.retry(
                selection.job_ids,
                of=selection.queue,
                job_name=selection.job_name,
                actor=actor_of(request),
                dry_run=body.dry_run,
            )
        return Response.json(outcome.to_json())

    @app.post("/api/dead-letters/purge")
    @guard(*ACT)
    async def dead_letters_purge(
        request: Request, body: DeadLetterSelectionIn
    ) -> Response:
        """Delete the dead letters a selection names (``dead-letters
        purge``): ``{job_ids, dry_run}``."""
        selection = dead_letter_selection(body)
        async with admin_api(settings, jobs_db.database) as api:
            ids = await api.purge_dead_letters(selection, dry_run=body.dry_run)
        return Response.json({"job_ids": ids, "dry_run": body.dry_run})

    @app.post("/api/schedules/{name}/run")
    @guard(*ACT)
    async def schedule_run(request: Request, name: str) -> Response:
        """Fire a schedule now, once (``schedules run``): its job (or DAG
        run). 404 for no such schedule, 400 when it may not fire."""
        name = schedule_name_in_range(name)
        try:
            async with admin_api(settings, jobs_db.database) as api:
                fired = await api.run_schedule_now(name)
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(fired)

    @app.patch("/api/dags/{name}/limits")
    @guard(*ACT)
    async def dag_limits(request: Request, name: str, body: DagLimitsIn) -> Response:
        """Set a declared DAG's run limits (``dags limits``): each an
        integer or ``"none"``, one absent left alone. The definition after;
        404 for an undeclared DAG."""
        name = dag_name_in_range(name)
        runs = limit_field("max_active_runs", body.max_active_runs)
        jobs = limit_field("max_active_jobs", body.max_active_jobs)
        if isinstance(runs, Unset) and isinstance(jobs, Unset):
            raise _bad_request(
                "max_active_runs", "give max_active_runs and/or max_active_jobs"
            )
        try:
            async with admin_api(settings, jobs_db.database) as api:
                await dag_or_404(api, name)
                row = await api.set_dag_limits(
                    name, max_active_runs=runs, max_active_jobs=jobs
                )
        except ValueError as refused:
            return Response.error(400, str(refused))
        return Response.json(row)

    @app.get("/api/dags/{name}/grid")
    @guard(*READ)
    async def dag_grid(request: Request, name: str, q: GridQuery) -> Response:
        """A DAG's newest runs against its nodes, each cell a node's state
        in a run (``{name, nodes, runs}``) -- or the DAG page's grid."""
        name = dag_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            await dag_or_404(api, name)
            grid = await api.dag_grid(name, limit=q.limit)
        if q.format is Format.HTML:
            return fragment(
                "fragments/dag_grid.html", grid=grid, can_operate=can_operate(request)
            )
        return Response.json(grid)

    @app.post("/api/dag-runs/{dag_id:int}/clear")
    @guard(*ACT)
    async def dag_run_clear(
        request: Request, dag_id: int, body: ClearIn, q: FormatQuery
    ) -> Response:
        """Put nodes of a run -- and, with ``downstream`` (the default),
        every node after them -- back to be released again by its gate
        (``dags clear``): what it cleared, and the run's state."""
        dag_id = dag_id_in_range(dag_id)
        return await operated(
            request,
            q,
            dag_id,
            lambda api: api.clear_dag_run(
                dag_id,
                nodes=body.nodes,
                downstream=body.downstream,
                only_failed=body.only_failed,
                fresh=not body.resume,
                cancel_running=body.cancel_running,
                actor=actor_of(request),
                reason=body.reason,
            ),
        )

    @app.post("/api/dag-runs/{dag_id:int}/rerun")
    @guard(*ACT)
    async def dag_run_rerun(
        request: Request, dag_id: int, body: RerunRunIn, q: FormatQuery
    ) -> Response:
        """Run a run again in place: every node (``only_failed``: its failed
        ones) cleared, the run back through admission (``dags rerun``)."""
        dag_id = dag_id_in_range(dag_id)
        return await operated(
            request,
            q,
            dag_id,
            lambda api: api.rerun_dag_run(
                dag_id,
                only_failed=body.only_failed,
                fresh=not body.resume,
                cancel_running=body.cancel_running,
                actor=actor_of(request),
                reason=body.reason,
            ),
        )

    @app.post("/api/dag-runs/{dag_id:int}/cancel")
    @guard(*ACT)
    async def dag_run_cancel(
        request: Request, dag_id: int, body: ReasonIn, q: FormatQuery
    ) -> Response:
        """Cancel every live job of a run and of its child runs (``dags
        cancel``)."""
        dag_id = dag_id_in_range(dag_id)
        return await operated(
            request,
            q,
            dag_id,
            lambda api: api.cancel_dag_run(
                dag_id, actor=actor_of(request), reason=body.reason
            ),
        )

    @app.post("/api/dag-runs/{dag_id:int}/nodes/{node}/mark")
    @guard(*ACT)
    async def dag_node_mark(
        request: Request, dag_id: int, node: str, body: MarkIn, q: FormatQuery
    ) -> Response:
        """Set a node's outcome by hand (``dags mark``): finished (with
        ``result``), dead_lettered or skipped; the run settles from it."""
        dag_id = dag_id_in_range(dag_id)
        if NODE_NAME.match(node) is None:
            raise _bad_request(
                "node", f"{node[:MAX_ECHOED_PARAM_LENGTH]!r} is no node name"
            )
        return await operated(
            request,
            q,
            dag_id,
            lambda api: api.mark_dag_node(
                dag_id,
                node,
                body.state,
                result=body.result,
                actor=actor_of(request),
                reason=body.reason,
            ),
        )

    # ── DAG and job pages ───────────────────────────────────────────────────

    @app.get("/dags")
    @guard(*PAGE)
    async def dags_page(request: Request) -> Response:
        """The declared DAGs."""
        return page(request, "dags.html", "DAGs", can_operate=can_operate(request))

    @app.get("/dags/{name}")
    @guard(*PAGE)
    async def dag_page(request: Request, name: str) -> Response:
        """One DAG: its grid of runs x nodes, and (an operator) a trigger."""
        name = dag_name_in_range(name)
        async with admin_api(settings, jobs_db.database) as api:
            definition = await dag_or_404(api, name)
        return page(
            request,
            "dag.html",
            f"DAG {name}",
            dag=definition,
            can_operate=can_operate(request),
        )

    @app.get("/dag-runs/{dag_id:int}")
    @guard(*PAGE)
    async def dag_run_page(request: Request, dag_id: int, q: RunPageQuery) -> Response:
        """One run: its graph, its gantt, its jobs (paged), and the
        operator's actions (clear, rerun, mark, cancel)."""
        dag_id = dag_id_in_range(dag_id)
        async with admin_api(settings, jobs_db.database) as api:
            run = await dag_run(api.db, dag_id)
        if run is None:
            raise HTTPException(404, f"DAG run {dag_id} not found")
        return page(
            request,
            "dag_run.html",
            f"DAG run {dag_id}",
            run=run,
            offset=q.offset,
            limit=q.limit,
        )

    async def job_fragment(request: Request, job_id: int) -> Response:
        """The job page's detail fragment: the job, its history (who acted),
        and the operator's actions."""
        async with admin_api(settings, jobs_db.database) as api:
            job = await job_or_404(api, job_id)
            history = await api.get_job_history(job_id, limit=max_limit())
        return fragment(
            "fragments/job_detail.html",
            job=job,
            history=history,
            can_operate=can_operate(request),
            markable=MARKABLE_STATES,
        )

    @app.get("/api/jobs/{job_id:int}/detail")
    @guard(*READ)
    async def job_detail(request: Request, job_id: int) -> Response:
        """The job page's detail fragment (htmx)."""
        return await job_fragment(request, job_id_in_range(job_id))

    @app.get("/jobs/{job_id:int}")
    @guard(*PAGE)
    async def job_page(request: Request, job_id: int) -> Response:
        """One job: its detail and history, and its attempts' logs."""
        job_id = job_id_in_range(job_id)
        async with admin_api(settings, jobs_db.database) as api:
            await job_or_404(api, job_id)
        return page(request, "job.html", f"Job {job_id}", job_id=job_id)

    @app.get("/backfills")
    @guard(*PAGE)
    async def backfills_page(request: Request) -> Response:
        """The backfills, with their progress."""
        return page(request, "backfills.html", "Backfills")

    # ── Assets (hyperdjango.jobs.asset_pages) ───────────────────────────────

    install_asset_routes(
        app,
        admin_api=lambda: admin_api(settings, jobs_db.database),
        page=page,
        fragment=fragment,
        can_operate=can_operate,
        instant_field=instant_field,
        read=READ,
        act=ACT,
        page_guard=PAGE,
    )

    return sink


__all__ = [
    "JOB_ID_CEILING",
    "MAX_QUEUE_NAME_LENGTH",
    "MAX_SINCE_HOURS",
    "REQUEST_STATEMENT_TIMEOUT_SECONDS",
    "MAX_DAG_NAME_LENGTH",
    "MAX_SCHEDULE_NAME_LENGTH",
    "Format",
    "JobsQuery",
    "ScheduleIn",
    "WebAdminSettings",
    "admin_api",
    "install_web_admin",
    "parse_tags",
]
