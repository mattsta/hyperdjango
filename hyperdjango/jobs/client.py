#!/usr/bin/env python3
"""
The job engine's client library.

Clean, well-encapsulated client for job submission and management.
Provides a high-level interface that hides SQL complexity while supporting
every feature of the job engine.

Features:
- Type hints and auto-completion
- The platform's database (``hyperdjango.database.Database``): one pool, and
  transactions scoped to the flow, so an enqueue made inside the caller's open
  transaction is part of it (the transactional outbox)
- Support for all job features (scheduling, pipelines, priorities, deadlines)
- Batch operations for high throughput
- Async context manager support

Example:
    async with await JobClient.create() as client:  # the platform's database
        # Simple job
        job_id = await client.enqueue('myapp.jobs.SendEmail', to='user@example.com')

        # Deferred job: an hour after the database's now
        job_id = await client.enqueue('myapp.jobs.Report', run_in_seconds=3600)

        # Pipeline
        job1 = await client.enqueue('Step1', data=x)
        job2 = await client.enqueue('Step2', waitfor_job=job1)

        # Batch
        jobs = await client.enqueue_batch([
            ('Job1', {'arg': 1}),
            ('Job2', {'arg': 2}),
        ])

        # Outbox: the job exists if and only if the order does
        async with client.db.transaction():
            await client.db.execute("INSERT INTO orders ...")
            await client.enqueue('myapp.jobs.FulfillOrder', order_id=42)
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from dataclasses import KW_ONLY, dataclass, field
from datetime import datetime, timedelta
from types import TracebackType
from typing import Any, ClassVar, Final

from hyperdjango.audit import Actor
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, jsonb_param, transaction_db
from hyperdjango.db import IntegrityError, ProgrammingError, is_unique_violation
from hyperdjango.immortal import immortal
from hyperdjango.listen import Subscription, on_loop, subscribe, until_delivering
from hyperdjango.locks import advisory_key_text
from hyperdjango.logging import logger
from hyperdjango.tasks import TaskOwnerLimitExceeded
from hyperdjango.telemetry.carry import carried
from hyperdjango.tenancy import InheritTenant, TenantColumns, TenantRef, get_tenant
from hyperdjango.types import JSONValue
from hyperdjango.urlsafe import redact_url_password

# dag and schema at the top, not per call: neither imports this module, so
# there is no cycle to defer around.
from . import db, fsm, lifecycle, operating
from .config import DEFAULT_CONFIG_PATH, load_deployment_config
from .dags import (
    DEFAULT_RUN_JOBS_PAGE,
    DAGBuilder,
    DagRunCreated,
    DagRunDetail,
    check_aware,
    create_dag_run,
    get_dag_run,
)
from .db import DagRunState, DagRunTrigger
from .enqueue_rules import (
    _IDENTITY_AND_DEADLINE,
    _KEYS_CONTRADICT,
    _NO_BATCH_DEBOUNCE,
    _NO_BATCH_IDENTITY,
    _NO_DEADLINE_WAITFOR,
    _NO_DEBOUNCE_WAITFOR,
    _NO_IDENTITY_WAITFOR,
    _NO_OUTBOX_DEBOUNCE,
    _NO_OWNER_SPECULATIVE,
    _ON_TIMEOUT_POLICIES,
    DEFAULT_PRIORITY,
    DEFAULT_PRIORITY_CEILING,
    SpeculativeEnqueueExhausted,
    check_priority_range,
    check_timeout_seconds,
    checked_run_in,
    validate_app_version,
    validate_key,
    validate_priority,
    validate_tags,
)
from .metrics import OWNER_ADMISSION_TIMEOUTS, OWNER_LIMIT_REFUSALS
from .models import OWNER_LOCK_NAMESPACE
from .operating import (
    CancelOutcome,
    DeleteOutcome,
    EditOutcome,
    ForkOutcome,
    JobNotFound,
    ManyOutcome,
    OperatingRefused,
    RequeueOutcome,
)
from .retry_strategies import check_retry_policy
from .schema import SCHEMA_REMEDY
from .stored_results import resolve_stored
from .tags import (
    SELECT_JOBS_WITH_TAGS,
    TagColumns,
    batch_tag_insert_sql,
    tag_columns,
    tag_insert_sql,
    tags_filter_sql,
)
from .views import JobView, job_ordering

# registry imports this module (the typed enqueue wraps JobClient.enqueue).
lazy from .registry import registry as job_registry


class JobError(Exception):
    """Base class for job-outcome errors raised by the client library.

    Carries ``job_id`` when the error is about one job, so handlers can
    route on it without parsing the message.
    """

    def __init__(self, message: str, job_id: int | None = None):
        super().__init__(message)
        self.job_id = job_id


class JobFailedError(JobError):
    """The awaited job reached the terminal 'dead_lettered' state (the dead letters)."""

    def __init__(self, job_id: int, error_message: str | None = None):
        super().__init__(
            f"job {job_id} dead-lettered: {error_message or 'unknown error'}", job_id
        )
        self.error_message = error_message


class JobCancelledError(JobError):
    """The awaited job reached the terminal 'cancelled' state."""

    def __init__(self, job_id: int):
        super().__init__(f"job {job_id} was cancelled", job_id)


class JobSkippedError(JobError):
    """The awaited job reached the terminal 'skipped' state: a DAG node its
    run decided not to run, so it has no result."""

    def __init__(self, job_id: int):
        super().__init__(f"job {job_id} was skipped by its DAG run", job_id)


#: The unique index a ``pending_key`` collides on (hyperdjango/jobs/models.py JobRecord):
#: one QUEUED row per (pending_key, queue).
PENDING_KEY_INDEX: Final = "jorb_pending_idx"


class PendingKeyHeld(JobError):
    """An enqueue refused because a QUEUED job on the same queue already
    holds its ``pending_key`` — the duplicate that key exists to collapse.

    The contract a caller catches to mean "already scheduled": nothing about
    the existing job changes and nothing was written. Raised in place of the
    database's unique violation (which is chained as ``__cause__``), so a
    caller never has to recognise a driver error class or an index name.
    ``pending_key`` and ``queue`` are the colliding pair when one row was
    being written, None for a batch (the database names the index, not the
    row); ``constraint_name`` is the index the database reported.
    """

    def __init__(
        self, pending_key: str | None, queue: str | None, constraint_name: str
    ):
        where = (
            f"pending_key {pending_key!r} on queue {queue!r}"
            if pending_key is not None
            else "a pending_key in this batch"
        )
        super().__init__(
            f"{where} is already held by a queued job ({constraint_name}): "
            f"the duplicate was refused and nothing was written"
        )
        self.pending_key = pending_key
        self.queue = queue
        self.constraint_name = constraint_name


class CrossDatabaseEnqueue(ValueError):
    """An enqueue made inside a transaction open on a database this client
    does not write to.

    The job row belongs in the client's database and cannot be part of a
    transaction on another one, so writing it outside that transaction would
    break the promise an enqueue inside a transaction makes (the job exists if
    and only if the transaction commits). Refused at the enqueue, where the
    caller can still choose: enqueue after the commit, or open the
    transaction on the client's database.
    """


#: SQLSTATE undefined_table: the job engine's schema is not installed.
_UNDEFINED_TABLE: Final = "42P01"


# Sentinel returned by poll callbacks when the awaited condition is not yet
# satisfied (None is a legitimate job result / event value).
_PENDING: Final = immortal(object())

# The states from which no further event will ever be published, so a waiter
# on a value that has not arrived can stop rather than time out. Imported
# rather than restated: `hyperdjango.jobs.lifecycle` is the declaration, and it has no
# imports of its own, so the client can read it without a cycle.
_TERMINAL_JOB_STATES = frozenset(lifecycle.TERMINAL_STATES)


@dataclass(frozen=True, slots=True)
class _EnqueueColumn:
    """One column every enqueue writes: its name, the array type the batch
    form (ENQUEUE_BATCH_SQL) binds a column's values as, and the cast that
    turns one bound element back into the column's type ("" for none).

    ``on_db_clock`` marks an instant the DATABASE compares against its own
    clock (a claim's ``run_at <= now()``, a bounce's cap): the statement
    writes the caller's explicit instant when the row carries one, else the
    database's clock plus a deferral in seconds the row carries as a
    parameter of its own (``_DB_CLOCK_DEFERRALS``), else NULL. An instant
    computed on the application's clock would be judged on another one: a
    host whose clock is skewed from the database's -- or a test that moved
    the platform's clock -- would write work into the database's future or
    past."""

    name: str
    batch_array: str
    batch_cast: str = ""
    on_db_clock: bool = False


#: The columns every enqueue writes, in PARAMETER ORDER: ENQUEUE_SQL's
#: $1..$N and build_enqueue_row's row are this tuple, position for position
#: (the row then carries the deferral of each database-clock column --
#: ENQUEUE_PARAM_NAMES -- and ends with the job's tags, which are jorb_tag
#: rows the same statement writes -- see _ROW_TAGS). The statements below are
#: spelled from it, so a column added here is written by every enqueue form
#: or by none.
#:
#: The tail -- the tenant the job runs inside, the trace it continues, and
#: the result, retry and timeout policy the worker and the monitor read --
#: are typed columns rather than admin_data keys: every fact the engine
#: filters, joins or updates on, or reads to decide what to do with a job,
#: is a column (see hyperdjango/jobs/models.py JobRecord).
_ENQUEUE_COLUMNS: Final = (
    _EnqueueColumn("job_name", "text[]"),
    _EnqueueColumn("kwargs", "text[]::jsonb[]"),
    _EnqueueColumn("queue", "text[]"),
    _EnqueueColumn("priority", "int[]"),
    _EnqueueColumn("run_at", "timestamptz[]", on_db_clock=True),
    _EnqueueColumn("capability", "text[]"),
    _EnqueueColumn("uid", "bigint[]"),
    _EnqueueColumn("run_group", "bigint[]"),
    _EnqueueColumn("waitfor_job", "bigint[]"),
    _EnqueueColumn("waitfor_group", "bigint[]"),
    _EnqueueColumn("pending_key", "text[]"),
    _EnqueueColumn("admin_data", "text[]::jsonb[]"),
    _EnqueueColumn("state", "text[]"),
    _EnqueueColumn("schedule_id", "bigint[]"),
    _EnqueueColumn("idempotency_key", "text[]"),
    _EnqueueColumn("debounce_key", "text[]"),
    _EnqueueColumn("debounce_deadline_at", "timestamptz[]", on_db_clock=True),
    _EnqueueColumn("lane", "text[]"),
    _EnqueueColumn("app_version", "text[]"),
    _EnqueueColumn("tenant_kind", "text[]"),
    _EnqueueColumn("tenant_id", "bigint[]"),
    # An array per row, so the batch cannot bind a bigint[][] (UNNEST would
    # flatten it, and PostgreSQL arrays are rectangular): each row's
    # hierarchy goes as its array LITERAL text and is cast per row.
    _EnqueueColumn("tenant_hierarchy", "text[]", "::bigint[]"),
    _EnqueueColumn("tenant_slug", "text[]"),
    _EnqueueColumn("trace", "text[]"),
    _EnqueueColumn("save_result", "boolean[]"),
    _EnqueueColumn("use_result_from", "bigint[]"),
    _EnqueueColumn("retry_strategy", "text[]"),
    _EnqueueColumn("max_attempts", "int[]"),
    _EnqueueColumn("retry_delay_seconds", "double precision[]"),
    _EnqueueColumn("max_retry_delay_seconds", "double precision[]"),
    _EnqueueColumn("retry_backoff", "double precision[]"),
    _EnqueueColumn("timeout_seconds", "double precision[]"),
    _EnqueueColumn("on_timeout", "text[]"),
    _EnqueueColumn("scheduled_at", "timestamptz[]"),
    _EnqueueColumn("owner", "text[]"),
    _EnqueueColumn("dag_id", "bigint[]"),
    _EnqueueColumn("dag_node", "text[]"),
    _EnqueueColumn("interval_start", "timestamptz[]"),
)

#: The enqueue columns by name, in ENQUEUE_SQL's parameter order: what
#: build_enqueue_row's row means, position for position.
ENQUEUE_COLUMN_NAMES: Final = tuple(column.name for column in _ENQUEUE_COLUMNS)

#: THE DATABASE'S CLOCK, as every enqueue statement reads it: ``now()``, the
#: clock every claim (``jorb_claim``), the scheduler and the sweeps judge
#: ``run_at <= now()`` on. It is the start of the enqueue's transaction: an
#: enqueue inside the caller's transaction (the outbox) is due to every later
#: statement of that same transaction, and to every claim once it commits; a
#: deferral counts from that start.
_DB_NOW: Final = "now()"

#: The database-clock columns (``_EnqueueColumn.on_db_clock``), in column
#: order: each is bound twice, as the caller's explicit instant (its column
#: position) and as a deferral in seconds after the database's clock (a
#: parameter after the columns, in this order).
_DB_CLOCK_DEFERRALS: Final = tuple(
    column.name for column in _ENQUEUE_COLUMNS if column.on_db_clock
)

#: Every parameter of an enqueue row, in order: the columns, then the
#: deferral of each database-clock column. What build_enqueue_row's row means,
#: position for position, before its tags.
ENQUEUE_PARAM_NAMES: Final = (
    *ENQUEUE_COLUMN_NAMES,
    *(f"{name}_in_seconds" for name in _DB_CLOCK_DEFERRALS),
)


def _db_clock_after(deferral: str) -> str:
    """The instant ``deferral`` (an SQL float8 of seconds) after the
    database's clock -- NULL when ``deferral`` is."""
    return f"{_DB_NOW} + {deferral} * interval '1 second'"


def _db_clock_value(instant: str, deferral: str) -> str:
    """The value a database-clock column is written as: the caller's explicit
    ``instant`` when there is one, else the database's clock plus
    ``deferral`` seconds -- NULL when there is neither."""
    return f"COALESCE({instant}, {_db_clock_after(deferral)})"


def _column_value(column: _EnqueueColumn, number: int) -> str:
    """The VALUES expression of ``column``, the ``number``-th (1-based):
    its parameter, or for a database-clock column the instant-or-deferral
    expression over its two parameters."""
    if not column.on_db_clock:
        return f"${number}"
    deferral = len(_ENQUEUE_COLUMNS) + _DB_CLOCK_DEFERRALS.index(column.name) + 1
    return _db_clock_value(f"${number}::timestamptz", f"${deferral}::float8")


def _batch_value(column: _EnqueueColumn) -> str:
    """The batch form's select-list expression of ``column`` over the
    unnested row ``batch``: the same rule as :func:`_column_value`."""
    if not column.on_db_clock:
        return f"batch.{column.name}{column.batch_cast}"
    return _db_clock_value(f"batch.{column.name}", f"batch.{column.name}_in_seconds")


#: The INSERT's column list and its VALUES, spelled once from the tuple above.
_ENQUEUE_INTO: Final = f"INSERT INTO jorb ({', '.join(ENQUEUE_COLUMN_NAMES)})"
_ENQUEUE_VALUES: Final = f"VALUES ({', '.join(_column_value(c, n) for n, c in enumerate(_ENQUEUE_COLUMNS, 1))})"

#: The batch form's UNNEST over every parameter array (the columns, then the
#: deferrals) and the alias list naming them.
_BATCH_UNNEST: Final = ", ".join(
    [
        *(f"${n}::{c.batch_array}" for n, c in enumerate(_ENQUEUE_COLUMNS, 1)),
        *(
            f"${n}::float8[]"
            for n in range(len(_ENQUEUE_COLUMNS) + 1, len(ENQUEUE_PARAM_NAMES) + 1)
        ),
    ]
)
_BATCH_ALIASES: Final = ", ".join(ENQUEUE_PARAM_NAMES)
_BATCH_SELECT: Final = ", ".join(_batch_value(c) for c in _ENQUEUE_COLUMNS)

#: The first parameter of a statement's tag arrays: right after the columns
#: and their deferrals.
_TAG_FIRST_PARAM: Final = len(ENQUEUE_PARAM_NAMES) + 1

# The single enqueue INSERT shared by every enqueue path (enqueue(), in or
# out of the caller's transaction, the pipelines, handles) — and by
# the scheduler, which enqueues a job on every firing. Public, because a
# second component using it is not a private reach-in: it is the platform's
# one enqueue statement, and the alternative (a hand-rolled INSERT next
# door) is what it exists to prevent. Reached through enqueue_statement(),
# which picks it for an UNTAGGED row: the hot path stays a bare INSERT.
ENQUEUE_SQL = f"""
    {_ENQUEUE_INTO}
    {_ENQUEUE_VALUES}
    RETURNING id
"""

# ENQUEUE_SQL for a job that carries tags: the job row and its jorb_tag rows
# in ONE statement, so they commit together and cost the enqueue's one round
# trip. The tag rows hang off the id the INSERT returns; their arrays are
# $N+1.. (tags.TagColumns.row_params). The foreign key is checked at the end
# of the statement, after both inserts.
ENQUEUE_TAGGED_SQL = f"""
    WITH job AS (
        {_ENQUEUE_INTO}
        {_ENQUEUE_VALUES}
        RETURNING id
    ), tagged AS (
        {tag_insert_sql("job", _TAG_FIRST_PARAM)}
    )
    SELECT id FROM job
"""

#: Where the job's kwargs sit in build_enqueue_row's parameter row, i.e.
#: ENQUEUE_SQL's $2. The debounce bounce writes THAT value into the row it
#: collapses onto, so "this call's kwargs" means exactly what it would have
#: meant had the call inserted instead — including the job_kwargs/**kwargs
#: resolution the builder did.
_ROW_KWARGS: Final = ENQUEUE_COLUMN_NAMES.index("kwargs")

#: ...and the other jsonb value in that row: ENQUEUE_SQL's $12.
_ROW_ADMIN_DATA: Final = ENQUEUE_COLUMN_NAMES.index("admin_data")

#: The job's tags, validated: the row's LAST element, after the columns and
#: their deferrals. Not a parameter of ENQUEUE_SQL -- each statement binds
#: them as the arrays its jorb_tag insert unnests (enqueue_statement,
#: _tagged_params, the batch).
_ROW_TAGS: Final = len(ENQUEUE_PARAM_NAMES)

#: Where the row carries run_at's deferral: seconds after the database's
#: clock (``_DB_CLOCK_DEFERRALS``), what the debounce bounce re-measures.
_ROW_RUN_AT_DEFERRAL: Final = ENQUEUE_PARAM_NAMES.index("run_at_in_seconds")

#: build_enqueue_row's jsonb columns, which the batch statement takes as
#: arrays of JSON TEXT (see ENQUEUE_BATCH_SQL).
_ROW_JSONB_COLUMNS: Final = (_ROW_KWARGS, _ROW_ADMIN_DATA)

#: ...and its one array column, which the batch takes as array literal text.
_ROW_TENANT_HIERARCHY: Final = ENQUEUE_COLUMN_NAMES.index("tenant_hierarchy")

#: Where a row names its queue and its owner: what the owner admission reads.
_ROW_QUEUE: Final = ENQUEUE_COLUMN_NAMES.index("queue")
_ROW_OWNER: Final = ENQUEUE_COLUMN_NAMES.index("owner")


class OwnerLimitExceeded(TaskOwnerLimitExceeded):
    """An enqueue that would take an owner past its queue's
    ``max_pending_per_owner``: refused, and nothing was written.

    ``pending`` is the owner's live jobs on the queue when the admission
    counted them (under the owner's lock), ``requested`` how many rows the
    refused call would have added for that owner. A subclass of the in-process
    queue's :class:`~hyperdjango.tasks.TaskOwnerLimitExceeded`, so a caller
    catching the platform's "one caller's pending quota" refusal catches both.
    """

    def __init__(
        self, queue: str, owner: str, limit: int, pending: int, requested: int
    ):
        super().__init__(
            f"owner {owner!r} has {pending} live job(s) on queue {queue!r}, and "
            f"{requested} more would pass its max_pending_per_owner of {limit}: "
            f"the enqueue was refused and nothing was written"
        )
        self.queue = queue
        self.owner = owner
        self.limit = limit
        self.pending = pending
        self.requested = requested


class OwnerAdmissionTimeout(TimeoutError):
    """An owned enqueue that could not be ADMITTED in time: another enqueue
    for the same owner on the same queue held the owner's admission lock --
    it holds it until its transaction ends -- for longer than this client's
    ``owner_admission_timeout_seconds``. Refused, and nothing was written.

    Not a verdict on the limit: the owner may well have room. It says a
    transaction holding an enqueue for this owner stayed open past the bound;
    retrying after it ends is the answer. ``bound_ms`` is the wait the
    admission allowed, in milliseconds.
    """

    def __init__(self, queue: str, owner: str, bound_ms: int):
        super().__init__(
            f"enqueue for owner {owner!r} on queue {queue!r} waited {bound_ms} ms "
            f"(owner_admission_timeout_seconds / JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS) for the "
            f"owner's admission lock, held by another enqueue for the same owner "
            f"whose transaction is still open: refused, and nothing was written"
        )
        self.queue = queue
        self.owner = owner
        self.bound_ms = bound_ms


class OwnerAdmissionIsolation(RuntimeError):
    """An owned enqueue on a queue with ``max_pending_per_owner``, made in a
    transaction above READ COMMITTED: refused, and nothing was written.

    The admission counts the owner's live jobs AFTER taking the owner's lock,
    in a snapshot of its own -- which a statement gets only at READ
    COMMITTED. At REPEATABLE READ or SERIALIZABLE the count would read the
    transaction's older snapshot, miss an enqueue for the same owner that
    committed while this one waited for the lock, and admit both past the
    limit. Enqueue owned work from a READ COMMITTED transaction (the
    default). ``isolation`` is the level the transaction ran at.
    """

    def __init__(self, queue: str, owner: str, isolation: str):
        super().__init__(
            f"enqueue for owner {owner!r} on queue {queue!r} runs in a "
            f"{isolation.upper()} transaction: the owner limit is admitted "
            f"exactly only at READ COMMITTED (each statement's own snapshot), "
            f"so it was refused and nothing was written -- enqueue owned work "
            f"from a READ COMMITTED transaction"
        )
        self.queue = queue
        self.owner = owner
        self.isolation = isolation


def owner_admission_bound_ms(seconds: float) -> int:
    """``seconds`` as the admission's lock wait bound in whole milliseconds
    (lock_timeout's unit), rounded UP and at least 1: a bound of 0 ms is
    PostgreSQL's "wait forever", the one value this must never send."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(
            f"owner_admission_timeout_seconds must be a finite number of seconds above 0, "
            f"got {seconds!r}: an admission that may wait forever stalls every "
            f"enqueue for an owner behind one open transaction"
        )
    return max(1, math.ceil(seconds * 1000))


def owner_lock_text(queue: str, owner: str) -> str:
    """The key text of ``owner``'s admission lock on ``queue``: the platform's
    :func:`~hyperdjango.locks.advisory_key_text`, so the lock
    ``jorb_admit_owners`` takes is the one ``locked_key(db,
    OWNER_LOCK_NAMESPACE, queue, owner)`` takes."""
    return advisory_key_text(OWNER_LOCK_NAMESPACE, queue, owner)


def _bigint_array_literal(values: list[int]) -> str:
    """``values`` as a PostgreSQL array literal (``{1,2}``), for the batch
    form's per-row array column. Integers only, refused by name otherwise:
    the literal is text the server parses, so it says exactly what it holds."""
    if any(type(value) is not int for value in values):
        raise ValueError(
            f"a tenant hierarchy is a sequence of integers, got {values!r}"
        )
    return "{" + ",".join(str(value) for value in values) + "}"


def _tagged_params(row: list[Any]) -> list[Any]:
    """``row``'s columns, then its tags as the arrays a tagged statement
    (ENQUEUE_TAGGED_SQL, ENQUEUE_IDENTIFIED_SQL, ENQUEUE_DEBOUNCED_SQL)
    binds from ``$N+1``. An untagged row binds empty arrays."""
    return [*row[:_ROW_TAGS], *tag_columns(row[_ROW_TAGS]).row_params()]


def enqueue_statement(row: list[Any]) -> tuple[str, list[Any]]:
    """The plain enqueue of one build_enqueue_row ``row``, as the statement
    and its parameters: ENQUEUE_SQL and the columns for an untagged job --
    the hot path, a bare INSERT -- and ENQUEUE_TAGGED_SQL, which writes the
    tag rows in the same statement, for a tagged one. Either returns the id.
    Every plain enqueue goes through here: the client's and the scheduler's.
    """
    if row[_ROW_OWNER] is not None:
        # An owned row is admitted against its queue's owner limit, which only
        # the client's owned statement decides (ENQUEUE_OWNED_BATCH_SQL); this
        # plain one would write it past the limit.
        raise ValueError(
            "a row naming an owner is written by JobClient's enqueue, which "
            "admits it against its queue's max_pending_per_owner"
        )
    if not row[_ROW_TAGS]:
        return ENQUEUE_SQL, row[:_ROW_TAGS]
    return ENQUEUE_TAGGED_SQL, _tagged_params(row)


# The identified form of ENQUEUE_SQL: same columns, same row, but the write
# is "claim this identity or tell me who holds it". ONE statement, because
# read-then-insert has a race with exactly the shape the feature exists to
# rule out -- two callers both read "no such identity" and both insert, and
# only the unique index stops the second, as an error the caller did not ask
# for. Here the loser of the race takes the second branch and gets the
# winner's id, so both callers are told the same thing.
#
# ON CONFLICT infers jorb_idempotency_idx, and inference against a PARTIAL
# unique index requires its predicate restated (`WHERE idempotency_key IS NOT
# NULL`) -- without it PostgreSQL refuses the statement rather than guessing.
#
# DO NOTHING, deliberately not DO UPDATE. DO UPDATE would return the
# existing row directly, but it takes a ROW LOCK on it and writes a new
# version of it: a duplicate enqueue would then contend with the worker
# running that very job, and leave a dead tuple behind for every duplicate.
# An identity collision must cost the holder nothing.
#
# THIS STATEMENT CAN RETURN NO ROWS AT ALL, and that is not an error. The
# sequence, measured (pyjobby_tests/test_job_identity.py pins each step):
#
#   1. another transaction has inserted this identity and not committed;
#   2. the speculative insert here finds the conflicting tuple and WAITS for
#      that transaction -- ON CONFLICT does not skip an in-progress
#      conflict, it blocks on it, so this never answers early or twice;
#   3. that transaction commits, so DO NOTHING correctly inserts nothing;
#   4. the second branch runs under THIS statement's snapshot, which was
#      taken back at step 1 and therefore cannot see the row that committed
#      at step 3.
#
# Nothing was written and nothing can be reported: the answer is "ask
# again", with a new snapshot. _enqueue_identity is the loop that does.
#
# The job's tag rows are written off `claimed`, so a job that lost the race
# writes none: the holder keeps exactly the tags its own enqueue gave it.
#
# Params: ENQUEUE_SQL's, with $15 the idempotency_key (never NULL here), then the
# tag arrays (_tagged_params).
ENQUEUE_IDENTIFIED_SQL = f"""
    WITH claimed AS (
        {_ENQUEUE_INTO}
        {_ENQUEUE_VALUES}
        ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
        RETURNING id, job_name
    ), tagged AS (
        {tag_insert_sql("claimed", _TAG_FIRST_PARAM)}
    )
    SELECT id, job_name, TRUE AS created FROM claimed
    UNION ALL
    SELECT held.id, held.job_name, FALSE
      FROM jorb held
     WHERE held.idempotency_key = ${ENQUEUE_COLUMN_NAMES.index("idempotency_key") + 1}
       AND NOT EXISTS (SELECT 1 FROM claimed)
"""

# The bounce half of debounce(): collapse this call onto the row that already
# holds the key, if there is one.
#
# ONE statement doing two things, because they have to agree about which row
# they are talking about. `parked` is the row the key belongs to right now;
# `bounced` is that same row, updated -- and the UPDATE RESTATES the whole
# predicate instead of joining `parked` on id, which is the load-bearing
# detail. Under READ COMMITTED an UPDATE that finds its target row locked
# waits, then re-evaluates its OWN quals against the version that committed
# (EvalPlanQual). A qual of `id = parked.id` is satisfied by every version of
# that row, including one a worker has just claimed -- so the statement would
# move run_at and rewrite the kwargs of a job that is already RUNNING.
# Restated, the recheck fails, nothing is bounced, and the caller falls
# through to the insert. That fall-through IS the bounce-vs-claim race, and
# it resolves correctly: the claimed row has left jorb_debounce_idx, so the
# fresh insert opens the next collapse window rather than conflicting.
#
# `attempts = 0` is jorb_debounce_idx's predicate, restated for the same
# reason and carrying the same meaning: queued and never claimed, i.e. the
# window is still open. It is what keeps a RETRIED debounced job -- queued
# again, but long past its window -- from being bounced by a burst that has
# nothing to do with it.
#
# LEAST clamps to debounce_deadline_at, the cap the FIRST enqueue of this key
# wrote (NULL means the caller accepted unbounded deferral -- 'infinity'
# makes that the same expression rather than a second statement). A bounce
# never rewrites the deadline: the cap belongs to the window, not to the call.
#
# The class check is a QUAL, not a check on the returned row, so a key used
# for two different job classes updates nothing rather than leaving one class
# running with the other's arguments. `parked` still reports the holder, so
# the caller can name it in the refusal; a NULL `fires_at` with a MATCHING
# class is the lost race above, and means "insert instead".
#
# The new run_at is measured on the DATABASE's clock, as the cap it is clamped
# to was (ENQUEUE_DEBOUNCED_SQL): both are compared against each other and
# against a claim's now(), so neither may come from the caller's clock.
#
# Params: $1 debounce_key, $2 the new run_at's deferral (seconds after the
#         database's clock), $3 the new kwargs, $4 the job_name the caller is
#         debouncing.
DEBOUNCE_BOUNCE_SQL = f"""
    WITH parked AS (
        SELECT id, job_name
          FROM jorb
         WHERE debounce_key = $1
           AND state = 'queued'
           AND attempts = 0
    ), bounced AS (
        UPDATE jorb
           SET run_at = LEAST(
                   {_db_clock_after("$2::float8")},
                   COALESCE(debounce_deadline_at, 'infinity'::timestamptz)),
               kwargs = $3,
               updated_at = now()
         WHERE debounce_key = $1
           AND state = 'queued'
           AND attempts = 0
           AND job_name = $4
        RETURNING id, run_at
    )
    SELECT parked.id, parked.job_name, bounced.run_at AS fires_at
      FROM parked LEFT JOIN bounced ON bounced.id = parked.id
"""

# The insert half: open a new collapse window, or discover that somebody else
# opened it first.
#
# ENQUEUE_SQL's columns and parameters exactly, plus the conflict clause --
# and the four-step sequence written out on ENQUEUE_IDENTIFIED_SQL above
# applies here VERBATIM, down to the reason the answer can be no rows at all:
# a speculative insert BLOCKS on an uncommitted conflicting tuple, and the
# row that commits underneath it is then newer than this statement's
# snapshot. The loop that re-asks with a fresh snapshot is JobClient.debounce,
# and its next attempt bounces the row it could not see.
#
# Inference restates jorb_debounce_idx's predicate for the same reason
# ENQUEUE_IDENTIFIED_SQL restates jorb_idempotency_idx's: PostgreSQL refuses to
# guess which partial index an ON CONFLICT means.
#
# The tag rows are written off `opened`, so a call that collapsed nothing and
# inserted nothing writes none.
#
# Params: ENQUEUE_SQL's, with $16 the debounce_key (never NULL here), the
# run_at deferral the period (clamped to the cap), and the
# debounce_deadline_at deferral the cap, or NULL for unbounded deferral --
# both seconds after the database's clock -- then the tag arrays
# (_tagged_params).
ENQUEUE_DEBOUNCED_SQL = f"""
    WITH opened AS (
        {_ENQUEUE_INTO}
        {_ENQUEUE_VALUES}
        ON CONFLICT (debounce_key)
            WHERE debounce_key IS NOT NULL AND state = 'queued' AND attempts = 0
            DO NOTHING
        RETURNING id, run_at
    ), tagged AS (
        {tag_insert_sql("opened", _TAG_FIRST_PARAM)}
    )
    SELECT id, run_at FROM opened
"""

# The multi-row form of ENQUEUE_SQL: the same columns, filled from one array
# per column, so a batch is ONE statement — and therefore all-or-nothing
# without a transaction of its own. Every multi-row writer (enqueue_batch,
# create_fan_out) goes through this, so "a batch job loses nothing by being
# batched" stays true of the SQL as well as of the row construction.
#
# The two jsonb columns ($2 kwargs, $12 admin_data) arrive as arrays of JSON
# TEXT, one document per row, cast element-wise. A Python list of dicts is
# one JSON document to the driver (an array of objects), never a jsonb[] of
# documents, so the documents are written by the caller (_insert_batch_rows,
# through database.jsonb_param) and cast here. The one array column,
# tenant_hierarchy, arrives the same way for the same reason -- one array
# literal per row, cast per row in the select list.
#
# THE IDS ARE DRAWN FIRST, in `batch`, one per row in the order given: the
# tag rows ($N+1.., tags.TagColumns.batch_params, each carrying its job's
# 1-based number) join on that number to find their job's id, which an
# INSERT's RETURNING cannot be relied on to give back in input order. The
# same numbering orders the ids this statement returns. `batch` is
# MATERIALIZED (nextval is volatile, so it would be anyway): every reader
# sees one id per row, drawn once.
ENQUEUE_BATCH_SQL = f"""
    WITH batch AS MATERIALIZED (
        SELECT nextval(pg_get_serial_sequence('jorb', 'id')) AS id, r.*
          FROM UNNEST(
            {_BATCH_UNNEST}
          ) WITH ORDINALITY AS r({_BATCH_ALIASES}, ord)
    ), job AS (
        INSERT INTO jorb (id, {", ".join(ENQUEUE_COLUMN_NAMES)})
        SELECT batch.id, {_BATCH_SELECT}
          FROM batch
         ORDER BY batch.ord
    ), tagged AS (
        {batch_tag_insert_sql("batch", _TAG_FIRST_PARAM)}
    )
    SELECT id FROM batch ORDER BY ord
"""

#: The two parameters ENQUEUE_OWNED_BATCH_SQL adds to ENQUEUE_BATCH_SQL's,
#: after the batch's seven tag arrays: each row's owner lock key
#: (owner_lock_text), and the bound on the wait for each lock in milliseconds
#: (JobClient.owner_admission_timeout_seconds).
_OWNED_KEYS_PARAM: Final = _TAG_FIRST_PARAM + 7
_OWNED_BOUND_PARAM: Final = _OWNED_KEYS_PARAM + 1

# ENQUEUE_BATCH_SQL for rows that name an OWNER -- a single owned enqueue is a
# batch of one -- admitted against each queue's max_pending_per_owner first.
#
# `admit` runs jorb_admit_owners over the rows' queues and owners (the same
# arrays the rows are unnested from) and the lock key of each; it locks every
# limited (queue, owner) for the transaction and counts that owner's live jobs
# AFTER the lock, in a snapshot of its own (models.JORB_ADMIT_OWNERS says why
# that is the part that makes the limit exact), waiting for each lock at most
# the bound. `batch` draws its ids and the
# INSERT writes its rows only when nothing was refused, so a refusal writes
# nothing -- no job row, no tag row, not even a burned id -- and the statement
# answers one row naming the refusal instead of the ids.
#
# A SEPARATE STATEMENT, not a branch of ENQUEUE_BATCH_SQL: a job that names no
# owner -- every job, by default -- keeps the statement it always had and never
# calls the function.
ENQUEUE_OWNED_BATCH_SQL = f"""
    WITH admit AS MATERIALIZED (
        SELECT jorb_admit_owners(
                   ${_ROW_QUEUE + 1}::text[],
                   ${_ROW_OWNER + 1}::text[],
                   ${_OWNED_KEYS_PARAM}::text[],
                   ${_OWNED_BOUND_PARAM}::integer) AS refused
    ), batch AS MATERIALIZED (
        SELECT nextval(pg_get_serial_sequence('jorb', 'id')) AS id, r.*
          FROM UNNEST(
            {_BATCH_UNNEST}
          ) WITH ORDINALITY AS r({_BATCH_ALIASES}, ord)
         WHERE (SELECT refused FROM admit) IS NULL
    ), job AS (
        INSERT INTO jorb (id, {", ".join(ENQUEUE_COLUMN_NAMES)})
        SELECT batch.id, {_BATCH_SELECT}
          FROM batch
         ORDER BY batch.ord
    ), tagged AS (
        {batch_tag_insert_sql("batch", _TAG_FIRST_PARAM)}
    )
    SELECT id, refused FROM (
        SELECT batch.id, NULL::text[] AS refused, batch.ord FROM batch
        UNION ALL
        SELECT NULL::bigint, admit.refused, 0 FROM admit WHERE admit.refused IS NOT NULL
    ) answered
    ORDER BY ord
"""


#: Where `start_machine()` puts a machine unless told otherwise. Machines park
#: on `recv()` waiting for events, so a machine on the default queue is a
#: worker slot held indefinitely against ordinary work. Defaulting them
#: elsewhere makes the safe arrangement the one you get without reading
#: anything; `queue=` overrides it.
DEFAULT_MACHINE_QUEUE: Final = "machines"

#: How long `run()` waits for its best-effort cancellation after the caller
#: has already stopped waiting. Bounded because that cleanup runs inside an
#: exception handler on the way OUT: an exhausted pool or a database that
#: went away made it wait forever, so the TimeoutError the caller was told to
#: catch never arrived and the call hung on the tidying instead of the work.
#: Short on purpose — the cancel is best effort, the exception is not.
_RUN_CANCEL_TIMEOUT: Final = 5.0

#: How many times a SPECULATIVE ENQUEUE re-runs its statement when that
#: statement comes back empty -- shared by the identified and the debounced
#: paths, which face the same semantics because they are the same shape:
#: INSERT ... ON CONFLICT DO NOTHING against a caller-chosen key.
#:
#: Empty means the key was committed by another transaction AFTER this
#: statement's snapshot was taken, so the statement could neither insert over
#: the row nor see it (ENQUEUE_IDENTIFIED_SQL's comment walks through the
#: four steps). Re-running takes a FRESH SNAPSHOT, which is why this is a
#: loop and not a longer statement, and one retry is normally the whole of
#: it: the writer we waited for has already committed.
#:
#: More than one is only needed if ANOTHER writer claims the key in the gap,
#: so the budget is a backstop against a pathological stream of them and not
#: a wait for anything. It is deliberately NOT the answer to a transaction
#: that never commits -- that case blocks inside PostgreSQL at step 2 and
#: never reaches this loop at all.
_SPECULATIVE_ATTEMPTS: Final = 5

#: Pause between those attempts, growing linearly. Nonzero so a pile-up of
#: writers is not spun on, and tiny because there is nothing to wait for:
#: the commit we lost to has already happened.
_SPECULATIVE_BACKOFF: Final = 0.01


@dataclass
class JobHandle:
    """A job id paired with the client that enqueued it.

    Returned by JobClient.enqueue_handle() (plain enqueue() still returns a
    bare int for simple use). Every method delegates to the client, so a
    handle stays valid for the job's whole life — retries keep the same id.
    """

    id: int
    client: JobClient

    async def status(self) -> str | None:
        """Current state, or None if the row no longer exists."""
        info = await self.client.get_job(self.id)
        return info.state if info else None

    async def result(self, timeout: float | None = None) -> Any:
        """WAIT for the result — the same contract as MachineHandle.result(),
        so `await handle.result()` means one thing across both handle kinds.
        For a non-blocking peek that returns None until the job finishes, use
        get_job_result()."""
        return await self.client.wait_for_result(self.id, timeout=timeout)

    #: The two spellings are ONE method: `wait()` reads better at a call site
    #: that ignores the value, `result()` at one that uses it, and a second
    #: body would be a second thing to keep in step.
    wait = result

    async def cancel(self) -> CancelOutcome:
        """Cancel the job; see JobClient.cancel_job()."""
        return await self.client.cancel_job(self.id)

    async def event(self, key: str, timeout: float | None = None) -> Any:
        """Wait for a jorb_event published by this job; see get_event()."""
        return await self.client.get_event(self.id, key, timeout=timeout)


class UnhandledEventError(JobError):
    """An event was refused because the machine's current state has no edge
    for it — raised BEFORE the message is sent.

    This is the whole reason `MachineHandle.send()` checks. Once a message
    reaches the mailbox, the machine's `recv()` consumes it and checkpoints
    the consumption whether or not any transition fires, so an event sent to
    the wrong state is not queued, not deferred and not returned: it is gone.
    In-process FSM libraries can afford to raise on the machine's own thread
    and leave the caller's event intact; a durable mailbox cannot.
    """

    def __init__(self, job_id: int, state: str, event: str, accepted: list[str]):
        super().__init__(
            f"machine {job_id} is in {state!r}, which has no transition for "
            f"{event!r}"
            + (f"; it accepts {accepted}" if accepted else " (a final state)"),
            job_id,
        )
        self.state = state
        self.event = event
        self.accepted = accepted


@dataclass
class MachineHandle:
    """A durable state machine, driven from outside the worker.

    Everything here is built on the ordinary client API — `enqueue`,
    `send_message`, `get_event` — because a machine *is* an ordinary job.
    What this adds is the vocabulary: it knows the mailbox topic, the payload
    field naming the event, and the reserved state key, so callers do not
    have to hold those three strings correctly at every call site.

    Pass `machine=YourMachineClass` and it can also answer from the
    declaration, locally and without a round trip: which states exist, what
    the diagram is, and — the one that matters — whether an event would be
    accepted right now, checked before the send rather than discovered
    afterwards by its absence.
    """

    id: int
    client: JobClient
    machine: type[Any] | None = None

    @property
    def _state_key(self) -> str:
        return self.machine.state_key if self.machine is not None else fsm.STATE_KEY

    @property
    def _topic(self) -> str:
        return self.machine.topic if self.machine is not None else fsm.EVENT_TOPIC

    async def state(self, timeout: float | None = None) -> str:
        """The machine's current state.

        With `timeout=None` this returns immediately if the state has been
        published and waits forever if it has not — a machine that has been
        enqueued but not yet claimed has no state row at all. Pass a timeout
        to bound that wait.
        """
        published = await self.client.get_event(
            self.id, self._state_key, timeout=timeout
        )
        state = _machine_state_of(published)
        if state is None:
            raise JobError(
                f"job {self.id} published {self._state_key!r} as {published!r}, "
                f"which is not a machine state",
                job_id=self.id,
            )
        return state

    async def wait_for_state(
        self, *states: str, timeout_seconds: float | None = None
    ) -> str:
        """Block until the machine is in one of `states`, and return which.

        Waits on a *state*, not on a transition: a caller waiting for
        "shipped" wants to stop when the machine IS shipped, including when it
        got there before this call — which an edge subscription would miss
        forever.

        The predicate goes down into the client's notification wait rather
        than being checked in a loop up here. That difference is not
        cosmetic: a loop calling `state()` re-registers demand on every pass,
        and demand registration is an `UPDATE` on the `jorb` row, so a 4 Hz
        waiter would write to the hottest table in the system four times a
        second to ask something a NOTIFY answers for free.
        """
        wanted = set(states)
        value = await self.client.wait_for_event(
            self.id,
            self._state_key,
            accept=lambda published: _machine_state_of(published) in wanted,
            timeout=timeout_seconds,
        )
        return str(_machine_state_of(value))

    async def may(self, event: str) -> bool:
        """Would `event` be accepted in the machine's current state?

        Requires the declaration (`machine=`); without it there is nothing to
        check against, because the transition table lives in the code rather
        than in a row.
        """
        if self.machine is None:
            raise ValueError(
                "may() needs the machine class: MachineHandle(..., machine=Order)"
            )
        return bool(self.machine.may(await self.state(), event))

    async def send(self, event: str, *, check: bool = True, **payload: Any) -> int:
        """Deliver a transition event, refusing one the current state drops.

        `check` is on by default and needs the declaration; it costs one read
        of the state event. Turn it off for a machine you do not hold the
        class for, or when racing the machine deliberately — but understand
        what you are turning off: an unaccepted event is consumed and
        discarded, so without the check a typo in an event name is silent.
        """
        if check and self.machine is not None:
            current = await self.state()
            if not self.machine.may(current, event):
                raise UnhandledEventError(
                    self.id,
                    current,
                    event,
                    sorted(self.machine.edges.get(current, {})),
                )
        return await self.client.send_message(
            self.id, {fsm.EVENT_FIELD: event, **payload}, topic=self._topic
        )

    async def history(self) -> list[dict[str, Any]]:
        """The machine's own transition log, oldest first.

        Read from `jorb_step`, not `jorb_history`: the latter records the
        JOB's lifecycle (claimed, running, queued...), which for a machine is
        mostly the wake/sleep cycle. The transitions are the checkpointed
        actions, named `source--event->target` by the loop.

        Compaction discards steps once they can no longer be replayed, so this
        is the log of the CURRENT turn, not of all time. A machine that needs
        a permanent audit trail should publish one — as its own events, or in
        its own table from inside a `transaction()`.
        """
        return await self.client.get_steps(self.id)

    async def result(self, timeout: float | None = None) -> Any:
        """Wait for the machine to reach a final state and return its result."""
        return await self.client.wait_for_result(self.id, timeout=timeout)

    async def cancel(self) -> CancelOutcome:
        """Stop the machine wherever it is. Its last state stays published."""
        return await self.client.cancel_job(self.id)

    def diagram(self) -> str:
        """The declaration as Mermaid. Local, needs no database."""
        if self.machine is None:
            raise ValueError(
                "diagram() needs the machine class: MachineHandle(..., machine=Order)"
            )
        return str(self.machine.to_mermaid())


def _machine_state_of(published: Any) -> str | None:
    """The state name out of a published `machine.state` value.

    Tolerant on purpose: the key is reserved but writable, so a caller may
    find something that is not the `{"state": ...}` shape a machine writes.
    Returning None makes that a state no predicate matches, rather than a
    `TypeError` from inside a notification callback where it would be hard to
    attribute.
    """
    if isinstance(published, dict):
        state = published.get("state")
        return None if state is None else str(state)
    return None


@dataclass
class SyncMachine:
    """Blocking mirror of `MachineHandle`, for scripts and cron jobs.

    Written out rather than generated, because a synchronous API whose
    methods only exist at runtime is one no editor can complete and no type
    checker can check — which defeats the point of having a declaration in
    the first place.
    """

    handle: MachineHandle
    _run: Callable[[Awaitable[Any]], Any]

    @property
    def id(self) -> int:
        return self.handle.id

    def state(self, timeout: float | None = None) -> str:
        """Blocking MachineHandle.state()."""
        return str(self._run(self.handle.state(timeout=timeout)))

    def wait_for_state(self, *states: str, timeout_seconds: float | None = None) -> str:
        """Blocking MachineHandle.wait_for_state()."""
        return str(
            self._run(
                self.handle.wait_for_state(*states, timeout_seconds=timeout_seconds)
            )
        )

    def may(self, event: str) -> bool:
        """Blocking MachineHandle.may()."""
        return bool(self._run(self.handle.may(event)))

    def send(self, event: str, *, check: bool = True, **payload: Any) -> int:
        """Blocking MachineHandle.send()."""
        return int(self._run(self.handle.send(event, check=check, **payload)))

    def history(self) -> list[dict[str, Any]]:
        """Blocking MachineHandle.history()."""
        rows: list[dict[str, Any]] = self._run(self.handle.history())
        return rows

    def result(self, timeout: float | None = None) -> Any:
        """Blocking MachineHandle.result()."""
        return self._run(self.handle.result(timeout=timeout))

    def cancel(self) -> CancelOutcome:
        """Blocking MachineHandle.cancel(): the same ``CancelOutcome``."""
        outcome: CancelOutcome = self._run(self.handle.cancel())
        return outcome

    def diagram(self) -> str:
        """The declaration as Mermaid. Local, needs no database or loop."""
        return self.handle.diagram()


#: What a wait parks on: a job id ('jorb_done') or (job id, key) ('jorb_event',
#: 'jorb_stream').
type _WaitKey = int | tuple[int, str]


@contextlib.contextmanager
def _pending_key_free(pending_key: str | None, queue: str | None) -> Iterator[None]:
    """Raise :class:`PendingKeyHeld` for the unique violation that means a
    queued job already holds the pending_key; every other error passes."""
    try:
        yield
    except IntegrityError as e:
        if not is_unique_violation(e) or e.constraint_name != PENDING_KEY_INDEX:
            raise
        raise PendingKeyHeld(pending_key, queue, e.constraint_name) from e


@dataclass(eq=False)
class JobClient:
    """
    High-level client for the job engine's queues.

    Provides a clean interface for job submission and management on the
    platform's database, with type hints and support for every feature of
    the job engine.

    Usage:
        # Context manager (recommended): the client opens, and closes, its
        # own Database at DATABASE_URL (or at the url given)
        async with await JobClient.create() as client:
            job_id = await client.enqueue('MyJob', arg=123)

        # On a Database the application already holds: the client never
        # disconnects it
        client = JobClient(app_db)
        try:
            job_id = await client.enqueue('MyJob', arg=123)
        finally:
            await client.close()

    Args:
        db: the platform ``Database`` every statement runs through. Passed
            in, it remains the CALLER's -- close() will not disconnect a
            database it did not open (``create()`` opens its own and does).
            A statement the client runs inside a transaction the caller has
            open on it joins that transaction (see ``enqueue``).
        priority_ceiling: the priority ceiling THIS deployment's workers run
            with (`hyper jobs worker --priority-ceiling`, default 1000). Every enqueue and priority
            change through this client is refused above it, because a job
            above the fleet's ceiling is never claimed and says so nowhere.
            Raise it only to match workers you actually run at that ceiling.
        app_version: the APPLICATION code version to stamp on every enqueue
            through this client (default: None -- unpinned work, claimable
            by any worker). A stamped job is claimed ONLY by a worker
            advertising the same version (`hyper jobs worker --app-version`), so declaring
            it here pins this deployment's work to matching code. Per-call
            `app_version=` overrides it; a deployment that wants MOST work
            unpinned leaves this unset and pins the individual jobs instead.
        owner_admission_timeout_seconds: seconds an enqueue naming an owner, on a
            queue with `max_pending_per_owner`, waits for that owner's
            admission lock while another enqueue for the same owner holds it
            (until that enqueue's transaction ends). Past it the enqueue is
            refused with OwnerAdmissionTimeout and writes nothing. None (the
            default) is the platform setting JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS
            (5 s). Must be above 0: no admission waits forever.

    Waits (``wait_for_result``, ``get_event``, ``wait_for_event``,
    ``read_stream``) ride LISTEN/NOTIFY through the process's listener
    (``hyperdjango.listen``): one subscription per channel per client, opened
    on the first wait and delivered on that wait's event loop, closed by
    ``close()``. A client's waits run on one event loop at a time; a wait on
    another loop moves the subscriptions there.
    """

    db: Database = field(repr=False)
    _: KW_ONLY
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    app_version: str | None = None
    owner_admission_timeout_seconds: float | None = None
    #: owner_admission_timeout_seconds resolved and in lock_timeout's unit (ms): what
    #: every owned enqueue binds as jorb_admit_owners' p_lock_timeout_ms.
    _owner_admission_ms: int = field(default=0, init=False, repr=False)
    # A Database handed to the constructor belongs to the CALLER -- a web app
    # shares one between its ORM and this client, and close() disconnecting it
    # would take the whole process's database access down with one client.
    # create() sets this for the database it opens itself.
    _owns_db: bool = field(default=False, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    # The LISTEN subscriptions behind every wait, and the loop their
    # notifications are delivered on. Both written only on that loop.
    # The install this client's Database reaches (``db.install_of``), read
    # once, before the first subscription: the notifications its waits act
    # on are the ones naming it.
    _install: str = field(default="", init=False, repr=False)
    _subscriptions: tuple[Subscription, ...] = field(default=(), init=False, repr=False)
    _listen_loop: asyncio.AbstractEventLoop | None = field(
        default=None, init=False, repr=False
    )
    # The Events parked waits sleep on, keyed by what they wait for. Read and
    # written only on the listen loop: the notification handlers run there
    # (on_loop), never on the listener's thread.
    _done_waiters: dict[_WaitKey, list[asyncio.Event]] = field(
        default_factory=dict, init=False, repr=False
    )
    _event_waiters: dict[_WaitKey, list[asyncio.Event]] = field(
        default_factory=dict, init=False, repr=False
    )
    _stream_waiters: dict[_WaitKey, list[asyncio.Event]] = field(
        default_factory=dict, init=False, repr=False
    )
    _dag_waiters: dict[_WaitKey, list[asyncio.Event]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        check_priority_range(self.priority_ceiling, "priority_ceiling")
        self.app_version = validate_app_version(self.app_version)
        if self.owner_admission_timeout_seconds is None:
            self.owner_admission_timeout_seconds = float(
                get_setting("JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS")
            )
        self._owner_admission_ms = owner_admission_bound_ms(
            self.owner_admission_timeout_seconds
        )

    @classmethod
    async def create(
        cls,
        url: str | None = None,
        *,
        min_size: int | None = None,
        max_size: int | None = None,
        priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
        app_version: str | None = None,
        owner_admission_timeout_seconds: float | None = None,
        host: str | None = None,
        port: int | str | None = None,
        dbname: str | None = None,
        user: str | None = None,
        password: str | None = None,
        **connect_params: db.ConnectParamValue,
    ) -> JobClient:
        """A client on its OWN Database, which ``close()`` disconnects.

        Args:
            url: the database to open; None (the default) is the platform's
                own (``DATABASE_URL`` and the settings tiers, through
                ``db.open_database``).
            host / port / dbname / user / password: the database by its
                parts, as the original ``JobClient.create(host, port, ...)``
                took them -- ``host`` may be a Unix-socket directory or a
                comma-separated host list.
            **connect_params: further connection parameters (``sslmode``,
                ``sslrootcert``, ``target_session_attrs``, ``passfile``,
                ``service``, ``options`` ...: libpq's keywords).
                All of these build the URL through
                ``db.client_database_url``: the URL stays the one authority,
                and a keyword contradicting ``url`` is refused by name.
            min_size / max_size: the pool's bounds; None (the default) lets
                the platform size it.
            priority_ceiling: this fleet's worker priority ceiling
                (`hyper jobs worker --priority-ceiling`, default 1000); enqueueing above it is
                refused. See the class docstring.
            app_version: code version to stamp on every enqueue through this
                client (default: None — unpinned). See the class docstring.
            owner_admission_timeout_seconds: seconds an owned enqueue waits for its
                owner's admission lock (default: None — the platform's
                JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS). See the class docstring.

        Example:
            client = await JobClient.create(priority_ceiling=500)
        """
        url = db.client_database_url(
            url,
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            connect_params=connect_params,
        )
        opened = await db.open_database(url, min_size=min_size, max_size=max_size)
        try:
            client = cls(
                opened,
                priority_ceiling=priority_ceiling,
                app_version=app_version,
                owner_admission_timeout_seconds=owner_admission_timeout_seconds,
            )
        except BaseException:
            # a refused app_version leaves no client to close the pool
            await opened.disconnect()
            raise
        client._owns_db = True
        return client

    @classmethod
    async def from_config(
        cls,
        config_path: str = DEFAULT_CONFIG_PATH,
        *,
        url: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        priority_ceiling: int | None = None,
        app_version: str | None = None,
        owner_admission_timeout_seconds: float | None = None,
    ) -> JobClient:
        """A client on its OWN Database (``close()`` disconnects it), built
        from the deployment's ``jobs.toml`` -- the file every ``hyper
        jobs`` daemon reads -- so the producer half of a version pin and of
        the priority ceiling reads the same declaration the workers do.

        ``priority_ceiling`` left None is the file's ``priority_ceiling`` (else 1000);
        ``app_version`` left None is the file's ``app_version`` (else None:
        unpinned) -- each after its ``JOBS_*`` environment override, as
        every daemon resolves them. ``url`` left None is the database every
        daemon and every application queue uses (``db.jobs_database_url``:
        the ``JOB_ENGINE_DATABASE_URL`` setting, else the platform's), with the
        file's ``[db_params]`` merged in. A file at ``config_path`` must exist
        and load: a missing or invalid one is a ``ConfigError`` naming it,
        never a client built from defaults the operator did not write.

        Example:
            client = await JobClient.from_config("./jobs.toml")
        """
        config = load_deployment_config(config_path, named=True)
        return await cls.create(
            db.jobs_database_url(url, config.db_params) or None,
            min_size=min_size,
            max_size=max_size,
            priority_ceiling=(
                config.priority_ceiling
                if priority_ceiling is None
                else priority_ceiling
            ),
            app_version=(
                config.declared_app_version if app_version is None else app_version
            ),
            owner_admission_timeout_seconds=owner_admission_timeout_seconds,
        )

    async def close(self) -> None:
        """Close the LISTEN subscriptions, and the Database IF this client
        opened it (``create()``).

        A Database passed to the constructor is the caller's: it may be shared
        with the rest of their application, so disconnecting it here would
        take that application's database access down with one client.
        Idempotent; a closed client opens no new subscriptions.
        """
        if self._closed:
            return
        self._closed = True
        self._unsubscribe()
        if self._owns_db:
            await self.db.disconnect()

    async def __aenter__(self) -> JobClient:
        """Context manager entry"""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Context manager exit"""
        await self.close()

    def _enqueue_db(
        self, *, after_commit: bool = True, using: Database | None = None
    ) -> Database:
        """The Database an enqueue writes through, decided by the
        transaction the row is to be part of.

        By default (``after_commit=True``, no ``using``) that is the
        transaction this flow has open, the innermost one. None open, or one
        open on this client's own Database: the client's Database, and a
        write through it joins that transaction (the platform's transactions
        are scoped to the flow). One open on ANOTHER handle onto the same
        database (an application's own Database beside this client's): that
        handle, so the row is written on the connection the transaction
        holds and commits or rolls back with the caller's rows. One open on a
        different database: refused by name (CrossDatabaseEnqueue), because
        the row cannot be part of it.

        ``using`` names the handle whose transaction it is instead of the
        flow's innermost one, by the same rules; a ``using`` handle with no
        transaction open names no transaction, and the row is written now.

        ``after_commit=False`` is the row written now: through the client's
        Database, on a connection of its own (a statement through one handle
        never runs inside another handle's transaction), committed by
        itself. Refused while the client's own handle has a transaction open
        in this flow -- a statement through it is part of that transaction,
        so "now, on its own" cannot be kept.
        """
        if using is not None and not isinstance(using, Database):
            raise TypeError(
                f"using= takes the Database a transaction is open on, not "
                f"{type(using).__name__}"
            )
        if after_commit:
            caller_tx = transaction_db(using)
            if caller_tx is self.db:
                return self.db
            if caller_tx is not None:
                if not caller_tx.same_database_as(self.db):
                    raise CrossDatabaseEnqueue(
                        f"enqueue inside a transaction on "
                        f"{redact_url_password(caller_tx.url)}, which is not "
                        f"this client's database "
                        f"{redact_url_password(self.db.url)}: the job row "
                        f"cannot be part of that transaction. Enqueue after it "
                        f"commits, open the transaction on the client's "
                        f"database, or pass after_commit=False to write the "
                        f"row now"
                    )
                return caller_tx
            if using is None:
                # transaction_db() found no transaction in this flow at all.
                return self.db
        if self.db.in_transaction():
            reason = (
                "after_commit=False"
                if not after_commit or using is None
                else f"using={redact_url_password(using.url)!r}, a handle with "
                f"no transaction open,"
            )
            raise ValueError(
                f"{reason} asks for the row to be written now, on its own, but "
                f"this flow has a transaction open on the client's own handle "
                f"{redact_url_password(self.db.url)}: every statement through it "
                f"is part of that transaction. Enqueue after it commits, or let "
                f"the row ride it (after_commit=True, without using=)"
            )
        return self.db

    @contextlib.contextmanager
    def _schema_installed(self) -> Iterator[None]:
        """Turn "relation jorb does not exist" into the answer.

        The first thing an application does against a database nobody set up
        is enqueue, and the database's message is true and useless -- it
        names no database and no fix. Say both; the original is chained so
        the traceback keeps the SQL detail.

        Worded for any verb, not just enqueue: every client method that
        touches a jorb table first (enqueue, enqueue_identified, debounce, the
        pipeline, the fork pair) runs inside this, and the answer is the same
        one for all of them.
        """
        try:
            yield
        except ProgrammingError as e:
            if e.sqlstate != _UNDEFINED_TABLE:
                raise
            raise RuntimeError(
                f"The jobs schema is not installed in "
                f"{redact_url_password(self.db.url)}: {SCHEMA_REMEDY}"
            ) from e

    # =========================================================================
    # Job Enqueueing
    # =========================================================================

    async def enqueue(
        self,
        job_name: str,
        *,
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        run_at: datetime | None = None,
        run_in_seconds: float | None = None,
        capability: str | None = None,
        uid: int | None = None,
        run_group: int | None = None,
        waitfor_job: int | None = None,
        waitfor_group: int | None = None,
        pending_key: str | None = None,
        idempotency_key: str | None = None,
        lane: str | None = None,
        owner: str | None = None,
        app_version: str | None = None,
        admin_data: dict[str, Any] | None = None,
        tags: dict[str, Any] | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        # result storage & passing
        save_result: bool = True,
        use_result_from: int | None = None,
        # retry policy (None: not named here -- the job class's, else the
        # worker's; retry_strategies.resolve_retry_columns)
        retry_strategy: str | None = None,
        max_attempts: int | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        # timeout enforcement
        timeout_seconds: float | None = None,
        on_timeout: str = "retry",
        priority_ceiling: int | None = None,
        # which transaction the row is part of
        after_commit: bool = True,
        using: Database | None = None,
        **kwargs: Any,
    ) -> int:
        """
        Enqueue a job.

        Args:
            job_name: Python class path (e.g., 'myapp.jobs.SendEmail')
            queue: Queue name (default: 'default')
            priority: Priority — LOWER numbers are more urgent; workers only
                claim jobs with priority <= their own ceiling (default: 100).
                Above the ceiling this client was built with (see
                priority_ceiling) the enqueue is REFUSED rather than accepted
                into a job nothing would ever claim.
            priority_ceiling: override this client's ceiling for this one call
                (default: the client's, itself defaulting to 1000)
            run_at: An absolute instant the caller chose, written as given
                (default: the DATABASE's now(), the clock every claim judges
                run_at on -- never this host's clock)
            run_in_seconds: Or how long after the database's now(): seconds, a
                finite number >= 0 (not with run_at)
            capability: Required worker capability (default: None)
            uid: A numeric label the job carries (a user id), for finding
                it (``search_jobs(uid=)``, ``hyper jobs jobs list --uid``);
                inherited by a fork. It isolates and limits nothing: the
                job's tenant is ``tenant``, its fair-share lane
                ``lane``, its per-caller cap ``owner``.
            run_group: Group ID for pipeline tracking (default: None)
            waitfor_job: Wait for this job ID to complete (default: None)
            waitfor_group: Wait for all jobs in this group (default: None)
            pending_key: A uniqueness key that collapses duplicate
                submissions of work that has not started: one QUEUED row per
                (pending_key, queue), so a second enqueue while the first is
                still queued raises PendingKeyHeld — and the key RE-ARMS
                once the job is claimed (default: None)
            idempotency_key: This exact work happens AT MOST ONCE. Unique across
                every state, so if a job with this key already exists — queued,
                running, finished, dead-lettered — the enqueue returns THAT job's id
                instead of writing a second row, and never raises. Bounded by
                retention: reaping the terminal row frees the key, so scope
                keys to a time you can name (an order id, a date stamp) if you
                need uniqueness beyond `--retention-days`. Use
                enqueue_identified() when you must know which of the two
                happened (default: None)
            lane: The FAIR-SHARE LANE this job belongs to — a
                tenant, an account, an api key. Inert unless the job's queue
                has `lane_limits` set (`hyper jobs queues limits QUEUE
                --lane-limits`), and on such a queue the queue's
                max_active_jobs and rate_limit are counted PER lane, so one
                tenant cannot starve the rest. Jobs with no key form ONE lane
                of their own: never hidden, never refused for being
                unlabelled. Inherited by a fork, like uid and tags. Max
                MAX_KEY_LENGTH characters (default: None)
            owner: WHOSE pending work this job counts against -- a user, an
                organization, any key the caller chooses. Inert unless the
                job's queue sets `max_pending_per_owner` (`hyper jobs queues
                limits QUEUE --max-pending-per-owner N`); on such a queue the
                enqueue is refused with OwnerLimitExceeded, writing nothing,
                when the owner already has N live (queued, claimed, running,
                waiting) jobs there -- decided under a lock on (queue, owner),
                so every process together keeps it. That lock is held by an
                enqueue for the owner until its transaction ends; waiting
                longer than `owner_admission_timeout_seconds` for it refuses the
                enqueue with OwnerAdmissionTimeout, writing nothing. Kept by
                retry and rerun, inherited by a fork. Not combinable with idempotency_key or
                debounce (an enqueue that may write no row). Max
                MAX_KEY_LENGTH characters (default: None)
            app_version: PIN this job to a code version: only a worker
                advertising the same `hyper jobs worker --app-version` will claim it, and it
                stays 'queued' while none is running. Default None means this
                CLIENT's declared version (JobClient(db, app_version=...)),
                and unpinned when the client
                declared none — an unpinned job is claimed by every worker,
                versioned ones included. For a rolling deploy that must not
                resume a job's checkpoints on new code. NOT inherited by a
                fork unless the fork asks; kept across retry and rerun, which
                re-execute the same row. Max MAX_APP_VERSION_LENGTH
                characters; '' is refused (default: None)
            admin_data: The caller's free-form annotations, stored as given
                and opaque to the platform: nothing filters on them and no
                component reads them (default: None)
            tags: The caller's OWN labels — customer, tenant, region, batch —
                as a flat dict of string keys to scalar values (str, int,
                float, bool or None), filterable later via
                search_jobs(tags=...) / `hyper jobs jobs list --tag`. Each
                is a jorb_tag row written in the enqueue's own statement;
                unlike admin_data they are indexed. At most MAX_TAGS, keys
                up to MAX_KEY_LENGTH and text values up to
                MAX_TAG_VALUE_LENGTH characters, integers 64-bit
                (default: None)
            tenant: The tenant the job runs inside. By default the one the
                enqueuing code is inside (``get_tenant()``, read now), so a
                job an organization-scoped request enqueues queries that
                organization's rows; ``None`` runs it unscoped on purpose; a
                ``TenantRef`` names one. The enqueuing span travels too: the
                job runs as its child (``hyperdjango.telemetry.carry``).
            save_result: Store job result in database (default: True; pass
                False to discard results of large/uninteresting jobs)
            use_result_from: Inject the (run-time) result of this job ID into
                this job's kwargs as 'upstream_result' when it executes.
                Combine with waitfor_job so the upstream has finished first.
            retry_strategy: 'exponential', 'linear', 'quadratic',
                'fibonacci', 'fixed' — anything else is refused (an unknown
                strategy would silently fall back to exponential)
            max_attempts: Attempts before the job dead-letters
            retry_delay_seconds: Starting retry delay in seconds, fractional
                (0.05 is 50 ms, stored as given). A finite number >= 0, else
                refused by name.
            max_retry_delay_seconds: Maximum retry delay cap in seconds,
                fractional; the same bounds.
            retry_backoff: The exponential strategy's multiplier -- retry n
                waits retry_delay_seconds * retry_backoff**(n-1). A finite
                number >= 1, else refused by name; the other strategies do
                not read it.

                Each retry option this enqueue does not name (None) is left
                NULL on the row and resolved by the worker that runs the job:
                the job class's declared setting (``Job.max_attempts`` and
                the rest), else the worker's ``--max-attempts`` / the engine
                default (exponential, 1 s, 3600 s, 2.0). A value named here
                wins over both. See retry_strategies.resolve_retry_columns.
            after_commit: True (the default): the row rides the transaction
                this flow has open on the client's database (see below), so
                the job exists if and only if that transaction commits.
                False: the row is written NOW, on its own connection,
                visible to workers at once and kept whatever the caller's
                transaction does -- the escape from CrossDatabaseEnqueue too,
                since the row is then part of no transaction. Refused
                (ValueError) while this flow has a transaction open on the
                client's OWN handle: every statement through it is part of
                that transaction, so the row cannot be written outside it.
            using: the Database handle whose open transaction the row rides,
                instead of the flow's innermost one -- a caller that writes
                through its own handle while an outer transaction is open on
                another. A handle onto the client's database carries the row
                on that transaction's connection; a handle in a transaction
                on a DIFFERENT database is refused (CrossDatabaseEnqueue);
                a handle with no transaction open names none to ride, so the
                row is written now, as with after_commit=False (and refused
                the same way while the client's own handle is in one).
            timeout_seconds: This job's deadline in seconds (fractional, above 0; 0 is
                refused), overriding the job class's `timeout_seconds` attribute and
                the worker's --default-timeout-seconds. None (the default)
                defers to the class, then the worker; a job with no deadline
                at all is a class whose `timeout` is None.
            on_timeout: What a blown deadline means — 'retry' (default: spend
                the retry budget) or 'fail' (terminal on the first overrun).
                Applies to WHICHEVER deadline binds: timeout_seconds above,
                the job class's `timeout_seconds`, or the worker default. Any other
                value raises ValueError.
            **kwargs: Job arguments (passed to job class)

        Returns:
            Job ID — of the job this call created, or, when idempotency_key
            names a job that already exists, of that one.

        Inside a transaction (the transactional outbox): an enqueue made
        while this flow has a ``db.transaction()`` open on the client's
        database -- through ``client.db`` or any other Database handle onto
        it -- is written in that transaction, so the job becomes visible if
        and only if the transaction commits:

            async with client.db.transaction():
                await client.db.execute("INSERT INTO orders ...")
                await client.enqueue('myapp.jobs.FulfillOrder', order_id=42)

        ``debounce_key`` is REFUSED here (see _NO_OUTBOX_DEBOUNCE): this path
        runs the plain INSERT with no bounce statement in front of it, so a
        key already held would abort the caller's whole transaction rather
        than collapse, and one not yet held would open a window with no cap.
        ``debounce()`` is the verb. ``idempotency_key`` IS accepted and does what
        it does everywhere: the identified statement runs (inside the
        caller's transaction, if one is open), returns the existing job's id
        when the key is already held, and discards the row it would have
        created. Its retry loop converges at READ COMMITTED (each attempt is
        a new statement snapshot) and cannot above it.

        Raises:
            PendingKeyHeld: pending_key is held by a queued job on the
                same queue (the duplicate is refused; nothing is written)
            CrossDatabaseEnqueue: this flow has a transaction open on a
                different database (or ``using`` names a handle in one),
                which the job row cannot be part of; after_commit=False
                writes it now instead
            ValueError: after_commit=False (or a ``using`` handle in no
                transaction) while this flow has a transaction open on the
                client's own handle; a retry delay that is negative or not
                finite, or a retry_backoff below 1. If both waitfor_job and waitfor_group specified, if
                on_timeout is neither 'retry' nor 'fail', if priority is
                above this client's worker priority ceiling, if tags are
                not a flat dict of string keys to scalar values, if
                lane is longer than MAX_KEY_LENGTH, or if
                idempotency_key names an existing job of a DIFFERENT job_name

        Examples:
            # Simple job
            job_id = await client.enqueue('myapp.jobs.SendEmail', to='user@example.com')

            # Deferred job (run in 1 hour): measured from the DATABASE's
            # clock, the one every claim judges run_at on
            job_id = await client.enqueue(
                'myapp.jobs.Report',
                run_in_seconds=3600,
                report_type='daily'
            )

            # At an instant the caller chose (an AWARE datetime: a naive one
            # is refused, because it names no instant), written as given
            job_id = await client.enqueue(
                'myapp.jobs.Report',
                run_at=datetime(2027, 1, 1, 9, 0, tzinfo=UTC),
                report_type='yearly'
            )

            # High priority job (lower number = claimed first)
            job_id = await client.enqueue(
                'myapp.jobs.UrgentTask',
                priority=1,
                task_id=123
            )

            # Job requiring specific worker capability
            job_id = await client.enqueue(
                'myapp.jobs.GPUTask',
                capability='gpu',
                model='resnet50'
            )

            # Idempotent job (safe to retry)
            job_id = await client.enqueue(
                'myapp.jobs.ProcessPayment',
                pending_key=f'payment:{payment_id}',
                payment_id=payment_id
            )

            # At-most-once work: every call returns the SAME job id for as
            # long as retention keeps the row, whatever state it is in
            job_id = await client.enqueue(
                'myapp.jobs.ShipOrder',
                idempotency_key=f'order:{order_id}:ship',
                order_id=order_id
            )

            # Pipeline with result passing
            job1 = await client.enqueue('FetchData', url='...', save_result=True)
            job2 = await client.enqueue('ProcessData', waitfor_job=job1, use_result_from=job1)

            # Job with timeout and exponential backoff
            job_id = await client.enqueue(
                'ApiCall',
                timeout_seconds=30,
                retry_strategy='exponential',
                max_attempts=15,
                on_timeout='retry'
            )
        """
        with self._schema_installed():
            return await self._enqueue_plain(
                job_name,
                queue=queue,
                priority=priority,
                run_at=run_at,
                run_in_seconds=run_in_seconds,
                capability=capability,
                uid=uid,
                run_group=run_group,
                waitfor_job=waitfor_job,
                waitfor_group=waitfor_group,
                pending_key=pending_key,
                idempotency_key=idempotency_key,
                lane=lane,
                owner=owner,
                app_version=self._app_version(app_version),
                admin_data=admin_data,
                tags=tags,
                tenant=tenant,
                save_result=save_result,
                use_result_from=use_result_from,
                retry_strategy=retry_strategy,
                max_attempts=max_attempts,
                retry_delay_seconds=retry_delay_seconds,
                max_retry_delay_seconds=max_retry_delay_seconds,
                retry_backoff=retry_backoff,
                timeout_seconds=timeout_seconds,
                on_timeout=on_timeout,
                priority_ceiling=(
                    self.priority_ceiling
                    if priority_ceiling is None
                    else priority_ceiling
                ),
                after_commit=after_commit,
                using=using,
                **kwargs,
            )

    def _app_version(self, override: str | None) -> str | None:
        """The version to stamp on one enqueue: the call's, else this client's.

        The same precedence rule as `priority_ceiling`, and it exists as a method
        because every enqueue path has to apply it identically -- a path that
        forgot would silently write UNPINNED work from a client whose whole
        purpose is pinning, and nothing downstream could tell that apart from
        a deliberate choice.
        """
        return self.app_version if override is None else override

    async def enqueue_identified(
        self, job_name: str, *, idempotency_key: str, **options: Any
    ) -> tuple[int, bool]:
        """Enqueue at-most-once work and say whether THIS call created it.

        Same job, same keyword arguments and same outcome as
        ``enqueue(..., idempotency_key=...)`` — the only difference is the
        return shape: ``(job_id, created)``, where ``created`` is False when
        the id belongs to a job that already existed. Plain enqueue stays a
        bare int because most callers do not care which of the two happened;
        this exists for the ones that genuinely cannot tell otherwise, since
        the id alone never says (both calls return the same one).

        `created` is a fact about this call, not about the job: exactly one
        of two racing callers gets True, and the other's False is the
        truthful answer even though its INSERT and the winner's were in
        flight at the same time.

        Example:
            job_id, created = await client.enqueue_identified(
                'myapp.jobs.ShipOrder',
                idempotency_key=f'order:{order_id}:ship',
                order_id=order_id,
            )
            if not created:
                log.info("shipment %s was already under way as job %s",
                         order_id, job_id)
            result = await client.wait_for_result(job_id)
        """
        # enqueue()'s ceiling and version rules, applied here too: this
        # client's declared worker ceiling and code version unless the call
        # overrides either for itself.
        ceiling = options.pop("priority_ceiling", None)
        options["priority_ceiling"] = (
            self.priority_ceiling if ceiling is None else ceiling
        )
        options["app_version"] = self._app_version(options.pop("app_version", None))
        with self._schema_installed():
            return await self._enqueue_row(
                job_name, idempotency_key=idempotency_key, **options
            )

    async def debounce(
        self,
        job_name: str,
        *,
        key: str,
        period_seconds: float,
        cap_seconds: float | None = None,
        **options: Any,
    ) -> tuple[int, bool]:
        """Collapse a burst of equivalent enqueues onto ONE job that runs
        once the burst stops.

        The first call with a quiet ``key`` enqueues an ordinary job parked
        ``period_seconds`` seconds in the future — a queued row with a future
        ``run_at``, which is the same durable-sleep the claim path already
        implements, so nothing about claiming changes. Every call after it
        while that row is still queued BOUNCES it: ``run_at`` moves to now
        + ``period_seconds`` and the row's kwargs are REPLACED with this call's.
        Every "now" here is the DATABASE's clock, the one a claim judges
        ``run_at`` on: the period and the cap are measured by the
        statements, never read from this host's clock.

        Returns ``(job_id, created)`` — the same shape as
        enqueue_identified(), and ``created`` means the same thing: this call
        wrote the row, rather than joining the window somebody else opened.

        LAST WRITER WINS, and that is the feature. The collapsed job runs
        with the freshest arguments, which is right for "re-index document
        7", "recompute cart 991's totals", "the config changed, reload" — and
        wrong for anything whose arguments must be the ones first submitted.
        That work wants ``pending_key``.

        ``period_seconds`` RESTATES the wait rather than extending it: it is the
        caller's current quiet window, so a bounce that asks for a shorter
        period pulls the job in. Callers in a fleet that disagree about the
        period therefore each get their own answer for as long as they keep
        bouncing, and the last one to bounce decides when it fires.

        ``cap_seconds`` bounds the collapse. Without it, a key bounced faster than
        its own period is deferred forever — a legitimate choice for work
        that is worthless until the burst really stops, and a starvation bug
        otherwise. With it, ``run_at`` never moves past the FIRST call's
        now + ``cap_seconds``: the ceiling is written to the row, so bounces from
        other processes respect it even though they never saw the cap. The
        first caller sets it; later ones passing a different ``cap_seconds`` do not
        change the window they joined.

        THE KEY IS RELEASED AT THE CLAIM, not at the enqueue. A worker taking
        the job frees the key, so a burst arriving while it runs opens a new
        window and the two rows coexist. A duplicate arriving after
        ``run_at`` has passed but before any worker claimed the row still
        collapses onto it: the work has not started.

        Accepts the rest of enqueue()'s options and the job's kwargs.
        ``idempotency_key``, ``pending_key`` and ``waitfor_job``/
        ``waitfor_group`` are refused — the first two promise something else
        about a duplicate, and a 'waiting' row does not hold the key.

        Example:
            # one re-index per document, fired 5s after the edits stop, and
            # never more than 30s after the first one
            job_id, created = await client.debounce(
                "myapp.jobs.ReindexDocument",
                key=f"reindex:{doc_id}",
                period_seconds=5.0,
                cap_seconds=30.0,
                doc_id=doc_id,
                revision=revision,   # the LAST revision is the one indexed
            )
        """
        if period_seconds <= 0:
            raise ValueError(
                f"period_seconds must be a positive number of seconds, got {period_seconds!r}: "
                f"a debounce with no quiet window collapses nothing"
            )
        if cap_seconds is not None and cap_seconds <= 0:
            raise ValueError(
                f"cap_seconds must be a positive number of seconds, got {cap_seconds!r}: "
                f"pass None for a collapse window with no ceiling"
            )

        # enqueue()'s ceiling and version rules, applied here too (see
        # enqueue_identified). A collapsed burst is one job like any other, and
        # it carries the pin the client declared; the bounce never rewrites it,
        # because the version belongs to the row the window opened, not to
        # whichever call bounced it last.
        ceiling = options.pop("priority_ceiling", None)
        options["priority_ceiling"] = (
            self.priority_ceiling if ceiling is None else ceiling
        )
        options["app_version"] = self._app_version(options.pop("app_version", None))

        # ONE clock for both halves, and it is the DATABASE's. The bounce
        # compares its new run_at against a debounce_deadline_at some earlier
        # call wrote, and a claim compares that run_at against its now() -- so
        # the period and the cap are written as deferrals the statements
        # measure from the database's clock (ENQUEUE_DEBOUNCED_SQL,
        # DEBOUNCE_BOUNCE_SQL), never as instants read here.
        #
        # A cap below the period is not an error: the ceiling is what the
        # caller asked to be bounded by, so the very first parking already
        # honours it rather than overshooting once and then clamping.
        fires_in = (
            period_seconds if cap_seconds is None else min(period_seconds, cap_seconds)
        )
        args = JobClient.build_enqueue_row(
            job_name,
            run_in_seconds=fires_in,
            debounce_key=key,
            debounce_cap_seconds=cap_seconds,
            **options,
        )
        writer = self._enqueue_db()
        with self._schema_installed():
            return await JobClient._debounce_on(writer, args, job_name, key)

    @staticmethod
    async def _debounce_on(
        writer: Database,
        args: list[Any],
        job_name: str,
        key: str,
    ) -> tuple[int, bool]:
        """Bounce the row holding ``key``, or open the window ourselves.

        The loop is here for the reason _enqueue_identity's is, and it is the
        same reason: ENQUEUE_DEBOUNCED_SQL is a speculative insert, and a
        speculative insert that WAITED for the conflicting transaction
        answers with no row at all — the winner committed after this
        statement's snapshot was taken. Re-asking takes a fresh snapshot, and
        on the next pass the bounce finds the row that was invisible. Both
        loops therefore converge only under READ COMMITTED; the budget is a
        backstop against an unbroken stream of writers, not a wait.

        Two statements rather than one because the common case is the bounce
        and it costs one round trip. The gap between them is exactly the race
        the loop exists for, and it is not a new one: it is the same window
        the insert would have to survive anyway.
        """
        insert_params = _tagged_params(args)
        for attempt in range(_SPECULATIVE_ATTEMPTS):
            held = await writer.query_one(
                DEBOUNCE_BOUNCE_SQL,
                key,
                args[_ROW_RUN_AT_DEFERRAL],
                args[_ROW_KWARGS],
                job_name,
            )
            if held is not None:
                if held["fires_at"] is not None:
                    return held["id"], False
                # The row holding the key is real but was not bounced. Either
                # it is somebody else's job class -- a caller error, and the
                # only one this verb can detect -- or a worker claimed it out
                # from under the UPDATE, which is not an error at all: the key
                # is free now, so fall through and open the next window.
                if held["job_name"] != job_name:
                    raise ValueError(
                        f"debounce key {key!r} already names job "
                        f"{held['id']}, which is a {held['job_name']} — not "
                        f"the requested {job_name}. A debounce key names one "
                        f"burst of one kind of work, and bouncing this row "
                        f"would leave it running the other class's arguments."
                    )

            created = await writer.query_one(ENQUEUE_DEBOUNCED_SQL, *insert_params)
            if created is not None:
                return created["id"], True
            await asyncio.sleep(_SPECULATIVE_BACKOFF * (attempt + 1))

        raise SpeculativeEnqueueExhausted(
            "debounce_key",
            key,
            _SPECULATIVE_ATTEMPTS,
            f"debounce key {key!r} was claimed by another transaction after "
            f"each of {_SPECULATIVE_ATTEMPTS} attempts' snapshots, so this "
            f"call could neither bounce the collapse window nor open one. "
            f"Nothing was written. Either an unbroken stream of writers is "
            f"opening and claiming this one window, or this call is running "
            f"at REPEATABLE READ or higher, where a retry reuses the "
            f"transaction's snapshot and can never see the row.",
        )

    async def enqueue_handle(self, job_name: str, **options: Any) -> JobHandle:
        """Enqueue a job (same keyword arguments as enqueue()) and return a
        JobHandle instead of a bare id.

        Example:
            handle = await client.enqueue_handle('myapp.jobs.Report', day='mon')
            result = await handle.wait(timeout=60)
        """
        job_id = await self.enqueue(job_name, **options)
        return JobHandle(id=job_id, client=self)

    async def run(
        self, job_name: str, timeout: float | None = None, **options: Any
    ) -> Any:
        """Enqueue a job and wait for its result — request/response in one
        call. Same keyword arguments as enqueue(); raises exactly what
        wait_for_result() raises (JobFailedError, JobCancelledError,
        TimeoutError).

        ``timeout`` is how long THIS CALL waits, not the job's execution
        deadline -- for that, pass ``timeout_seconds`` (an enqueue option) in
        ``options``. They are different clocks: the wait can give up while the
        job runs on. When the wait DOES give up (TimeoutError), the job is
        best-effort cancelled before the error propagates, so an abandoned
        request/response call does not leave work running unattended.

        Example:
            # give up waiting after 60s; the job itself may run up to 120s
            report = await client.run(
                'myapp.jobs.Report', day='mon', timeout=60, timeout_seconds=120
            )
        """
        job_id = await self.enqueue(job_name, **options)
        try:
            return await self.wait_for_result(job_id, timeout=timeout)
        except TimeoutError, asyncio.CancelledError:
            # The caller has stopped waiting; do not orphan the job. This
            # catches BOTH give-up paths: our own timeout, and the ordinary
            # async abandonments -- asyncio.timeout()/wait_for around this
            # call, or the whole task cancelled on client disconnect -- which
            # arrive as CancelledError. The cancel RPC is shielded so the
            # in-flight cancellation cannot kill the cleanup it triggered,
            # and BOUNDED by _RUN_CANCEL_TIMEOUT so the cleanup cannot
            # outlive the failure it is tidying up after.
            #
            # BaseException, not Exception: a second cancellation arriving
            # while this handler runs raises CancelledError, which
            # suppress(Exception) let through -- replacing the caller's
            # TimeoutError with a CancelledError they were never told to
            # expect, and losing the cleanup as well. Everything the cleanup
            # can raise (including its own timeout, which cancels the shield's
            # waiter and leaves the shielded cancel running) is swallowed
            # here, and the bare `raise` re-raises the ORIGINAL exception:
            # the caller always sees the one this method documents.
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    asyncio.shield(self.cancel_job(job_id)),
                    timeout=_RUN_CANCEL_TIMEOUT,
                )
            raise

    async def start_machine(
        self, machine: type[Any] | str, **options: Any
    ) -> MachineHandle:
        """Start a durable state machine and return a handle to drive it.

        `machine` is the class itself when the caller can import it — which is
        the better way round, because the handle can then check events against
        the declaration before sending them. A dotted string works too, for a
        caller that only knows the name.

        Machines default to their own queue for the reason in
        `hyperdjango.jobs.statemachine`: they park on `recv()` waiting for events, and
        a worker parked on a machine is a worker not running ordinary jobs.
        Pass `queue=` to override.

        Example:
            from myapp.orders import Order

            order = await client.start_machine(Order, kwargs={'customer': 42})
            await order.send('paid', amount=100)
            await order.wait_for_state('shipped', timeout=300)
        """
        if isinstance(machine, str):
            job_name, declaration = machine, None
        else:
            job_name = job_registry.name_of(machine)
            declaration = machine
        options.setdefault("queue", DEFAULT_MACHINE_QUEUE)
        job_id = await self.enqueue(job_name, **options)
        return MachineHandle(id=job_id, client=self, machine=declaration)

    def machine(self, job_id: int, machine: type[Any] | None = None) -> MachineHandle:
        """A handle for a machine that is already running.

        Cheap and synchronous: a handle is an id, a client and an optional
        declaration. Nothing is read until a method is called.
        """
        return MachineHandle(id=job_id, client=self, machine=machine)

    async def _enqueue_plain(self, job_name: str, **options: Any) -> int:
        """One row through ``_enqueue_row``, refusing ``debounce_key``.

        The write behind ``enqueue()`` and the pipelines: the plain INSERT
        with no bounce statement in front of it, so a debounce key is refused
        here (see _NO_OUTBOX_DEBOUNCE) rather than inserted as a window with
        no cap, or a collision that aborts the caller's transaction.
        """
        if options.get("debounce_key") is not None:
            raise ValueError(_NO_OUTBOX_DEBOUNCE)
        job_id, _ = await self._enqueue_row(job_name, **options)
        return job_id

    async def _enqueue_row(
        self,
        job_name: str,
        *,
        after_commit: bool = True,
        using: Database | None = None,
        **options: Any,
    ) -> tuple[int, bool]:
        """THE single-row write behind every enqueue path, and the one place
        that knows an identified enqueue is a different statement.

        Returns ``(job_id, created)``. Without an idempotency_key `created` is
        always True — an ordinary enqueue writes a row or raises — and every
        caller but enqueue_identified() throws it away.

        Written through ``_enqueue_db(after_commit=, using=)``: inside the
        caller's transaction on this client's database it is part of that
        transaction, unless the caller asked for the row now.

        The unidentified, untagged path is left EXACTLY as it was, a bare
        INSERT ... RETURNING id, because it is the hot one: identity costs a
        CTE, a conflict-inferring index probe and a second branch, and no job
        that does not ask for identity should pay any of it -- nor, for its
        tag rows' CTE, a job that carries no tags (enqueue_statement).
        """
        writer = self._enqueue_db(after_commit=after_commit, using=using)
        idempotency_key = options.get("idempotency_key")
        args = JobClient.build_enqueue_row(job_name, **options)
        if args[_ROW_OWNER] is not None:
            # build_enqueue_row refused an owner beside an idempotency_key, so
            # this row always inserts or is refused by name.
            with _pending_key_free(
                options.get("pending_key"), options.get("queue", "default")
            ):
                (job_id,) = await self._insert_owned_rows(writer, [args])
            return job_id, True
        if idempotency_key is None:
            sql, params = enqueue_statement(args)
            with _pending_key_free(
                options.get("pending_key"), options.get("queue", "default")
            ):
                job_id: int = await writer.query_val(sql, *params)
            return job_id, True
        return await JobClient._enqueue_identity(
            writer, args, job_name, idempotency_key
        )

    @staticmethod
    async def _enqueue_identity(
        writer: Database,
        args: list[Any],
        job_name: str,
        idempotency_key: str,
    ) -> tuple[int, bool]:
        """Claim ``idempotency_key`` for this row, or return the job that holds it.

        The loop is the whole reason this is a method and not a fetchrow.
        ENQUEUE_IDENTIFIED_SQL answers in one statement EXCEPT when it loses
        a race it had to wait out: it blocks on the conflicting transaction,
        that transaction commits, and the row is then newer than this
        statement's snapshot -- so it returns nothing at all rather than a
        wrong answer. Each attempt is a new statement and therefore a new
        snapshot (READ COMMITTED, the default and what every jobs
        connection runs at), which is why the retry sees what the first
        attempt could not.

        A caller running at REPEATABLE READ would loop without converging,
        because the snapshot is the transaction's rather than the
        statement's. That is the same isolation level at which a plain
        enqueue's UniqueViolationError could not be retried either, and the
        bounded budget turns it into an error rather than a hang.

        THE CLASS CHECK IS AFTER THE RACE, not before it: it reads the
        job_name the winning row actually has, so two callers disagreeing
        about what an identity means are BOTH told, whichever of them
        inserted. Checking a row read beforehand would let the loser insert
        against a row that no longer says what it read.
        """
        insert_params = _tagged_params(args)
        for attempt in range(_SPECULATIVE_ATTEMPTS):
            row = await writer.query_one(ENQUEUE_IDENTIFIED_SQL, *insert_params)
            if row is not None:
                held: str = row["job_name"]
                if held != job_name:
                    raise ValueError(
                        f"idempotency_key {idempotency_key!r} already names job "
                        f"{row['id']}, which is a {held} — not the requested "
                        f"{job_name}. An identity names ONE piece of work, so "
                        f"this is either the wrong key for this job or the "
                        f"wrong job for this key; the platform will not "
                        f"silently hand back a job of the other class."
                    )
                return row["id"], row["created"]
            await asyncio.sleep(_SPECULATIVE_BACKOFF * (attempt + 1))
        raise SpeculativeEnqueueExhausted(
            "idempotency_key",
            idempotency_key,
            _SPECULATIVE_ATTEMPTS,
            f"idempotency_key {idempotency_key!r} was claimed by another "
            f"transaction after each of {_SPECULATIVE_ATTEMPTS} attempts' "
            f"snapshots, so this call can neither create the job nor name the "
            f"one that holds it. Nothing was written. Either an unbroken "
            f"stream of writers is claiming this one identity, or this "
            f"enqueue is running at REPEATABLE READ or higher, where a retry "
            f"reuses the transaction's snapshot and can never see the row.",
        )

    @staticmethod
    def build_enqueue_row(
        job_name: str,
        *,
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        run_at: datetime | None = None,
        run_in_seconds: float | None = None,
        capability: str | None = None,
        uid: int | None = None,
        run_group: int | None = None,
        waitfor_job: int | None = None,
        waitfor_group: int | None = None,
        pending_key: str | None = None,
        idempotency_key: str | None = None,
        debounce_key: str | None = None,
        debounce_cap_seconds: float | None = None,
        lane: str | None = None,
        owner: str | None = None,
        app_version: str | None = None,
        admin_data: dict[str, Any] | None = None,
        tags: dict[str, Any] | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        save_result: bool = True,
        use_result_from: int | None = None,
        retry_strategy: str | None = None,
        max_attempts: int | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        timeout_seconds: float | None = None,
        on_timeout: str = "retry",
        priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
        job_kwargs: dict[str, Any] | None = None,
        schedule_id: int | None = None,
        scheduled_at: datetime | None = None,
        interval_start: datetime | None = None,
        dag_id: int | None = None,
        dag_node: str | None = None,
        **kwargs: Any,
    ) -> list[Any]:
        """Validate enqueue options and build the parameter row for
        ENQUEUE_SQL — the single construction path shared by enqueue(),
        enqueue_batch(), the pipelines, the DAG and the scheduler.

        The row is ENQUEUE_SQL's parameters followed by the job's validated
        tags (``_ROW_TAGS``), which every statement writes as jorb_tag rows
        of its own: run a plain enqueue of it with
        ``sql, params = enqueue_statement(row)``.

        The job's payload arrives one of two ways: as the leftover **kwargs
        (enqueue()'s historical shared namespace), or explicitly as
        ``job_kwargs`` — which keeps payload and options in separate
        namespaces, so a payload key named like an option is delivered
        instead of colliding. When ``job_kwargs`` is given, leftover
        **kwargs can only be misspelled options and are refused by name.

        ``priority_ceiling`` is the fleet's worker ceiling; enqueue() passes the
        client's, and a caller with no client (the scheduler) gets the
        platform default. See validate_priority.

        ``app_version`` is taken as given: this is a static method, so the
        client's declared version has already been resolved by whichever
        enqueue path called it (see JobClient._app_version). A caller reaching
        this directly -- the scheduler does -- therefore enqueues UNPINNED work
        unless it names a version itself, which is what schedules want."""
        if job_kwargs is not None and kwargs:
            raise ValueError(
                f"unknown enqueue options: {sorted(kwargs)} — with a "
                f"kwargs dict provided, job arguments go in it and options "
                f"are passed by name"
            )
        if waitfor_job and waitfor_group:
            raise ValueError("Cannot specify both waitfor_job and waitfor_group")

        # The three enqueue-side keys, checked HERE rather than in debounce()
        # because this is the one construction path every writer goes
        # through: a row that reached the INSERT carrying two of them would
        # have been assembled somewhere this check is not.
        if debounce_key is not None:
            conflicting = [
                name
                for name, value in (
                    ("idempotency_key", idempotency_key),
                    ("pending_key", pending_key),
                )
                if value is not None
            ]
            if conflicting:
                raise ValueError(
                    _KEYS_CONTRADICT.format(other=" and ".join(conflicting))
                )
            if waitfor_job or waitfor_group:
                raise ValueError(_NO_DEBOUNCE_WAITFOR)
        elif debounce_cap_seconds is not None:
            raise ValueError(
                "debounce_cap_seconds without debounce_key: the cap bounds a "
                "collapse window, and there is no window without a key"
            )

        # ...and the same completeness for idempotency_key, whose exclusivity the
        # comment on _KEYS_CONTRADICT has always claimed and which nothing
        # checked. Beside the debounce arm above, not in enqueue_identified():
        # the scheduler, the batch, the outbox path and the DAG all build rows
        # through here and none of them goes through that method.
        if idempotency_key is not None:
            if pending_key is not None:
                raise ValueError(_IDENTITY_AND_DEADLINE)
            if waitfor_job or waitfor_group:
                raise ValueError(_NO_IDENTITY_WAITFOR)

        # ...and the third key's dependency arm, which is the debounce arm's
        # argument one index over: a 'waiting' row is outside
        # jorb_pending_idx too, and the wake clears the column on the way in,
        # so the window never opens at any point in the row's life.
        if pending_key is not None and (waitfor_job or waitfor_group):
            raise ValueError(_NO_DEADLINE_WAITFOR)

        # Every caller-chosen key, bounded and non-empty by ONE rule. Here
        # because here is the last place a caller exists to be told: past this
        # point the key is a row, and its cost is paid by whatever reads it --
        # a claim, an index probe -- rather than by the enqueue that wrote it.
        validate_key("pending_key", pending_key)
        validate_key("idempotency_key", idempotency_key)
        validate_key("debounce_key", debounce_key)
        validate_key("lane", lane)
        if owner is not None and not isinstance(owner, str):
            raise TypeError(
                f"owner is a key (str) naming whose work this is, got "
                f"{type(owner).__name__}: pass str(user_id) for a numeric id"
            )
        validate_key("owner", owner)
        if owner is not None and (
            idempotency_key is not None or debounce_key is not None
        ):
            raise ValueError(_NO_OWNER_SPECULATIVE)

        # Here for the same reason, and it is the ONE place every writer's
        # version pin is checked: enqueue (in or out of the caller's
        # transaction), the batch and the scheduler all build their rows
        # through this.
        app_version = validate_app_version(app_version)

        validate_priority(priority, priority_ceiling)
        timeout_seconds = check_timeout_seconds(timeout_seconds, "timeout_seconds")

        if use_result_from is not None and use_result_from <= 0:
            raise ValueError(
                f"use_result_from names a job id (a positive integer), got "
                f"{use_result_from!r}"
            )
        if on_timeout not in _ON_TIMEOUT_POLICIES:
            raise ValueError(
                f"on_timeout must be one of {sorted(_ON_TIMEOUT_POLICIES)}, "
                f"got {on_timeout!r} — the worker treats anything that is not "
                f"'retry' as 'fail', so a typo dead-letters silently"
            )

        # When the job may run, on the DATABASE's clock -- the one every claim
        # judges `run_at <= now()` on. An explicit run_at is an absolute
        # instant the caller chose and is written as given; otherwise the
        # statement writes the database's now() plus run_in_seconds (0 when
        # neither is given), so an app host whose clock is skewed from the
        # database's -- or a test that moved the platform's clock -- writes
        # neither a job the database thinks is hours away nor one it thinks
        # is long overdue (_EnqueueColumn.on_db_clock).
        if run_in_seconds is not None:
            if run_at is not None:
                raise ValueError(
                    "run_in_seconds and run_at both say when the job runs; pass one"
                )
            run_in = checked_run_in(run_in_seconds)
        else:
            run_in = None if run_at is not None else 0.0
        debounce_cap = (
            None
            if debounce_cap_seconds is None
            else checked_run_in(debounce_cap_seconds, "debounce_cap_seconds")
        )

        # Determine initial state. A DAG run's job is written 'waiting' and
        # released by its run's gate (jorb_release_dag), in the transaction
        # that writes the run.
        state = (
            "waiting"
            if waitfor_job or waitfor_group or dag_id is not None
            else "queued"
        )

        # The caller's annotations, copied so the row is never a live view of
        # a dict the caller still holds. Opaque to the platform: nothing below
        # reads or writes a key of it, because every fact the engine acts on
        # is a column of its own (see _ENQUEUE_COLUMNS).
        admin_data = dict(admin_data) if admin_data else {}

        # The tenant and the trace the job runs inside, decided at enqueue
        # and read HERE, the one path every writer takes: the worker runs the
        # job in that tenant, as a child of the span that enqueued it
        # (pj._job_context). A caller names a tenant with tenant=, the
        # platform's one spelling (tasks take the same), so `tenant` is an
        # enqueue option and never reaches a job as an argument.
        tenant = get_tenant() if tenant is InheritTenant.INHERIT else tenant
        if tenant is not None and not isinstance(tenant, TenantRef):
            raise TypeError(
                f"tenant= takes a TenantRef, None or InheritTenant.INHERIT, got "
                f"{type(tenant).__name__}"
            )
        tenant_kind, tenant_id, tenant_hierarchy, tenant_slug = TenantColumns.of(
            tenant
        ).as_params()
        trace = carried() or None

        # The caller's own labels: jorb_tag rows the enqueue statement writes
        # beside the job (the row's last element, _ROW_TAGS).
        job_tags = validate_tags(tags)

        # The retry options this enqueue names, each refused by name when it
        # is no policy: an unknown strategy (the calculator would treat it as
        # exponential, silently, forever); a delay negative, non-finite or
        # above a year (seconds as given: 0.05 is 50 ms, never rounded); a
        # backoff below 1 or above RETRY_BACKOFF_CEILING; a budget outside
        # [0, MAX_ATTEMPTS_CEILING]. One it does not name stays None and its
        # column NULL: the worker resolves it from the job class, else its
        # own default (retry_strategies.resolve_retry_columns), so a class's
        # declared budget holds whichever path enqueued it.
        retry = check_retry_policy(
            retry_delay_seconds,
            max_retry_delay_seconds,
            retry_backoff,
            retry_strategy=retry_strategy,
            max_attempts=max_attempts,
        )

        return [
            job_name,
            kwargs if job_kwargs is None else job_kwargs,  # codec converts
            queue,
            priority,
            run_at,
            capability,
            uid,
            run_group,
            waitfor_job,
            waitfor_group,
            pending_key,
            admin_data,  # Dict - custom codec handles conversion
            state,
            schedule_id,
            idempotency_key,
            debounce_key,
            # The cap is never an instant read here: its deferral, below,
            # is measured from the database's clock.
            None,
            lane,
            app_version,
            tenant_kind,
            tenant_id,
            tenant_hierarchy,
            tenant_slug,
            trace,
            # Results are saved by default; FALSE is the explicit opt-out.
            save_result,
            # Result passing is resolved by the WORKER at execution time (the
            # upstream job usually hasn't run yet when we enqueue), so only
            # which job's result to inject is recorded.
            use_result_from,
            retry.retry_strategy,
            retry.max_attempts,
            retry.retry_delay_seconds,
            retry.max_retry_delay_seconds,
            retry.retry_backoff,
            # A deadline supplied HERE (float seconds above 0), overriding the job
            # class and the worker default; None leaves the column NULL, which
            # is what lets the class and the worker decide. A job with no
            # deadline is a class whose timeout is None.
            timeout_seconds,
            # The policy is about ANY deadline, not just timeout_seconds: the
            # job class's `timeout_seconds` attribute and the worker's
            # --default-timeout-seconds are equally deadlines, and neither is visible
            # from here -- so it is always written.
            str(on_timeout),
            scheduled_at,
            # Whose pending work this is: the owner limit's key (ENQUEUE_OWNED_BATCH_SQL).
            owner,
            # The DAG run this job is part of, and its node name there (a run
            # writes its jobs with these; every other enqueue writes NULL).
            dag_id,
            dag_node,
            # A scheduled job's data interval start (the previous tick).
            interval_start,
            # The database-clock columns' deferrals (_DB_CLOCK_DEFERRALS):
            # seconds after the database's now() for run_at and for the
            # debounce cap, each used when its column has no explicit instant.
            run_in,
            debounce_cap,
            # Not a column: the tag rows' source, bound by each statement as
            # the arrays its jorb_tag insert unnests (_ROW_TAGS).
            job_tags,
        ]

    async def enqueue_batch(
        self,
        jobs: list[tuple[Any, ...]],
        priority_ceiling: int | None = None,
        *,
        after_commit: bool = True,
        using: Database | None = None,
        **options: Any,
    ) -> list[int]:
        """
        Enqueue multiple jobs in one INSERT, with the SAME option set as
        enqueue().

        ``after_commit`` and ``using`` say which transaction the rows are
        part of, exactly as for enqueue(): the flow's open one by default,
        the one open on ``using``, or none (``after_commit=False``: written
        now, kept whatever the caller's transaction does). They apply to the
        whole statement, so they are batch arguments, never per-job options.

        Every row is built by the same construction path as a single
        enqueue, so a batch job loses nothing by being batched: retry
        strategy, timeout policy, tags, pending_key, capability — all of it
        applies, so converting a loop of enqueue() calls into a batch does
        not change what the jobs mean.

        Args:
            jobs: a list of ``(job_name, kwargs)`` tuples, or
                ``(job_name, kwargs, per_job_options)`` — the third element
                is a dict of enqueue() options applying to that job only,
                layered over the shared ones. Per-job options are how a
                batch carries per-item ``pending_key``/``tags``/``uid``.
            priority_ceiling: override this client's worker priority ceiling for
                this call (default: the client's; see validate_priority)
            **options: any enqueue() option (queue, priority, run_at,
                run_group, tags, retry_strategy, timeout_seconds, ...),
                applied to every job in the batch.

        Returns:
            List of job IDs, in the order given

        Raises:
            ValueError: an invalid option — priority above the worker
                ceiling, bad tag shape, unknown on_timeout — reported
                before ANY row is written

        Example:
            # 1000 jobs, each with its own idempotency key
            job_ids = await client.enqueue_batch(
                [
                    ('myapp.jobs.ProcessItem', {'item_id': i},
                     {'pending_key': f'item:{i}'})
                    for i in range(1000)
                ],
                queue='processing',
                max_attempts=5,
            )
        """
        if not jobs:
            return []

        rows = self._build_batch_rows(jobs, priority_ceiling, **options)
        writer = self._enqueue_db(after_commit=after_commit, using=using)
        return await self._insert_batch_rows(writer, rows)

    def _build_batch_rows(
        self, jobs: list[tuple[Any, ...]], priority_ceiling: int | None, **options: Any
    ) -> list[list[Any]]:
        """Validate a batch and build one ENQUEUE_BATCH_SQL row per job.

        Split out from enqueue_batch so every multi-row writer (the batch
        itself, create_fan_out) validates and constructs identically and
        only differs in the transaction the INSERT runs in.
        """
        # These three are supplied by the batch builder itself — job_name
        # and kwargs from each tuple, priority_ceiling from the call. Naming any
        # of them again in the shared options or a per-job dict would reach
        # build_enqueue_row as a duplicate argument and raise a bare
        # "multiple values for keyword argument" TypeError from deep in the
        # call; caught here it becomes a message that says which key and where.
        reserved = {"job_name", "job_kwargs", "priority_ceiling"}
        collision = reserved & set(options)
        if collision:
            raise ValueError(
                f"enqueue_batch() shared options may not set {sorted(collision)}: "
                f"job_name and kwargs come from each job tuple, and "
                f"priority_ceiling is enqueue_batch's own argument"
            )
        if "idempotency_key" in options:
            raise ValueError(_NO_BATCH_IDENTITY)
        if "debounce_key" in options:
            raise ValueError(_NO_BATCH_DEBOUNCE)

        ceiling = (
            self.priority_ceiling if priority_ceiling is None else priority_ceiling
        )
        rows = []
        for index, item in enumerate(jobs):
            job_name, kwargs, *rest = item
            per_job = rest[0] if rest else {}
            per_job_collision = reserved & set(per_job)
            if per_job_collision:
                raise ValueError(
                    f"job {index}'s per-job options may not set "
                    f"{sorted(per_job_collision)}: job_name and kwargs are the "
                    f"tuple's first two elements, and priority_ceiling is a "
                    f"batch-level argument"
                )
            if "idempotency_key" in per_job:
                raise ValueError(f"job {index}: {_NO_BATCH_IDENTITY}")
            if "debounce_key" in per_job:
                raise ValueError(f"job {index}: {_NO_BATCH_DEBOUNCE}")
            layered = {**options, **per_job}
            # enqueue()'s version rule, per row: the per-job option, else the
            # shared one, else this client's declared version. Resolved here
            # rather than merged under the option dicts so that an explicit
            # `app_version=None` means the same thing it means everywhere else
            # (take the client's), not "pin nothing".
            layered["app_version"] = self._app_version(layered.get("app_version"))
            rows.append(
                JobClient.build_enqueue_row(
                    job_name,
                    priority_ceiling=ceiling,
                    job_kwargs=kwargs,
                    **layered,
                )
            )
        return rows

    async def _insert_batch_rows(
        self, writer: Database, rows: list[list[Any]]
    ) -> list[int]:
        """Write pre-built rows with ENQUEUE_BATCH_SQL through ``writer``,
        returning the ids in order.

        One array per column. The jsonb columns go as arrays of JSON text,
        each value its own document (``jsonb_param``), which the statement
        casts; a None stays SQL NULL, exactly as it would in a single-row
        enqueue. The tenant hierarchy, an array per row, goes as one array
        literal per row for the same reason. Every row's tags go as one set
        of arrays for the whole batch, each tag carrying its job's number."""
        if any(row[_ROW_OWNER] is not None for row in rows):
            with _pending_key_free(None, None):
                return await self._insert_owned_rows(writer, rows)
        columns, tags = JobClient._batch_params(rows)
        with _pending_key_free(None, None):
            inserted = await writer.query(
                ENQUEUE_BATCH_SQL, *columns, *tags.batch_params()
            )
        return [row["id"] for row in inserted]

    @staticmethod
    def _batch_params(rows: list[list[Any]]) -> tuple[list[list[Any]], TagColumns]:
        """``rows`` as the batch statements' parameters: one array per column
        (module docstring of ENQUEUE_BATCH_SQL), and the rows' tags."""
        columns: list[list[Any]] = [
            list(column)
            for column in zip(*(row[:_ROW_TAGS] for row in rows), strict=True)
        ]
        for index in _ROW_JSONB_COLUMNS:
            columns[index] = [
                None if value is None else jsonb_param(value)
                for value in columns[index]
            ]
        columns[_ROW_TENANT_HIERARCHY] = [
            _bigint_array_literal(value) for value in columns[_ROW_TENANT_HIERARCHY]
        ]
        tags = TagColumns()
        for number, row in enumerate(rows, 1):
            tags.add(number, row[_ROW_TAGS])
        return columns, tags

    async def _insert_owned_rows(
        self, writer: Database, rows: list[list[Any]]
    ) -> list[int]:
        """Write rows of which at least one names an owner, admitted against
        each queue's ``max_pending_per_owner`` (ENQUEUE_OWNED_BATCH_SQL): the
        ids in order, or :class:`OwnerLimitExceeded` for the first owner the
        rows would take past its limit, or :class:`OwnerAdmissionTimeout` for
        the first whose lock was held past ``owner_admission_timeout_seconds``,
        or :class:`OwnerAdmissionIsolation` when the transaction is above READ
        COMMITTED (where the count could not see a concurrent admission) --
        any way with nothing written, and the caller's transaction (if
        any) still usable: the admission answers a refusal, it raises none.

        One statement in or out of the caller's transaction: the admission's
        locks are the transaction's, so inside one they are held until it
        commits -- as long as the rows it admitted are invisible to anyone
        else's count."""
        columns, tags = JobClient._batch_params(rows)
        keys = [
            None
            if row[_ROW_OWNER] is None
            else owner_lock_text(row[_ROW_QUEUE], row[_ROW_OWNER])
            for row in rows
        ]
        answered = await writer.query(
            ENQUEUE_OWNED_BATCH_SQL,
            *columns,
            *tags.batch_params(),
            keys,
            self._owner_admission_ms,
        )
        refused = answered[0]["refused"] if answered else None
        if refused is not None:
            if refused[0] == "timeout":
                _, queue, owner, bound_ms = refused
                OWNER_ADMISSION_TIMEOUTS.inc_tuple((queue,))
                raise OwnerAdmissionTimeout(queue, owner, int(bound_ms))
            if refused[0] == "isolation":
                _, queue, owner, isolation = refused
                raise OwnerAdmissionIsolation(queue, owner, isolation)
            _, queue, owner, limit, pending, requested = refused
            OWNER_LIMIT_REFUSALS.inc_tuple((queue,))
            raise OwnerLimitExceeded(
                queue, owner, int(limit), int(pending), int(requested)
            )
        return [row["id"] for row in answered]

    # =========================================================================
    # Job Inspection & Management
    # =========================================================================

    async def get_job(self, job_id: int) -> JobView | None:
        """
        One job (:class:`~hyperdjango.jobs.views.JobView`: every column, its
        tags) -- the shape every surface reads a job as -- or None.

        Args:
            job_id: Job ID

        Example:
            job = await client.get_job(12345)
            if job:
                print(f"Job {job.id} is {job.state}")
        """
        row = await self.db.query_one(f"{SELECT_JOBS_WITH_TAGS} WHERE id = $1", job_id)
        return None if row is None else JobView.from_record(row)

    async def get_job_by_identity(self, idempotency_key: str) -> JobView | None:
        """The job holding ``idempotency_key``, or None if nothing holds it.

        The same view get_job() returns, found by the caller's own name for
        the work instead of by an id it would have had to keep. There is at
        most one, in any state, because jorb_idempotency_idx says so.

        None is the honest answer to two different questions and does not
        distinguish them: this identity was never enqueued, or its job was
        enqueued, finished, and has since been reaped by retention. Both mean
        the same thing for what happens next — enqueueing it now creates a
        new job — which is exactly the horizon the key is bounded by.

        Example:
            job = await client.get_job_by_identity(f"order:{order_id}:ship")
            print("not shipped yet" if job is None else f"shipment {job.state}")
        """
        row = await self.db.query_one(
            f"{SELECT_JOBS_WITH_TAGS} WHERE idempotency_key = $1", idempotency_key
        )
        return None if row is None else JobView.from_record(row)

    async def cancel_job(
        self, job_id: int, *, actor: Actor | None = None, reason: str | None = None
    ) -> CancelOutcome:
        """
        Cancel a job wherever it is in its lifecycle.

        Queued/waiting jobs are cancelled immediately. Claimed/running jobs
        get a cancellation request delivered to their worker, which cancels
        the task at its next await point.

        The operator verb (``operating.cancel_job``), the one the admin API,
        the CLI and the live feed run: it answers the same outcome and
        refuses by the same names. ``actor`` names who asked (an
        ``audit.Actor``, e.g. ``audit.actor_of(request)`` in a handler acting
        for a signed-in account) and ``reason`` why, both recorded in the
        job's history; with neither the cancel is one statement, recorded as
        no one's.

        Args:
            job_id: Job ID
            actor: who asked, recorded in the history (None: no one)
            reason: why, recorded beside it

        Returns:
            ``CancelOutcome``: the job's state after (``cancelled``, or its
            in-flight state with ``cancel_requested`` True: delivery to the
            worker is under way).

        Raises:
            JobNotFound: no such job.
            OperatingRefused: the job already has its outcome.

        Example:
            outcome = await client.cancel_job(12345)
            print(f"Cancel: {outcome.state}")
        """
        return await operating.cancel_job(self.db, job_id, actor=actor, reason=reason)

    #: cancel_and_wait's default wait when the caller passes none. Finite on
    #: purpose: cancellation lands at the worker's next await point, and a job
    #: that never reaches one (a tight synchronous loop) would hang an
    #: unbounded wait forever. The call returns the current state instead.
    _CANCEL_WAIT_TIMEOUT = 30.0

    async def cancel_and_wait(
        self, job_id: int, timeout: float | None = None
    ) -> str | None:
        """Cancel a job and wait until the cancellation has actually LANDED.

        'cancel_requested' is a promise, not an outcome: the running worker
        cancels at its next await point, and a synchronous task may outrun
        the request entirely and finish. This waits for the terminal state
        and returns it ('cancelled', or 'finished'/'dead_lettered' when the job
        beat the cancel), or None when there was nothing to cancel.

        Args:
            job_id: the job to cancel.
            timeout: how long to wait for the cancellation to land. None uses
                a finite default (``_CANCEL_WAIT_TIMEOUT``), NOT an unbounded
                wait: a worker in a tight synchronous loop never reaches an
                await point, and waiting forever for it would hang the caller.

        Returns:
            A STATE string, not the ``CancelOutcome`` cancel_job() answers:
            the job's terminal state, or -- if the wait elapses before the
            cancel lands -- its current NON-terminal state ('running',
            'claimed'), which tells the caller the request is still in
            flight. None only when there was nothing to cancel (no such job,
            or one that already had its outcome) or the job has since been
            deleted. Never raises TimeoutError: a timeout is reported as the
            still-live state, not as an exception.
        """
        try:
            outcome = await self.cancel_job(job_id)
        except JobNotFound, OperatingRefused:
            return None
        if outcome.state is db.JobState.CANCELLED:
            return db.JobState.CANCELLED.value
        wait = self._CANCEL_WAIT_TIMEOUT if timeout is None else timeout
        with contextlib.suppress(JobError, TimeoutError):
            await self.wait_for_result(job_id, timeout=wait)
        info = await self.get_job(job_id)
        return info.state if info else None

    async def rerun_job(
        self,
        job_id: int,
        *,
        fresh: bool = True,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> RequeueOutcome:
        """
        RE-RUN a terminal job — including one that already FINISHED, whose
        side effects it will repeat. Asked for by name, never implied:
        `retry_job` is the verb that refuses finished jobs.

        By default the run is fresh (DXE checkpoints AND durable streams
        wiped, re-executes from step 1 and streams from seq 0). Pass
        fresh=False to RESUME an interrupted durable job from its recorded
        checkpoints instead, keeping the stream it had already written.

        The operator verb (``operating.rerun_job``); ``actor`` and ``reason``
        as for :meth:`cancel_job`.

        Returns:
            ``RequeueOutcome``: the state the job was requeued into and which
            mode ran (``fresh``).

        Raises:
            JobNotFound: no such job.
            OperatingRefused: the job is not in a terminal state.
        """
        return await operating.rerun_job(
            self.db, job_id, fresh=fresh, actor=actor, reason=reason
        )

    async def retry_job(
        self, job_id: int, *, actor: Actor | None = None, reason: str | None = None
    ) -> RequeueOutcome:
        """
        Retry a job that did not succeed (dead_lettered or cancelled).

        A job that already FINISHED is deliberately not retriable — re-running
        successful work repeats its side effects (see rerun_job, the
        verb for that).

        The job keeps its id (retries reuse the same row; per-attempt
        history lives in jorb_history). The operator verb
        (``operating.retry_job``); ``actor`` and ``reason`` as for
        :meth:`cancel_job`.

        Args:
            job_id: Job ID to retry

        Returns:
            ``RequeueOutcome``: the state the job was requeued into.

        Raises:
            JobNotFound: no such job.
            OperatingRefused: the job is not dead-lettered or cancelled.

        Example:
            outcome = await client.retry_job(12345)
            print(f"Job requeued: {outcome.state}")
        """
        return await operating.retry_job(self.db, job_id, actor=actor, reason=reason)

    async def fork_job(
        self,
        job_id: int,
        *,
        from_step: int = 1,
        queue: str | None = None,
        priority: int | None = None,
        kwargs_override: dict[str, JSONValue] | None = None,
        app_version: str | None = None,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ForkOutcome:
        """
        FORK a job into a NEW one that starts at `from_step`.

        The third verb, and the only one that does not reuse the row.
        `retry_job` and `rerun_job` requeue the SAME job — same id, same
        history, same identity. A fork inserts a second row that re-executes
        the source's work from step `from_step`, with steps 1..from_step-1
        copied in as its own checkpoints so they fast-forward rather than
        run again, and leaves the source completely alone (any state,
        including running).

        `from_step` is 1-based and names the step the fork EXECUTES first:
        1 (the default) copies nothing and re-runs everything under a new
        id; 4 copies steps 1-3.

        The fork inherits job_name, kwargs (or `kwargs_override`), queue and
        priority (or the overrides), capability, the result, retry and
        timeout policy, the caller's admin_data, the trace, and everything
        that says WHOSE work it is: the tenant, uid, tags and lane,
        so a tenant's fork is still that tenant's job and still counts
        against that tenant's lane. It does NOT inherit
        identity or structure: pending_key, idempotency_key, debounce_key,
        schedule_id, dag_id, run_group and the
        waitfor edges are all left unset, because two live rows sharing an
        idempotency key (or a DAG slot) would make that key mean nothing —
        and an idempotency_key most of all, since ITS whole promise is that the
        row holding it is the only one.

        Streams, events and mailbox messages are NOT copied — they are the
        SOURCE's output. A fast-forwarded `stream_write` checkpoint therefore
        appends nothing to the fork's stream: the fork's stream holds only
        what the steps it really ran produced (docs/DXE.md).

        Args:
            job_id: the job to fork FROM
            from_step: 1-based step the fork executes first (default: 1)
            queue: run the fork elsewhere (default: the source's queue)
            priority: run the fork at another priority (default: the source's)
            kwargs_override: replace the arguments wholesale (default: the
                source's kwargs)
            app_version: pin the FORK to a code version (default: None —
                unpinned, whatever the source was). The source's pin is
                deliberately not inherited and neither is this client's
                declared one: a fork is usually how work is re-run under NEW
                code, so inheriting either would strand the fork on a build
                that is going away. Pass the version explicitly when the fork
                really does belong to one.

            actor, reason: who forked it and why, on the fork's ``enqueued``
                history row (``None``: an application's own call)

        Returns:
            ``ForkOutcome`` (``operating.fork_job``, the admin API's verb):
            ``job_id`` is the NEW job, beside ``source_job_id``,
            ``from_step``, ``steps_copied``, ``queue`` and ``priority``.

        Raises:
            JobNotFound: no such job.
            db.ForkRefused: `from_step` below 1, or `from_step` past the
                source's recorded step count + 1
            ValueError: `priority` above this client's worker ceiling —
                the same refusal enqueue makes, for the same reason (a job
                no worker will claim is a silent black hole)

        Example:
            fork = await client.fork_job(12345, from_step=4)
            result = await client.wait_for_result(fork.job_id)
        """
        if priority is not None:
            validate_priority(priority, self.priority_ceiling)
        # Same translation every other client verb makes: a database without
        # the schema answers `relation "jorb" does not exist`, which names
        # neither the database nor the fix.
        with self._schema_installed():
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
        kwargs_override: dict[str, JSONValue] | None = None,
        app_version: str | None = None,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ForkOutcome:
        """
        fork_job() from the first step whose checkpoint recorded an error.

        The incident shape of the verb: deploy the fix, fork the dead-lettered job
        from the step that broke, and the completed prefix is not paid for
        twice. Raises db.ForkRefused when no step recorded a failure — a job
        that dead-lettered outside its steps has no failing step to start from, and
        guessing one would fast-forward work that never ran.

        ``app_version`` pins the fork, unpinned by default -- the incident
        shape is "deploy the fix, then fork", so the fork belongs to the NEW
        build if it belongs to any (see fork_job). Answers the same
        ``ForkOutcome``.
        """
        if priority is not None:
            validate_priority(priority, self.priority_ceiling)
        with self._schema_installed():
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

    # =========================================================================
    # Waiting on jobs (LISTEN/NOTIFY with polling fallback)
    # =========================================================================

    # While LISTENing, a poll every 2s covers what a notification cannot: the
    # moment between subscribing and the process's listener having LISTENed
    # on the wire (it settles asynchronously), and any lost notification.
    _LISTEN_POLL_INTERVAL = 2.0
    # A wait with no notification channel (a group) polls faster.
    _PURE_POLL_INTERVAL = 0.5

    @property
    def listening(self) -> bool:
        """True when this client's waits ride LISTEN/NOTIFY: every open
        client does (through the process's listener, ``hyperdjango.listen``).
        A closed client opens no subscriptions, and polls."""
        return not self._closed

    async def wait_for_group(self, run_group: int, timeout: float | None = None) -> int:
        """Wait until EVERY job in `run_group` has finished; returns the
        member count. Raises JobError naming the failed members if any
        member dead-lettered or was cancelled (the group can then never finish),
        LookupError for a group with no members, TimeoutError on timeout.

        This is the client-side await for create_fan_out(): before it, a
        fan-out could only be waited on by chaining another job with
        waitfor_group. Polls at the fallback interval (group completion has
        no NOTIFY channel; membership is N jobs and demand-latching all of
        them would write N rows).
        """

        async def check() -> Any:
            row = await self.db.query_one(
                """SELECT count(*) AS members,
                          count(*) FILTER (WHERE state = 'finished') AS done,
                          array_agg(id) FILTER (
                              WHERE state IN ('dead_lettered', 'cancelled')
                          ) AS failed
                   FROM jorb WHERE run_group = $1""",
                run_group,
            )
            if not row["members"]:
                raise LookupError(
                    f"run_group {run_group} has no jobs, so it can never finish"
                )
            if row["failed"]:
                raise JobError(
                    f"run_group {run_group} cannot finish: jobs "
                    f"{sorted(row['failed'])} dead-lettered or were cancelled"
                )
            if row["done"] == row["members"]:
                return int(row["members"])
            return _PENDING

        # a group has no per-job NOTIFY channel and run_group is not a job
        # id: pure-poll, do not latch awaited on an unrelated row
        members: int = await self._poll_until(
            None,
            run_group,
            check,
            timeout,
            f"run_group {run_group} to finish",
            job_id=run_group,
        )
        return members

    def _ensure_listener(self) -> bool:
        """Subscribe this client's three wait channels, delivered on the
        running loop. True when the waits can ride them; False for a closed
        client, which must never open new subscriptions.

        One subscription per channel per client, opened on the first wait
        and kept until close(). Synchronous on purpose: subscribing does not
        wait for the wire, so two waits starting together on one loop cannot
        interleave here and open the channels twice. A wait on a DIFFERENT
        loop moves the subscriptions there -- the waiters of the old loop
        cannot be woken from another one anyway.
        """
        if self._closed:
            return False
        loop = asyncio.get_running_loop()
        if self._listen_loop is loop:
            return True
        self._unsubscribe()
        opened: list[Subscription] = []
        try:
            for channel, handler in (
                (db.CHANNEL_DONE, self._on_jorb_done),
                (db.CHANNEL_EVENT, self._on_jorb_event),
                (db.CHANNEL_STREAM, self._on_jorb_stream),
                (db.CHANNEL_DAG_DONE, self._on_jorb_dag_done),
            ):
                opened.append(subscribe(self.db.url, channel, on_loop(loop, handler)))
        except BaseException:
            # never leave a half-subscribed client behind
            for subscription in opened:
                subscription.close()
            raise
        self._subscriptions = tuple(opened)
        self._listen_loop = loop
        return True

    def _unsubscribe(self) -> None:
        """Close the wait channels' subscriptions (idempotent)."""
        subscriptions, self._subscriptions = self._subscriptions, ()
        self._listen_loop = None
        for subscription in subscriptions:
            subscription.close()

    # The three handlers run on the listen loop (on_loop), never on the
    # listener's thread, so the waiter dicts need no lock. A payload about
    # another install, or one that is not a jobs payload, wakes nobody:
    # every wait's fallback poll still answers.

    def _on_jorb_done(self, payload: str) -> None:
        """NOTIFY 'jorb_done' payload: {"install", "id", "state"}."""
        notice = db.notice_for(self._install, payload)
        if notice is not None:
            for waiter in self._done_waiters.get(notice["id"], ()):
                waiter.set()

    def _on_jorb_dag_done(self, payload: str) -> None:
        """NOTIFY 'jorb_dag_done' payload: {"install", "id", "state"}."""
        notice = db.notice_for(self._install, payload)
        if notice is not None:
            for waiter in self._dag_waiters.get(notice["id"], ()):
                waiter.set()

    def _on_jorb_event(self, payload: str) -> None:
        """NOTIFY 'jorb_event' payload: {"install", "job_id", "key"}."""
        notice = db.notice_for(self._install, payload)
        if notice is not None:
            for waiter in self._event_waiters.get(
                (notice["job_id"], notice["key"]), ()
            ):
                waiter.set()

    def _on_jorb_stream(self, payload: str) -> None:
        """NOTIFY 'jorb_stream' payload: {"install", "job_id", "key"}."""
        notice = db.notice_for(self._install, payload)
        if notice is not None:
            for waiter in self._stream_waiters.get(
                (notice["job_id"], notice["key"]), ()
            ):
                waiter.set()

    # Registering demand for the gated notification channels. jorb_done,
    # jorb_event and jorb_stream are only emitted for a job somebody is
    # waiting on, so waiting means SAYING SO FIRST — the client half of the
    # ordering argument written out in hyperdjango/jobs/models.py JORB_NOTIFY. `AND NOT awaited`
    # makes every registration after the first a no-op at the server. The
    # latch is not a refcount: for a job that terminates it simply dies
    # with the row, and for a job that never terminates (a durable state
    # machine) compact() clears it at each turn boundary — otherwise ONE
    # wait_for_state ever would make every future publish a NOTIFY-bearing
    # commit forever. A wait that is IN FLIGHT across a compact is not
    # broken by the clearing, only degraded: its 2s fallback poll still
    # answers, and every NEW wait re-registers here first. Deliberately no
    # per-beat re-arm — a waiter that wrote to the hottest row in the
    # system every fallback interval would be the polling this design
    # exists to avoid (test_waiting_for_a_state_does_not_poll counts it).
    _REGISTER_DEMAND_SQL = (
        "UPDATE jorb SET awaited = TRUE WHERE id = $1 AND NOT awaited"
    )

    #: ...and a DAG run's: the latch jorb_dag_done is gated on, on the run's
    #: own row, written before wait_for_dag's first look for the same reason.
    _REGISTER_DAG_DEMAND_SQL = (
        "UPDATE jorb_dag SET awaited = TRUE WHERE id = $1 AND NOT awaited"
    )

    async def _register_demand(
        self,
        waiters: dict[_WaitKey, list[asyncio.Event]] | None,
        key: _WaitKey,
        job_id: int,
        demand_sql: str = _REGISTER_DEMAND_SQL,
    ) -> asyncio.Event | None:
        """Say this client is waiting, and return the Event it parks on.

        None when the wait has no notification channel (``waiters`` is None)
        or the client is closed. ONE implementation, because every waiting
        API here — the single-answer `_poll_until` and the streaming reader —
        has to register in the same order and release the same way, and two
        copies of that would drift.

        Deliberately a pair of plain methods rather than one async context
        manager: `read_stream` is an async GENERATOR, and closing one throws
        `GeneratorExit` at its `yield` — which an `async with` around that
        yield cannot unwind cleanly. A `try/finally` can.

        Demand is registered BEFORE the caller's first look at the state,
        never after: a change landing between the look and the registration
        would be one this client is neither told about nor has already seen.
        A wait with no per-job NOTIFY channel (a group wait, whose `job_id`
        is a run_group and not a job id) passes ``waiters=None``: it then
        pure-polls without writing to `jorb` and without a dead waiter Event
        nothing dispatches to.
        """
        if waiters is None or self._closed:
            return None
        if not self._install:
            self._install = await db.install_of(self.db)
        if not self._ensure_listener():
            return None
        # Demand published while the LISTEN is still in flight is answered by
        # a NOTIFY that reaches nobody, and the wait falls back to its poll.
        # One state read when the listener is already live; past the bound
        # the wait still answers, by polling.
        await until_delivering(
            self.db.url, timeout_seconds=db.LISTEN_READY_TIMEOUT_SECONDS
        )
        await self.db.execute(demand_sql, job_id)
        waiter = asyncio.Event()
        waiters.setdefault(key, []).append(waiter)
        return waiter

    def _release_demand(
        self,
        waiters: dict[_WaitKey, list[asyncio.Event]] | None,
        key: _WaitKey,
        waiter: asyncio.Event | None,
    ) -> None:
        """Drop this wait's Event, and the key with it when it was the last.

        The `jorb.awaited` latch is deliberately NOT cleared: it is not a
        refcount (see `_REGISTER_DEMAND_SQL`), and writing to the job row on
        every finished wait is the polling this design exists to avoid.
        """
        if waiters is None or waiter is None:
            return
        entries = waiters.get(key)
        if entries is not None:
            with contextlib.suppress(ValueError):
                entries.remove(waiter)
            if not entries:
                waiters.pop(key, None)

    async def _wait_beat(
        self, waiter: asyncio.Event | None, budget: float | None = None
    ) -> None:
        """Sleep until the next notification, the fallback poll, or `budget`.

        The fallback is what makes every gated channel safe to miss: a
        notification the demand race dropped costs latency, never an answer.
        A wait with nothing to be woken by polls faster instead.
        """
        interval = (
            self._LISTEN_POLL_INTERVAL
            if waiter is not None
            else self._PURE_POLL_INTERVAL
        )
        if budget is not None:
            interval = min(interval, budget)
        if waiter is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(waiter.wait(), interval)
            waiter.clear()
        else:
            await asyncio.sleep(interval)

    async def _poll_until(
        self,
        waiters: dict[_WaitKey, list[asyncio.Event]] | None,
        key: _WaitKey,
        check: Callable[[], Awaitable[Any]],
        timeout: float | None,
        what: str,
        job_id: int,
        demand_sql: str = _REGISTER_DEMAND_SQL,
    ) -> Any:
        """Run `check` until it returns something other than _PENDING.

        Between checks, wait for a NOTIFY dispatched to `waiters[key]` (with
        a 2s fallback poll), or plain-sleep when the wait has no channel
        (``waiters`` None). The check ALWAYS runs once before any waiting —
        the condition may already hold.
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        waiter = await self._register_demand(waiters, key, job_id, demand_sql)
        try:
            while True:
                value = await check()
                if value is not _PENDING:
                    return value

                remaining = None
                if deadline is not None:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"timed out after {timeout}s waiting for {what}"
                        )

                await self._wait_beat(waiter, remaining)
        finally:
            self._release_demand(waiters, key, waiter)

    async def wait_for_result(self, job_id: int, timeout: float | None = None) -> Any:
        """
        Wait until a job reaches a terminal state and return its result.

        Waits on this client's 'jorb_done' subscription, with an immediate
        state check first and a 2-second fallback poll to cover LISTEN
        races.

        Args:
            job_id: Job ID
            timeout: Max seconds to wait (default: wait forever)

        Returns:
            The finished job's result (may be None)

        Raises:
            JobFailedError: job dead-lettered (terminal: a dead letter); carries error_message
            JobCancelledError: job was cancelled
            JobSkippedError: job is a DAG node its run skipped
            JobError: job row does not exist
            TimeoutError: `timeout` elapsed before a terminal state

        Example:
            job_id = await client.enqueue('myapp.jobs.Sum', xs=[1, 2, 3])
            total = await client.wait_for_result(job_id, timeout=60)
        """

        async def check() -> Any:
            row = await self.db.query_one(
                "SELECT state, result, error_message FROM jorb WHERE id = $1",
                job_id,
            )
            if row is None:
                raise JobError(f"job {job_id} does not exist", job_id=job_id)
            state = row["state"]
            if state == "finished":
                # a stored result (@job(result_store=...)) read back from its
                # store, checked against its recorded size and SHA-256
                return await resolve_stored(self.db, row["result"])
            if state == "dead_lettered":
                raise JobFailedError(job_id, row["error_message"])
            if state == "cancelled":
                raise JobCancelledError(job_id)
            if state == "skipped":
                raise JobSkippedError(job_id)
            return _PENDING

        return await self._poll_until(
            self._done_waiters,
            job_id,
            check,
            timeout,
            f"job {job_id} to finish",
            job_id=job_id,
        )

    async def get_event(
        self, job_id: int, key: str, timeout: float | None = None
    ) -> Any:
        """
        Return the value of a job's published event, waiting until it exists.

        Jobs publish events with `await self.set_event(key, value)`; this is
        the client-side reader. Waits on this client's 'jorb_event'
        subscription with an immediate fetch first and a 2-second fallback
        poll.

        Args:
            job_id: Publishing job's ID
            key: Event key
            timeout: Max seconds to wait (default: wait forever)

        Returns:
            The event's value (JSON-decoded)

        Raises:
            TimeoutError: `timeout` elapsed before the event was published
            JobError: the job does not exist, or ended without ever
                publishing this key — in both cases nothing will ever
                publish it, so waiting (the default is forever) only delays
                the same answer

        Example:
            phase = await client.get_event(job_id, 'phase', timeout=30)
        """

        async def check() -> Any:
            # One snapshot for all three answers, so a job cannot look
            # absent or terminal while its event is still readable.
            row = await self.db.query_one(
                """SELECT EXISTS (SELECT 1 FROM jorb_event
                                   WHERE job_id = $1 AND key = $2) AS present,
                          (SELECT value FROM jorb_event
                            WHERE job_id = $1 AND key = $2) AS value,
                          (SELECT state FROM jorb WHERE id = $1) AS job_state""",
                job_id,
                key,
            )
            if row["present"]:
                return row["value"]
            job_state = row["job_state"]
            if job_state is None:
                raise JobError(
                    f"job {job_id} does not exist, so event {key!r} will "
                    f"never be published",
                    job_id=job_id,
                )
            if job_state in _TERMINAL_JOB_STATES:
                raise JobError(
                    f"job {job_id} ended in {job_state!r} without publishing "
                    f"event {key!r}",
                    job_id=job_id,
                )
            return _PENDING

        return await self._poll_until(
            self._event_waiters,
            (job_id, key),
            check,
            timeout,
            f"event {key!r} on job {job_id}",
            job_id=job_id,
        )

    async def wait_for_event(
        self,
        job_id: int,
        key: str,
        accept: Callable[[Any], bool] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Wait until a job's event exists *and* its value satisfies `accept`.

        `get_event()` answers "has this key been published yet", which is the
        right question for a key written once. It is the wrong question for one
        written repeatedly — a machine's state, a progress counter — because it
        returns on the first publish and every later caller has to loop.

        Looping outside is expensive in a way that is not obvious: each pass
        through `get_event()` re-registers demand, which is an `UPDATE` on the
        `jorb` row. A 4 Hz caller doing that is writing to the hottest table in
        the system four times a second to ask a question that a NOTIFY would
        have answered. Passing the predicate in keeps the wait inside
        `_poll_until`, where it sleeps on the notification and falls back to a
        2-second poll instead.

        Raises `JobError` if the job reaches a terminal state without ever
        satisfying `accept` — otherwise a caller waiting on a state a dead-lettered
        job will now never reach waits for its whole timeout, or forever.
        Both values are read in ONE query, so they are a consistent snapshot:
        a job cannot appear terminal alongside a stale event.
        """

        async def check() -> Any:
            row = await self.db.query_one(
                """SELECT EXISTS (SELECT 1 FROM jorb_event
                                   WHERE job_id = $1 AND key = $2) AS present,
                          (SELECT value FROM jorb_event
                            WHERE job_id = $1 AND key = $2) AS value,
                          (SELECT state FROM jorb WHERE id = $1) AS job_state""",
                job_id,
                key,
            )
            value = row["value"]
            # Row PRESENCE is what "published" means, not non-null value: a
            # job may legitimately publish None (set_event(key, None)), and
            # a waiter keyed on `value is not None` would starve on an event
            # that was published long ago.
            if row["present"] and (accept is None or accept(value)):
                return value
            job_state = row["job_state"]
            # Terminal without a match: nothing will publish this key again.
            if job_state in _TERMINAL_JOB_STATES:
                raise JobError(
                    f"job {job_id} ended in {job_state!r} without "
                    f"event {key!r} reaching an accepted value "
                    f"(last: {value!r})",
                    job_id=job_id,
                )
            # No row at all — a bad id, or retention removed the job. Nothing
            # will ever publish, so waiting the full timeout only delays the
            # same answer. The event value comes from the same snapshot, so a
            # job cannot look absent while its event is still readable.
            if job_state is None:
                raise JobError(
                    f"job {job_id} does not exist, so event {key!r} will "
                    f"never be published",
                    job_id=job_id,
                )
            return _PENDING

        return await self._poll_until(
            self._event_waiters,
            (job_id, key),
            check,
            timeout,
            f"event {key!r} on job {job_id}",
            job_id=job_id,
        )

    # Rows one read takes at a time. A reader that has fallen behind a fast
    # producer (or started at offset 0 on a long stream) drains in batches
    # rather than materialising the whole stream in one fetch — the loop
    # keeps reading while a batch comes back full, so batching costs a round
    # trip per batch and bounds memory instead of the other way round.
    _STREAM_READ_BATCH: ClassVar[int] = 1000

    #: A page of one job's stream from `offset` upward. Served as a range
    #: scan of jorb_stream's primary key (job_id, key, seq), which is why the
    #: sequence is dense: a reader resumes by NUMBER, holding no cursor and
    #: no server-side state between beats.
    _READ_STREAM_SQL = """SELECT seq, value, closed
             FROM jorb_stream
            WHERE job_id = $1 AND key = $2 AND seq >= $3
            ORDER BY seq
            LIMIT $4"""

    async def read_stream(
        self, job_id: int, key: str, *, offset: int = 0
    ) -> AsyncGenerator[Any]:
        """Yield a job's stream values in order, from `offset` upward, as they
        are written.

        Jobs append with `await self.stream_write(key, value)`; this is the
        client-side reader. It rides this client's 'jorb_stream'
        subscription with a 2-second fallback poll.

        The reader is RESUMABLE because positions are dense and 0-based:
        count what you consumed and pass it back as `offset` to pick up
        exactly where you stopped, with no cursor held anywhere.

        It stops on the first of:

        * the closing marker `stream_close(key)` wrote — end of stream,
          declared by the job;
        * the job reaching a terminal state. A cancel or a timeout ends a job
          out of band while a fenced-out execution may still believe it is
          writing, so a terminal job's stream is over whether or not it was
          closed. One final read happens after the terminal state is
          observed, so a row committed just before the end is still
          delivered.

        `offset` past the end is not an error: the reader simply waits there
        for rows that may never come, exactly as it would at position 0 of a
        stream the job has not started writing.

        Demand is registered ONCE for the whole read, not once per row —
        which is the difference between this and a loop around
        `get_stream()`: that loop would `UPDATE` the `jorb` row on every
        pass, writing to the hottest table in the system to ask a question a
        notification already answers.

        Raises `JobError` if the job does not exist (a bad id, or retention
        removed it) — nothing will ever append, so waiting only delays the
        same answer. Bound a read with `asyncio.timeout()` around the loop;
        a stream has no deadline of its own because the job's is the real one.

        Example:
            async for row in client.read_stream(job_id, 'progress'):
                print(row)
        """
        next_seq = offset
        # True once a terminal state has been observed: the loop makes ONE
        # more pass to collect anything that committed in the window, then
        # stops. Without it a row written microseconds before the terminal
        # transition would be dropped by the reader that was watching for it.
        final = False

        waiter = await self._register_demand(
            self._stream_waiters, (job_id, key), job_id
        )
        try:
            while True:
                rows = await self.db.query(
                    self._READ_STREAM_SQL,
                    job_id,
                    key,
                    next_seq,
                    self._STREAM_READ_BATCH,
                )
                for row in rows:
                    if row["closed"]:
                        return
                    next_seq = row["seq"] + 1
                    yield row["value"]

                if len(rows) == self._STREAM_READ_BATCH:
                    continue  # a full batch means there may be more, now
                if final:
                    return

                state = await self.db.query_val(
                    "SELECT state FROM jorb WHERE id = $1", job_id
                )
                if state is None:
                    raise JobError(
                        f"job {job_id} does not exist, so stream {key!r} will "
                        f"never be written",
                        job_id=job_id,
                    )
                if state in _TERMINAL_JOB_STATES:
                    final = True
                    continue

                await self._wait_beat(waiter)
        finally:
            # runs on the caller's `break` (GeneratorExit at the yield) as
            # well as on a normal end, which is what keeps a reader that
            # stopped early from leaving a waiter behind
            self._release_demand(self._stream_waiters, (job_id, key), waiter)

    async def get_stream(self, job_id: int, key: str) -> dict[str, Any]:
        """Snapshot one of a job's streams: `{"values": [...], "closed": bool}`.

        The non-streaming read, for a caller that wants what has been written
        so far and not a live feed — a report page, an assertion, a job that
        has already finished. `values` are in order from position 0, and
        `closed` says whether the job declared the stream finished.

        Values after a closing marker are not reported, so this and
        `read_stream()` agree about where a stream ends. A job that does not
        exist (or never wrote this key) is an empty, unclosed snapshot rather
        than an error: this is a query, not a wait, so there is nothing to
        wait in vain for.
        """
        rows = await self.db.query(
            "SELECT value, closed FROM jorb_stream "
            "WHERE job_id = $1 AND key = $2 ORDER BY seq",
            job_id,
            key,
        )
        values: list[Any] = []
        for row in rows:
            if row["closed"]:
                return {"values": values, "closed": True}
            values.append(row["value"])
        return {"values": values, "closed": False}

    async def get_steps(self, job_id: int) -> list[dict[str, Any]]:
        """A job's recorded DXE checkpoints, oldest first.

        Note that `compact()` discards checkpoints a job can no longer replay,
        so for a long-lived job this is the current stretch of work rather than
        its whole history. See `docs/DXE.md`.
        """
        rows = await self.db.query(
            """SELECT step_seq, name, output, error, started_at, finished_at
                 FROM jorb_step WHERE job_id = $1 ORDER BY step_seq""",
            job_id,
        )
        return [dict(row) for row in rows]

    async def send_message(
        self, dest_job_id: int, message: Any, topic: str | None = None
    ) -> int:
        """
        Send a durable message to a job's mailbox.

        Plain INSERT into jorb_mailbox: a receiving job parked on it
        (`wait_message`) is woken in this INSERT's transaction
        (jorb_mailbox_wake_parked), and one in `recv()` polls for it. External
        senders are not replayed on retry, so no checkpointing is needed on
        this side.

        Args:
            dest_job_id: Receiving job's ID
            message: JSON-serializable message payload
            topic: Optional topic the receiver filters on

        Returns:
            The mailbox row id

        Example:
            await client.send_message(job_id, {'approve': True}, topic='review')
        """
        # Any JSON value is a message, a bare string or number included, so it
        # is bound as a jsonb document. None stays SQL NULL, which the column
        # refuses: recv() answers None for "no message", so a None message
        # could never be told from its absence.
        message_id: int = await self.db.query_val(
            """
            INSERT INTO jorb_mailbox (dest_job_id, topic, message)
            VALUES ($1, $2, $3)
            RETURNING id
        """,
            dest_job_id,
            topic,
            None if message is None else jsonb_param(message),
        )
        return message_id

    # =========================================================================
    # Queue Operations
    # =========================================================================

    async def queue_depth(self, queue: str | None = None) -> int:
        """
        How many jobs are claimable RIGHT NOW.

        Counts the runnable backlog only: a job parked in the future (retry
        backoff, enqueue-at) is where it was asked to be, not waiting for a
        worker, and counting it as depth makes a healthy install look stuck.
        The same split :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL` reports as
        'queued' vs 'scheduled'.

        Args:
            queue: Queue name, or None (the default) for every queue

        Returns:
            Number of jobs claimable now

        Example:
            depth = await client.queue_depth('emails')
            print(f"Queue has {depth} jobs waiting")
        """
        depth: int = await self.db.query_val(
            """
            SELECT COUNT(*)
            FROM jorb
            WHERE ($1::text IS NULL OR queue = $1)
              AND state = 'queued'
              AND run_at <= now()
        """,
            queue,
        )
        return depth

    async def pending_for_owner(self, queue: str, owner: str) -> int:
        """The live jobs (queued, claimed, running, waiting) ``owner`` has on
        ``queue``: the number its queue's ``max_pending_per_owner`` is
        compared with at enqueue. A read, not a reservation -- the admission
        recounts under the owner's lock.

        Example:
            if await client.pending_for_owner("reports", f"user:{uid}") >= 5:
                ...  # tell the user to wait before asking for another
        """
        pending: int = await self.db.query_val(db.PENDING_FOR_OWNER_SQL, queue, owner)
        return pending

    async def queue_stats(
        self, queue: str | None = None, window: timedelta = timedelta(hours=1)
    ) -> dict[str, int]:
        """
        Per-state counts: LIVE states exactly, terminal states within
        `window` (default: the last hour).

        Live work (queued/scheduled/claimed/running/waiting) is bounded and
        counted in full. Terminal counts are a recent-activity dashboard
        number, not an all-time audit — the all-time count grows with the
        install's whole history and belongs to SQL, not to a call every
        dashboard makes on a timer.

        'queued' means claimable RIGHT NOW; a job parked in the future
        (retry backoff, enqueue-at) is reported as 'scheduled' and is
        deliberately not counted as backlog. :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL`
        is the one home for these semantics — every surface reads it.

        Args:
            queue: Queue name, or None (the default) to aggregate EVERY
                queue in the install
            window: how far back to count finished/dead-lettered/cancelled

        Returns:
            Every job state plus 'scheduled', zero-filled.

        Example:
            stats = await client.queue_stats('emails')
            print(f"Queued: {stats['queued']}, Running: {stats['running']}")
        """
        rows = await self.db.query(db.QUEUE_STATS_SQL, window, queue)
        stats = dict.fromkeys(db.QUEUE_STATS_STATES, 0)
        for row in rows:
            stats[row["state"]] += row["n"]
        return stats

    async def list_queues(
        self, window: timedelta = timedelta(hours=1)
    ) -> list[dict[str, Any]]:
        """
        Every queue with per-state counts — the same contract as
        queue_stats() and the same SQL: live states exact (with 'queued'
        split from deferred 'scheduled'), terminal states within `window`,
        `total` the sum of what is reported.

        Example:
            queues = await client.list_queues()
            for q in queues:
                print(f"{q['queue']}: {q['queued']} queued, {q['running']} running")
        """
        rows = await self.db.query(db.QUEUE_STATS_SQL, window, None)
        queues: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = queues.setdefault(
                row["queue"],
                {"queue": row["queue"], **dict.fromkeys(db.QUEUE_STATS_STATES, 0)},
            )
            entry[row["state"]] = row["n"]
        for entry in queues.values():
            entry["total"] = sum(entry[state] for state in db.QUEUE_STATS_STATES)
        return [queues[name] for name in sorted(queues)]

    async def purge_queue(self, queue: str, states: list[str] | None = None) -> int:
        """
        Delete jobs from a queue.

        Args:
            queue: Queue name
            states: List of states to delete (default: ['queued', 'waiting'])

        Returns:
            Number of jobs deleted

        Example:
            # Delete all queued/waiting jobs
            deleted = await client.purge_queue('emails')

            # Delete only finished jobs
            deleted = await client.purge_queue('emails', states=['finished'])
        """
        if states is None:
            states = ["queued", "waiting"]

        deleted: int = await self.db.execute(
            """
            DELETE FROM jorb
            WHERE queue = $1
              AND state = ANY($2::text[])
        """,
            queue,
            states,
        )
        return deleted

    # =========================================================================
    # Extended Job Management
    # =========================================================================

    async def get_job_result(self, job_id: int) -> Any | None:
        """
        Get a finished job's stored result without waiting.

        The stored result is whatever the job returned, so it may legitimately
        be falsy (0, False, [], "") or None — those are returned as-is, the
        same values wait_for_result() yields. None therefore means "no result
        to read" only when the job is absent or not finished; use get_job()
        to tell the two apart.

        Args:
            job_id: Job ID

        Returns:
            The job's result, or None if the job does not exist / has not
            finished

        Example:
            result = await client.get_job_result(12345)
        """
        row = await self.db.query_one(
            """
            SELECT result, state
            FROM jorb
            WHERE id = $1
        """,
            job_id,
        )

        if row is None or row["state"] != "finished":
            return None

        # jsonb comes back already decoded (the driver parses it), so a string
        # result is the job's string, not JSON text waiting to be parsed a
        # second time; a stored one is read back from its store.
        return await resolve_stored(self.db, row["result"])

    async def delete_job(self, job_id: int) -> DeleteOutcome:
        """
        Delete a job from the database, with its history
        (``operating.delete_job``, the admin API's verb).

        Args:
            job_id: Job ID

        Returns:
            ``DeleteOutcome``: the job and the state it was in.

        Raises:
            JobNotFound: no such job.

        Example:
            gone = await client.delete_job(12345)
            print(f"Job deleted ({gone.state})")
        """
        return await operating.delete_job(self.db, job_id)

    async def set_priority(
        self,
        job_id: int,
        priority: int,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> EditOutcome:
        """
        Update job priority (only for queued/waiting jobs): the operator verb
        (``operating.set_priority``); ``actor`` and ``reason`` as for
        :meth:`cancel_job`.

        Args:
            job_id: Job ID
            priority: New priority value

        Returns:
            ``EditOutcome``: the job's claim gates after the edit.

        Raises:
            ValueError: If priority is above this client's worker
                priority ceiling — the same black hole as enqueueing there,
                reached by a different door (see validate_priority)
            JobNotFound: no such job.
            OperatingRefused: the job has left the queue (claimed, running
                or terminal).

        Example:
            # Make job higher priority
            edited = await client.set_priority(12345, 500)
            print(f"Priority now {edited.priority}")
        """
        validate_priority(priority, self.priority_ceiling)
        return await operating.set_priority(
            self.db, job_id, priority, actor=actor, reason=reason
        )

    async def update_job_app_version(
        self,
        job_id: int,
        app_version: str | None,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> EditOutcome:
        """Re-pin (or unpin) a job that has not been claimed yet.

        The twin of `set_priority`, and it exists for the same reason:
        the version is a claim gate, so a job pinned to code nobody runs is
        stranded, and the fix has to be reachable without raw SQL. `None`
        CLEARS the pin, which makes the job claimable by every worker — the
        remedy for a pin whose deploy has moved on.

        Only queued/waiting jobs, exactly like the priority twin: a claimed or
        running job has already been matched to a worker, so changing the gate
        it passed through decides nothing, and a terminal job's pin is
        history. A RETRY of that job will keep whatever this row says, which is
        why repinning it now is the operator's move rather than the requeue's.

        The operator verb (``operating.set_app_version``); ``actor`` and
        ``reason`` as for :meth:`cancel_job`.

        Returns:
            ``EditOutcome``: the job's claim gates after the edit.

        Raises:
            ValueError: an empty or over-long version (see
                validate_app_version) — the same refusal an enqueue makes.
            JobNotFound: no such job.
            OperatingRefused: the job has left the queue.

        Example:
            # the deploy this job was waiting for is never coming
            await client.update_job_app_version(12345, None)
            print("unpinned; any worker may run it now")
        """
        return await operating.set_app_version(
            self.db, job_id, app_version, actor=actor, reason=reason
        )

    async def get_jobs(
        self,
        queue: str | None = None,
        state: str | None = None,
        limit: int = 100,
        offset: int = 0,
        order_by: str = "created_at",
        ascending: bool = False,
    ) -> list[JobView]:
        """
        List jobs with filtering and pagination, as :class:`JobView`.

        Args:
            queue: Filter by queue (default: all queues)
            state: Filter by state (default: all states)
            limit: Maximum number of jobs to return (default: 100)
            offset: Number of jobs to skip (default: 0)
            order_by: Field to sort by (default: 'created_at')
            ascending: Sort ascending if True, descending if False (default: False)

        Returns:
            List of job dicts

        Example:
            # Get latest 50 queued jobs
            jobs = await client.get_jobs(state='queued', limit=50)

            # Get jobs from specific queue
            jobs = await client.get_jobs(queue='emails', limit=20)
        """
        # Build WHERE clause
        where_clauses = []
        params: list[Any] = []
        param_num = 1

        if queue:
            where_clauses.append(f"queue = ${param_num}")
            params.append(queue)
            param_num += 1

        if state:
            where_clauses.append(f"state = ${param_num}::text")
            params.append(state)
            param_num += 1

        where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"

        # One ordering rule for every job listing (views.job_ordering): an
        # unknown column is refused by name, never replaced.
        ordering = job_ordering(order_by, ascending)

        params.extend([limit, offset])

        rows: list[dict[str, Any]] = await self.db.query(
            f"""
            {SELECT_JOBS_WITH_TAGS}
            WHERE {where_sql}
            ORDER BY {ordering}
            LIMIT ${param_num}
            OFFSET ${param_num + 1}
        """,
            *params,
        )
        return [JobView.from_record(row) for row in rows]

    async def search_jobs(
        self,
        job_name: str | None = None,
        priority_min: int | None = None,
        priority_max: int | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        uid: int | None = None,
        run_group: int | None = None,
        capability: str | None = None,
        tags: dict[str, Any] | None = None,
        limit: int = 100,
    ) -> list[JobView]:
        """
        Search jobs by various criteria.

        Args:
            job_name: Filter by job class (supports wildcards with %)
            priority_min: Lowest priority value matched (inclusive)
            priority_max: Highest priority value matched (inclusive) -- a
                filter bound, not the workers' priority_ceiling
            created_after: Jobs created after this datetime
            created_before: Jobs created before this datetime
            uid: Filter by the jobs' ``uid`` label
            run_group: Filter by run group
            capability: Filter by required capability
            tags: Match jobs carrying ALL of these pairs; extra tags on the
                job do not disqualify it. A value matches its own type only
                (the string "7" is not the integer 7). Answered by
                jorb_tag_lookup_idx.
            limit: Maximum number of results (default: 100)

        Returns:
            List of matching job dicts

        Example:
            # Find high-priority email jobs created today
            jobs = await client.search_jobs(
                job_name='%Email%',
                priority_min=200,
                created_after=utc_now() - timedelta(days=1)
            )
        """
        where_clauses = []
        params: list[Any] = []
        param_num = 1

        if job_name:
            where_clauses.append(f"job_name LIKE ${param_num}")
            params.append(job_name)
            param_num += 1

        if priority_min is not None:
            where_clauses.append(f"priority >= ${param_num}")
            params.append(priority_min)
            param_num += 1

        if priority_max is not None:
            where_clauses.append(f"priority <= ${param_num}")
            params.append(priority_max)
            param_num += 1

        if created_after:
            where_clauses.append(f"created_at >= ${param_num}")
            params.append(created_after)
            param_num += 1

        if created_before:
            where_clauses.append(f"created_at <= ${param_num}")
            params.append(created_before)
            param_num += 1

        if uid is not None:
            where_clauses.append(f"uid = ${param_num}")
            params.append(uid)
            param_num += 1

        if run_group is not None:
            where_clauses.append(f"run_group = ${param_num}")
            params.append(run_group)
            param_num += 1

        if capability:
            where_clauses.append(f"capability = ${param_num}")
            params.append(capability)
            param_num += 1

        if tags:
            # Every pair given, not only these, so a caller asking for one tag
            # is not defeated by a job that carries three (see tags_filter_sql).
            clause, binds = tags_filter_sql(validate_tags(tags), param_num)
            where_clauses.append(clause)
            params.extend(binds)
            param_num += len(binds)

        where_sql = " AND ".join(where_clauses) if where_clauses else "TRUE"
        params.append(limit)

        rows: list[dict[str, Any]] = await self.db.query(
            f"""
            {SELECT_JOBS_WITH_TAGS}
            WHERE {where_sql}
            ORDER BY created_at DESC
            LIMIT ${param_num}
        """,
            *params,
        )
        return [JobView.from_record(row) for row in rows]

    async def get_failed_jobs(
        self, queue: str | None = None, limit: int = 100
    ) -> list[JobView]:
        """
        Get dead-lettered/failed jobs.

        Args:
            queue: Filter by queue (default: all queues)
            limit: Maximum number of jobs (default: 100)

        Returns:
            List of failed job dicts

        Example:
            failed = await client.get_failed_jobs(queue='processing', limit=50)
            for job in failed:
                print(f"Job {job['id']} failed: {job['error_message']}")
        """
        where = "state = 'dead_lettered'"
        params: list[Any] = []

        if queue:
            where += " AND queue = $1"
            params.extend((queue, limit))
        else:
            params.append(limit)

        rows: list[dict[str, Any]] = await self.db.query(
            f"""
            {SELECT_JOBS_WITH_TAGS}
            WHERE {where}
            ORDER BY finished_at DESC
            LIMIT ${len(params)}
        """,
            *params,
        )
        return [JobView.from_record(row) for row in rows]

    async def get_waiting_jobs(self, limit: int = 100) -> list[JobView]:
        """
        Get jobs waiting on dependencies.

        Args:
            limit: Maximum number of jobs (default: 100)

        Returns:
            List of waiting job dicts

        Example:
            waiting = await client.get_waiting_jobs()
            for job in waiting:
                print(f"Job {job['id']} waiting for {job['waitfor_job'] or job['waitfor_group']}")
        """
        rows: list[dict[str, Any]] = await self.db.query(
            f"""
            {SELECT_JOBS_WITH_TAGS}
            WHERE state = 'waiting'
            ORDER BY created_at DESC
            LIMIT $1
        """,
            limit,
        )
        return [JobView.from_record(row) for row in rows]

    # =========================================================================
    # Bulk Operations
    # =========================================================================

    async def cancel_jobs(
        self,
        job_ids: Sequence[int],
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """
        Cancel multiple jobs — cancel_job() over a list, as ONE statement
        (``operating.cancel_jobs``, the admin API's verb).

        Claimed/running jobs get a cancellation request delivered to their
        worker exactly as the single-job verb does.

        Args:
            job_ids: List of job IDs to cancel

        Returns:
            ``ManyOutcome``: each job's ``CancelOutcome`` in the order asked,
            and each id refused with why (no such job, already has its
            outcome) -- a refusal does not stop the rest.

        Example:
            outcome = await client.cancel_jobs([123, 456, 789])
            print(f"Cancelled {len(outcome.outcomes)} jobs")
        """
        return await operating.cancel_jobs(self.db, job_ids, actor=actor, reason=reason)

    async def retry_jobs(
        self,
        job_ids: Sequence[int],
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """
        Retry multiple jobs — retry_job() over a list, as ONE statement
        (``operating.retry_jobs``, the admin API's verb).

        Args:
            job_ids: List of job IDs to retry

        Returns:
            ``ManyOutcome``: each requeued job's ``RequeueOutcome`` in the
            order asked (jobs keep their id across retries), and each id
            refused with why.

        Example:
            outcome = await client.retry_jobs([123, 456, 789])
            print(f"Requeued {len(outcome.outcomes)} jobs")
        """
        return await operating.retry_jobs(self.db, job_ids, actor=actor, reason=reason)

    async def bulk_delete(self, job_ids: Sequence[int]) -> ManyOutcome:
        """
        Delete multiple jobs, with their history -- delete_job() over a
        list, as ONE statement (``operating.delete_jobs``).

        Args:
            job_ids: List of job IDs to delete

        Returns:
            ``ManyOutcome``: each deleted job's ``DeleteOutcome`` in the order
            asked, and each id that was not there refused with why.

        Example:
            outcome = await client.bulk_delete([123, 456, 789])
            print(f"Deleted {len(outcome.outcomes)} jobs")
        """
        return await operating.delete_jobs(self.db, job_ids)

    async def bulk_update_priority(
        self,
        job_ids: Sequence[int],
        priority: int,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """
        Re-prioritise multiple queued/waiting jobs -- set_priority() over a
        list, as ONE statement (``operating.set_priorities``: the same state
        guard and the same ``priority_set`` history edit naming ``actor``).

        Args:
            job_ids: List of job IDs
            priority: New priority value

        Returns:
            ``ManyOutcome``: each edited job's ``EditOutcome`` in the order
            asked, and each id refused with why (no such job, already
            claimed or finished).

        Raises:
            ValueError: If priority is above this client's worker
                priority ceiling (see validate_priority)

        Example:
            outcome = await client.bulk_update_priority([123, 456], 500)
            print(f"Re-prioritised {len(outcome.outcomes)} jobs")
        """
        validate_priority(priority, self.priority_ceiling)
        return await operating.set_priorities(
            self.db, job_ids, priority, actor=actor, reason=reason
        )

    # =========================================================================
    # Advanced Features
    # =========================================================================

    async def create_pipeline(
        self,
        steps: list[tuple[str, dict[str, Any]]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
    ) -> list[int]:
        """
        Create a job pipeline where each step waits for the previous.

        Args:
            steps: List of (job_name, kwargs) tuples
            queue: Queue name (default: 'default')
            priority: Priority for all jobs (default: 100)

        Returns:
            List of job IDs

        Example:
            # Data processing pipeline
            job_ids = await client.create_pipeline([
                ('myapp.jobs.FetchData', {'source': 'api'}),
                ('myapp.jobs.TransformData', {'format': 'json'}),
                ('myapp.jobs.LoadData', {'destination': 'db'}),
            ])

            # job_ids[1] waits for job_ids[0]
            # job_ids[2] waits for job_ids[1]
        """
        return await self._create_chain(
            [(job_name, kwargs, True) for job_name, kwargs in steps],
            queue=queue,
            priority=priority,
            pass_results=False,
            common_options={},
        )

    async def _create_chain(
        self,
        stages: list[tuple[str, dict[str, Any], bool]],
        *,
        queue: str,
        priority: int,
        pass_results: bool,
        common_options: dict[str, Any],
    ) -> list[int]:
        """The one home for the linear-chain builders.

        Each stage waits on the previous (waitfor_job); when ``pass_results``
        is set, a stage whose predecessor SAVED its result also receives it
        (use_result_from -> kwargs['upstream_result'] at execution time).
        create_pipeline chains without passing -- injecting upstream_result
        into jobs that never asked for it would be a TypeError in their
        task() -- while create_pipeline_with_results threads results through.
        Different verbs, one chain construction.

        The whole chain is written in ONE transaction, for the reason
        DAGBuilder.execute gives at length: stage 0 is immediately runnable
        the instant it commits, and the wake-up of a waiting stage is
        performed by the worker that FINISHES its predecessor -- so a stage 0
        that committed, ran and finished while stage 1 was still being
        written would leave stage 1 waiting on a job nobody will report again
        (until `monitor.sweep_stranded_waiters` notices). A failure partway
        down the chain must leave no jobs at all, not a committed head whose
        tail does not exist.
        """
        if not stages:
            return []

        job_ids: list[int] = []
        previous_job: int | None = None
        previous_saved = False

        writer = self._enqueue_db()
        with self._schema_installed():
            async with writer.transaction():
                for job_name, kwargs, save_result in stages:
                    # The result options are supplied ONLY by the verb that
                    # owns them. create_pipeline never named them, so a stage
                    # whose kwargs carry `save_result` passes it through to
                    # the enqueue path as it always did; naming them
                    # unconditionally here turned that into a "multiple values
                    # for keyword argument" TypeError.
                    result_options: dict[str, Any] = {}
                    if pass_results:
                        result_options["save_result"] = save_result
                        result_options["use_result_from"] = (
                            previous_job if previous_saved else None
                        )

                    # The fleet's ceiling and this client's declared code
                    # version, with an explicit common_options value still
                    # winning (``app_version=None`` there pins nothing). A
                    # pipeline is ordinary work and carries this client's pin
                    # like any other enqueue would.
                    options: dict[str, Any] = {
                        "queue": queue,
                        "priority": priority,
                        "priority_ceiling": self.priority_ceiling,
                        "app_version": self.app_version,
                        **result_options,
                        **common_options,
                    }

                    # inside the transaction just opened, so every stage
                    # commits or none does
                    job_id = await self._enqueue_plain(
                        job_name,
                        **kwargs,
                        waitfor_job=previous_job,
                        **options,
                    )
                    job_ids.append(job_id)
                    previous_job = job_id
                    previous_saved = save_result

        return job_ids

    async def create_fan_out(
        self,
        job_name: str,
        items: list[dict[str, Any]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        run_group: int | None = None,
    ) -> tuple[list[int], int]:
        """
        Create fan-out pattern: process many items in parallel.

        Args:
            job_name: Job class to run for each item
            items: List of kwargs dicts, one per job
            queue: Queue name (default: 'default')
            priority: Priority (default: 100)
            run_group: Group ID (default: auto-generated)

        Returns:
            Tuple of (job_ids, run_group)

        Example:
            # Process 1000 orders in parallel
            orders = [{'order_id': i} for i in range(1000)]
            job_ids, group_id = await client.create_fan_out(
                'myapp.jobs.ProcessOrder',
                orders,
                queue='processing'
            )

            # Later, create a job that waits for all of them
            summary_job = await client.enqueue(
                'myapp.jobs.SummarizeOrders',
                waitfor_group=group_id
            )
        """
        # A group is only meaningful whole: a waiter on a half-written group
        # is satisfied by the members that exist and never sees the rest, so
        # the group id and every member are written in ONE transaction. The
        # members are a single ENQUEUE_BATCH_SQL statement (all-or-nothing by
        # itself); the transaction is what also ties the id allocation to
        # them.
        jobs: list[tuple[Any, ...]] = [(job_name, kwargs) for kwargs in items]
        writer = self._enqueue_db()
        async with writer.transaction():
            if run_group is None:
                run_group = await writer.query_val("SELECT nextval('jorb_id_seq')")

            if not jobs:
                return [], run_group

            rows = self._build_batch_rows(
                jobs,
                None,
                queue=queue,
                priority=priority,
                run_group=run_group,
            )
            job_ids = await self._insert_batch_rows(writer, rows)

        return job_ids, run_group

    async def health_check(self) -> bool:
        """
        Check if database connection is healthy.

        Returns:
            True if healthy, False otherwise

        Example:
            if not await client.health_check():
                print("Database connection unhealthy!")
        """
        try:
            await self.db.query_val("SELECT 1")
            return True
        except Exception as e:  # blind-except: a probe answers a bool, logs why
            # the bool is this probe's contract, but the CAUSE must not be
            # swallowed with it — "unhealthy" with no reason is undebuggable
            logger.warning(f"health_check failed: {type(e).__name__}: {e}")
            return False

    # =========================================================================
    # DAG Support
    # =========================================================================

    def dag(self, name: str | None = None, **common_options: Any) -> DAGBuilder:
        """
        Create a DAG (Directed Acyclic Graph) builder.

        Args:
            name: Optional DAG name for debugging/monitoring
            **common_options: Options applied to all jobs (queue, priority, etc.)

        Returns:
            DAGBuilder instance

        Example:
            # Simple DAG
            dag = client.dag(name='ETL Pipeline', queue='data')
            fetch = dag.add('FetchData', {'source': 'api'})
            process = dag.add('ProcessData', depends_on=[fetch])
            load = dag.add('LoadData', depends_on=[process])

            # Execute DAG
            node_to_job = await dag.execute(client)

            # Complex DAG with parallelism
            dag = client.dag(name='ML Training')
            fetch_train = dag.add('FetchTrainData')
            fetch_test = dag.add('FetchTestData')
            preprocess = dag.add('Preprocess', depends_on=[fetch_train, fetch_test])
            train = dag.add('TrainModel', depends_on=[preprocess])
            evaluate = dag.add('Evaluate', depends_on=[train])
            deploy = dag.add('Deploy', depends_on=[evaluate])

            node_to_job = await dag.execute(client)
        """
        return DAGBuilder(name=name, **common_options)

    async def execute_dag(self, dag: DAGBuilder) -> dict:
        """
        Execute a DAG and return node->job_id mapping.

        Args:
            dag: DAGBuilder instance

        Returns:
            Dict mapping DAGNode to job_id

        Example:
            from hyperdjango.jobs.dags import DAGBuilder

            dag = DAGBuilder(name='Pipeline')
            step1 = dag.add('Step1')
            step2 = dag.add('Step2', depends_on=[step1])

            node_to_job = await client.execute_dag(dag)
            print(f"Step1 job ID: {node_to_job[step1]}")
        """
        return await dag.execute(self)

    async def get_dag_run(
        self,
        dag_id: int,
        *,
        jobs_offset: int = 0,
        jobs_limit: int = DEFAULT_RUN_JOBS_PAGE,
    ) -> DagRunDetail | None:
        """Run ``dag_id`` in full, or None: :class:`~hyperdjango.jobs.dags.DagRunDetail`
        -- the run (``.run``: its state, logical instant, data interval,
        params, trigger, version and job counts), the graph it was built
        from, one page of its jobs and the runs its nodes started. The same
        reader, and the same shape, as the admin API, the web and the CLI.

        Example:
            detail = await client.get_dag_run(123)
            run = detail.run
            print(f"{run.state}: {run.finished_jobs}/{run.total_jobs}")
        """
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
        """Start a run of the declared DAG ``name``: the run's id (``dag_id``)
        and whether this call created it (:class:`~hyperdjango.jobs.dags.DagRunCreated`).

        ``params`` (a JSON object) is the run's input, every job's
        ``self.run.params``; ``logical_at`` (aware) is the instant the run is
        for, default now on the database clock, and the run's data interval
        is that instant (a manual run closes no schedule interval). ONE run
        per logical instant: triggering one that exists answers it
        (``created`` False) and writes nothing. The run is written in the transaction this flow holds
        on the client's Database, when one is open (it commits with the change
        that caused it). Raises :class:`~hyperdjango.jobs.dags.DagNotDeclared`
        when no ``jorb_dag_definition`` row names it."""
        if logical_at is None:
            logical_at = await self.db.query_val("SELECT now()")
        else:
            check_aware("logical_at", logical_at)
        return await create_dag_run(
            self,
            name,
            logical_at=logical_at,
            interval_start=logical_at,
            interval_end=logical_at,
            params=params,
            trigger=DagRunTrigger.MANUAL,
        )

    async def wait_for_dag(self, dag_id: int, timeout: float | None = None) -> bool:
        """
        Wait for a DAG run to reach its outcome -- the run row's ``state``.

        Returns True when it FINISHED (every job finished), False when it
        FAILED (a job dead-lettered) or was CANCELLED (a job was cancelled):
        its downstream is parked until the job is retried, so waiting longer
        cannot change the answer. Raises TimeoutError if `timeout` elapses
        first -- not an outcome, the run is still running -- and LookupError
        for a dag_id that does not exist.

        Rides the 'jorb_dag_done' notification like every other wait here:
        the run's ``awaited`` latch is set before the first look, the
        notification wakes the wait, and a 2s fallback poll covers a missed
        one.

        Args:
            dag_id: The run's id -- ``dag.dag_id`` after ``execute()``, or
                what ``trigger_dag()`` answered
            timeout: Maximum wait in seconds (default: wait forever)
        """

        async def check() -> Any:
            state = await self.db.query_val(
                "SELECT state FROM jorb_dag WHERE id = $1", dag_id
            )
            if state is None:
                raise LookupError(
                    f"DAG run {dag_id} does not exist, so it can never complete"
                )
            if state == DagRunState.FINISHED:
                return True
            if state in (DagRunState.FAILED, DagRunState.CANCELLED):
                return False
            return _PENDING

        outcome: bool = await self._poll_until(
            self._dag_waiters,
            dag_id,
            check,
            timeout,
            f"DAG run {dag_id} to reach its outcome",
            job_id=dag_id,
            demand_sql=self._REGISTER_DAG_DEMAND_SQL,
        )
        return outcome

    # =========================================================================
    # Pipeline with Result Passing
    # =========================================================================

    async def create_pipeline_with_results(
        self,
        stages: list[tuple[str, dict, bool]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        **common_options: Any,
    ) -> list[int]:
        """
        Create a linear pipeline where each stage can receive the previous stage's result.

        Args:
            stages: List of (job_name, kwargs, save_result) tuples
            queue: Queue name (default: 'default')
            priority: Priority for all jobs (default: 100)
            **common_options: Additional options for all jobs

        Returns:
            List of job IDs

        Example:
            # Pipeline with result passing
            job_ids = await client.create_pipeline_with_results([
                ('FetchData', {'url': 'https://...'}, True),     # Save result
                ('ProcessData', {}, True),                        # Save result
                ('StoreResults', {}, False),                      # Don't save
            ])

            # Each job receives previous job's result in kwargs['upstream_result']
        """
        return await self._create_chain(
            list(stages),
            queue=queue,
            priority=priority,
            pass_results=True,
            common_options=common_options,
        )


@dataclass(eq=False, init=False)
class SyncJobClient:
    """Synchronous facade over JobClient for scripts and cron jobs.

    Owns a private event loop (created in the constructor) and a JobClient on
    its own Database, and runs each call to completion on that loop, so plain
    synchronous code can enqueue and await jobs without any asyncio plumbing:

        client = SyncJobClient()            # the platform's database
        try:
            job_id = client.enqueue('myapp.jobs.Report', day='mon')
            result = client.wait_for_result(job_id, timeout=300)
        finally:
            client.close()

    NOT thread-safe (one private loop, no locking) and must not be used
    from async code — use JobClient there. Also usable as a context
    manager (`with SyncJobClient() as client:`).

    Args:
        url: the database to open; None (the default) is the platform's own
            (``DATABASE_URL`` and the settings tiers).
        host / port / dbname / user / password, **connect_params: the
            database by its parts and further connection parameters, exactly
            as :meth:`JobClient.create` takes them.
        min_size / max_size: the pool's bounds; None (the default) lets the
            platform size it.
        priority_ceiling: this fleet's worker priority ceiling
            (`hyper jobs worker --priority-ceiling`, default 1000); enqueueing above it is refused.
        app_version: code version stamped on every enqueue through this
            client (default: None — unpinned). See JobClient.
        owner_admission_timeout_seconds: seconds an owned enqueue waits for its
            owner's admission lock (default: None — the platform's
            JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS). See JobClient.

    Waits ride the client's LISTEN subscriptions, delivered on the private
    loop -- which only runs while a call is in flight, so a notification that
    lands between calls is dropped and the next wait's first check (or its
    fallback poll) answers instead.
    """

    _loop: asyncio.AbstractEventLoop = field(init=False, repr=False)
    _client: JobClient = field(init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def __init__(
        self,
        url: str | None = None,
        *,
        min_size: int | None = None,
        max_size: int | None = None,
        priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
        app_version: str | None = None,
        owner_admission_timeout_seconds: float | None = None,
        host: str | None = None,
        port: int | str | None = None,
        dbname: str | None = None,
        user: str | None = None,
        password: str | None = None,
        **connect_params: db.ConnectParamValue,
    ) -> None:
        # Written out rather than generated: a dataclass __init__ cannot take
        # the **connect_params JobClient.create takes.
        self._closed = False
        self._loop = asyncio.new_event_loop()
        try:
            self._client = self._loop.run_until_complete(
                JobClient.create(
                    url,
                    min_size=min_size,
                    max_size=max_size,
                    priority_ceiling=priority_ceiling,
                    app_version=app_version,
                    owner_admission_timeout_seconds=owner_admission_timeout_seconds,
                    host=host,
                    port=port,
                    dbname=dbname,
                    user=user,
                    password=password,
                    **connect_params,
                )
            )
        except BaseException:
            # a bad URL / unreachable database / refused app_version raises
            # here, and the constructor leaves no object to call close() on —
            # so the loop (with its epoll fd and self-pipe) must be closed
            # before the exception propagates, or a retry loop leaks a loop
            # per attempt
            self._closed = True
            self._loop.close()
            raise

    @classmethod
    def from_config(
        cls,
        config_path: str = DEFAULT_CONFIG_PATH,
        *,
        url: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        priority_ceiling: int | None = None,
        app_version: str | None = None,
        owner_admission_timeout_seconds: float | None = None,
    ) -> SyncJobClient:
        """Built from the deployment's ``jobs.toml``, like
        :meth:`JobClient.from_config` -- scripts and cron jobs are exactly
        where a deployment's config file lives. ``priority_ceiling`` /
        ``app_version`` left None are the file's (after their ``JOBS_*``
        overrides), and the file's ``[db_params]`` is merged into the jobs
        database when ``url`` is None; a missing or invalid file is a
        ``ConfigError``."""
        config = load_deployment_config(config_path, named=True)
        return cls(
            db.jobs_database_url(url, config.db_params) or None,
            min_size=min_size,
            max_size=max_size,
            priority_ceiling=(
                config.priority_ceiling
                if priority_ceiling is None
                else priority_ceiling
            ),
            app_version=(
                config.declared_app_version if app_version is None else app_version
            ),
            owner_admission_timeout_seconds=owner_admission_timeout_seconds,
        )

    def _run(self, coro: Awaitable[Any]) -> Any:
        if self._closed:
            raise RuntimeError("SyncJobClient is closed")
        return self._loop.run_until_complete(coro)

    def enqueue(self, job_name: str, **options: Any) -> int:
        """Synchronous JobClient.enqueue()."""
        job_id: int = self._run(self._client.enqueue(job_name, **options))
        return job_id

    def enqueue_identified(
        self, job_name: str, *, idempotency_key: str, **options: Any
    ) -> tuple[int, bool]:
        """Synchronous JobClient.enqueue_identified()."""
        outcome: tuple[int, bool] = self._run(
            self._client.enqueue_identified(
                job_name, idempotency_key=idempotency_key, **options
            )
        )
        return outcome

    def debounce(
        self,
        job_name: str,
        *,
        key: str,
        period_seconds: float,
        cap_seconds: float | None = None,
        **options: Any,
    ) -> tuple[int, bool]:
        """Synchronous JobClient.debounce()."""
        outcome: tuple[int, bool] = self._run(
            self._client.debounce(
                job_name,
                key=key,
                period_seconds=period_seconds,
                cap_seconds=cap_seconds,
                **options,
            )
        )
        return outcome

    def get_job(self, job_id: int) -> JobView | None:
        """Synchronous JobClient.get_job()."""
        info: JobView | None = self._run(self._client.get_job(job_id))
        return info

    def get_job_by_identity(self, idempotency_key: str) -> JobView | None:
        """Synchronous JobClient.get_job_by_identity()."""
        info: JobView | None = self._run(
            self._client.get_job_by_identity(idempotency_key)
        )
        return info

    def wait_for_result(self, job_id: int, timeout: float | None = None) -> Any:
        """Synchronous JobClient.wait_for_result()."""
        return self._run(self._client.wait_for_result(job_id, timeout=timeout))

    def cancel_job(
        self, job_id: int, *, actor: Actor | None = None, reason: str | None = None
    ) -> CancelOutcome:
        """Synchronous JobClient.cancel_job()."""
        outcome: CancelOutcome = self._run(
            self._client.cancel_job(job_id, actor=actor, reason=reason)
        )
        return outcome

    def retry_job(
        self, job_id: int, *, actor: Actor | None = None, reason: str | None = None
    ) -> RequeueOutcome:
        """Synchronous JobClient.retry_job()."""
        outcome: RequeueOutcome = self._run(
            self._client.retry_job(job_id, actor=actor, reason=reason)
        )
        return outcome

    def rerun_job(
        self,
        job_id: int,
        *,
        fresh: bool = True,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> RequeueOutcome:
        """Synchronous JobClient.rerun_job()."""
        outcome: RequeueOutcome = self._run(
            self._client.rerun_job(job_id, fresh=fresh, actor=actor, reason=reason)
        )
        return outcome

    def fork_job(
        self,
        job_id: int,
        *,
        from_step: int = 1,
        queue: str | None = None,
        priority: int | None = None,
        kwargs_override: dict[str, JSONValue] | None = None,
        app_version: str | None = None,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ForkOutcome:
        """Synchronous JobClient.fork_job()."""
        outcome: ForkOutcome = self._run(
            self._client.fork_job(
                job_id,
                from_step=from_step,
                queue=queue,
                priority=priority,
                kwargs_override=kwargs_override,
                app_version=app_version,
                actor=actor,
                reason=reason,
            )
        )
        return outcome

    def fork_job_from_failure(
        self,
        job_id: int,
        *,
        queue: str | None = None,
        priority: int | None = None,
        kwargs_override: dict[str, JSONValue] | None = None,
        app_version: str | None = None,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ForkOutcome:
        """Synchronous JobClient.fork_job_from_failure()."""
        outcome: ForkOutcome = self._run(
            self._client.fork_job_from_failure(
                job_id,
                queue=queue,
                priority=priority,
                kwargs_override=kwargs_override,
                app_version=app_version,
                actor=actor,
                reason=reason,
            )
        )
        return outcome

    def get_event(self, job_id: int, key: str, timeout: float | None = None) -> Any:
        """Synchronous JobClient.get_event()."""
        return self._run(self._client.get_event(job_id, key, timeout=timeout))

    def send_message(
        self, dest_job_id: int, message: Any, topic: str | None = None
    ) -> int:
        """Synchronous JobClient.send_message()."""
        message_id: int = self._run(
            self._client.send_message(dest_job_id, message, topic=topic)
        )
        return message_id

    # ---------------------------------------------------------------------
    # Full parity with JobClient's async surface. Hand-written like
    # SyncMachine, and held complete the same way: the mirror test compares
    # this class against JobClient's public async methods, so a method added
    # there without a wrapper here fails CI. Excluded, with its reason, in that
    # test: enqueue_handle (JobHandle's methods are coroutines bound to the
    # async client — run()/wait_for_result() are the sync shapes of that
    # workflow).
    # ---------------------------------------------------------------------

    def run(self, job_name: str, timeout: float | None = None, **options: Any) -> Any:
        """Synchronous JobClient.run()."""
        return self._run(self._client.run(job_name, timeout=timeout, **options))

    def enqueue_batch(
        self,
        jobs: list[tuple[Any, ...]],
        priority_ceiling: int | None = None,
        **options: Any,
    ) -> list[int]:
        """Synchronous JobClient.enqueue_batch()."""
        ids: list[int] = self._run(
            self._client.enqueue_batch(
                jobs, priority_ceiling=priority_ceiling, **options
            )
        )
        return ids

    def wait_for_event(
        self,
        job_id: int,
        key: str,
        accept: Callable[[Any], bool] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Synchronous JobClient.wait_for_event()."""
        return self._run(
            self._client.wait_for_event(job_id, key, accept=accept, timeout=timeout)
        )

    def wait_for_group(self, run_group: int, timeout: float | None = None) -> int:
        """Synchronous JobClient.wait_for_group()."""
        members: int = self._run(
            self._client.wait_for_group(run_group, timeout=timeout)
        )
        return members

    def cancel_and_wait(self, job_id: int, timeout: float | None = None) -> str | None:
        """Synchronous JobClient.cancel_and_wait()."""
        state: str | None = self._run(
            self._client.cancel_and_wait(job_id, timeout=timeout)
        )
        return state

    def get_steps(self, job_id: int) -> list[dict[str, Any]]:
        """Synchronous JobClient.get_steps()."""
        steps: list[dict[str, Any]] = self._run(self._client.get_steps(job_id))
        return steps

    def read_stream(self, job_id: int, key: str, *, offset: int = 0) -> Iterator[Any]:
        """Synchronous JobClient.read_stream(): a plain generator.

        Each row costs one turn of the wrapped loop (`__anext__` is a
        coroutine like any other method here), so the sync reader parks on
        the same notification and the same fallback poll as the async one.
        Closing the generator early — `break`, or an exception in the
        caller's loop — closes the async one, releasing its demand
        registration rather than leaving a waiter behind.
        """
        rows = self._client.read_stream(job_id, key, offset=offset)
        try:
            while True:
                try:
                    yield self._run(rows.__anext__())
                except StopAsyncIteration:
                    return
        finally:
            # A client closed while the caller still held the generator has
            # already torn its loop down; there is nothing left to close on.
            if not self._closed:
                self._run(rows.aclose())

    def get_stream(self, job_id: int, key: str) -> dict[str, Any]:
        """Synchronous JobClient.get_stream()."""
        snapshot: dict[str, Any] = self._run(self._client.get_stream(job_id, key))
        return snapshot

    def queue_depth(self, queue: str | None = None) -> int:
        """Synchronous JobClient.queue_depth()."""
        depth: int = self._run(self._client.queue_depth(queue))
        return depth

    def pending_for_owner(self, queue: str, owner: str) -> int:
        """Synchronous JobClient.pending_for_owner()."""
        pending: int = self._run(self._client.pending_for_owner(queue, owner))
        return pending

    def queue_stats(
        self, queue: str | None = None, window: timedelta = timedelta(hours=1)
    ) -> dict[str, int]:
        """Synchronous JobClient.queue_stats()."""
        stats: dict[str, int] = self._run(
            self._client.queue_stats(queue, window=window)
        )
        return stats

    def list_queues(
        self, window: timedelta = timedelta(hours=1)
    ) -> list[dict[str, Any]]:
        """Synchronous JobClient.list_queues()."""
        queues: list[dict[str, Any]] = self._run(
            self._client.list_queues(window=window)
        )
        return queues

    def purge_queue(self, queue: str, states: list[str] | None = None) -> int:
        """Synchronous JobClient.purge_queue()."""
        purged: int = self._run(self._client.purge_queue(queue, states=states))
        return purged

    def get_job_result(self, job_id: int) -> Any | None:
        """Synchronous JobClient.get_job_result()."""
        return self._run(self._client.get_job_result(job_id))

    def delete_job(self, job_id: int) -> DeleteOutcome:
        """Synchronous JobClient.delete_job()."""
        outcome: DeleteOutcome = self._run(self._client.delete_job(job_id))
        return outcome

    def set_priority(
        self,
        job_id: int,
        priority: int,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> EditOutcome:
        """Synchronous JobClient.set_priority()."""
        outcome: EditOutcome = self._run(
            self._client.set_priority(job_id, priority, actor=actor, reason=reason)
        )
        return outcome

    def update_job_app_version(
        self,
        job_id: int,
        app_version: str | None,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> EditOutcome:
        """Synchronous JobClient.update_job_app_version()."""
        outcome: EditOutcome = self._run(
            self._client.update_job_app_version(
                job_id, app_version, actor=actor, reason=reason
            )
        )
        return outcome

    def get_jobs(self, **filters: Any) -> list[JobView]:
        """Synchronous JobClient.get_jobs()."""
        rows: list[JobView] = self._run(self._client.get_jobs(**filters))
        return rows

    def search_jobs(self, **filters: Any) -> list[JobView]:
        """Synchronous JobClient.search_jobs()."""
        rows: list[JobView] = self._run(self._client.search_jobs(**filters))
        return rows

    def get_failed_jobs(self, **filters: Any) -> list[JobView]:
        """Synchronous JobClient.get_failed_jobs()."""
        rows: list[JobView] = self._run(self._client.get_failed_jobs(**filters))
        return rows

    def get_waiting_jobs(self, **filters: Any) -> list[JobView]:
        """Synchronous JobClient.get_waiting_jobs()."""
        rows: list[JobView] = self._run(self._client.get_waiting_jobs(**filters))
        return rows

    def cancel_jobs(
        self,
        job_ids: Sequence[int],
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """Synchronous JobClient.cancel_jobs()."""
        outcome: ManyOutcome = self._run(
            self._client.cancel_jobs(job_ids, actor=actor, reason=reason)
        )
        return outcome

    def retry_jobs(
        self,
        job_ids: Sequence[int],
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """Synchronous JobClient.retry_jobs()."""
        outcome: ManyOutcome = self._run(
            self._client.retry_jobs(job_ids, actor=actor, reason=reason)
        )
        return outcome

    def bulk_delete(self, job_ids: Sequence[int]) -> ManyOutcome:
        """Synchronous JobClient.bulk_delete()."""
        outcome: ManyOutcome = self._run(self._client.bulk_delete(job_ids))
        return outcome

    def bulk_update_priority(
        self,
        job_ids: Sequence[int],
        priority: int,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
    ) -> ManyOutcome:
        """Synchronous JobClient.bulk_update_priority()."""
        outcome: ManyOutcome = self._run(
            self._client.bulk_update_priority(
                job_ids, priority, actor=actor, reason=reason
            )
        )
        return outcome

    def create_pipeline(
        self,
        steps: list[tuple[str, dict[str, Any]]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
    ) -> list[int]:
        """Synchronous JobClient.create_pipeline()."""
        ids: list[int] = self._run(
            self._client.create_pipeline(steps, queue=queue, priority=priority)
        )
        return ids

    def create_fan_out(
        self,
        job_name: str,
        items: list[dict[str, Any]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        run_group: int | None = None,
    ) -> tuple[list[int], int]:
        """Synchronous JobClient.create_fan_out()."""
        fanned: tuple[list[int], int] = self._run(
            self._client.create_fan_out(
                job_name, items, queue=queue, priority=priority, run_group=run_group
            )
        )
        return fanned

    def create_pipeline_with_results(
        self,
        stages: list[tuple[str, dict, bool]],
        queue: str = "default",
        priority: int = DEFAULT_PRIORITY,
        **common_options: Any,
    ) -> list[int]:
        """Synchronous JobClient.create_pipeline_with_results()."""
        ids: list[int] = self._run(
            self._client.create_pipeline_with_results(
                stages, queue=queue, priority=priority, **common_options
            )
        )
        return ids

    def health_check(self) -> bool:
        """Synchronous JobClient.health_check()."""
        healthy: bool = self._run(self._client.health_check())
        return healthy

    def dag(self, name: str | None = None, **common_options: Any) -> DAGBuilder:
        """A DAGBuilder (plain object); execute it with execute_dag()."""
        return self._client.dag(name, **common_options)

    def execute_dag(self, dag: DAGBuilder) -> dict:
        """Synchronous JobClient.execute_dag()."""
        mapping: dict = self._run(self._client.execute_dag(dag))
        return mapping

    def wait_for_dag(self, dag_id: int, timeout: float | None = None) -> bool:
        """Synchronous JobClient.wait_for_dag()."""
        outcome: bool = self._run(self._client.wait_for_dag(dag_id, timeout))
        return outcome

    def get_dag_run(
        self,
        dag_id: int,
        *,
        jobs_offset: int = 0,
        jobs_limit: int = DEFAULT_RUN_JOBS_PAGE,
    ) -> DagRunDetail | None:
        """Synchronous JobClient.get_dag_run()."""
        detail: DagRunDetail | None = self._run(
            self._client.get_dag_run(
                dag_id, jobs_offset=jobs_offset, jobs_limit=jobs_limit
            )
        )
        return detail

    def trigger_dag(
        self,
        name: str,
        *,
        params: dict[str, Any] | None = None,
        logical_at: datetime | None = None,
    ) -> DagRunCreated:
        """Synchronous JobClient.trigger_dag()."""
        created: DagRunCreated = self._run(
            self._client.trigger_dag(name, params=params, logical_at=logical_at)
        )
        return created

    @property
    def listening(self) -> bool:
        """Synchronous JobClient.listening."""
        return self._client.listening

    # ---------------------------------------------------------------------
    # State machines
    # ---------------------------------------------------------------------

    def start_machine(self, machine: type[Any] | str, **options: Any) -> SyncMachine:
        """Synchronous JobClient.start_machine()."""
        handle: MachineHandle = self._run(
            self._client.start_machine(machine, **options)
        )
        return SyncMachine(handle, self._run)

    def machine(self, job_id: int, machine: type[Any] | None = None) -> SyncMachine:
        """Synchronous JobClient.machine()."""
        return SyncMachine(self._client.machine(job_id, machine), self._run)

    def close(self) -> None:
        """Close the underlying client (its Database + subscriptions) and the
        loop.

        Idempotent, and the loop is closed even if the disconnect raises (a
        dead server): otherwise a `finally: client.close()` retry would
        re-enter run_until_complete on a live loop, and the loop would leak.
        """
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.run_until_complete(self._client.close())
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        finally:
            self._loop.close()

    def __enter__(self) -> SyncJobClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
