"""Retention: a model declares how long its rows live; one sweeper deletes the rest.

Services and the platform each carried their own sweep of the same shape —
"delete the rows of this table whose timestamp is older than N days" — as a
``cleanup(days=)`` method, an ``@app.task`` on a service scheduler, a
hand-batched ``DELETE … LIMIT`` loop, and once a thread with its own event
loop. Each was scheduled (or forgotten) separately, none reported what it
removed, and a sweep of a large table deleted it in one statement that held
its locks and its WAL for as long as the table was big.

A model says it once::

    class VoteEvent(TimestampMixin, Model):
        class Meta:
            table = "hn_vote_events"
            retention = Retention(keep=timedelta(days=180))

``keep`` is a ``timedelta``, or a callable returning one read at every sweep
(a window from configuration). A table whose rows live for different spans
by kind — rollup rows kept 48 hours at minute resolution, 90 days at hour
resolution — declares a TUPLE of them, each narrowed by its own ``where``::

    retention = (
        Retention(keep=timedelta(hours=48), where=Q(bucket="minute")),
        Retention(keep=timedelta(days=90), where=Q(bucket="hour")),
    )

Each rule is swept on its own; a row a rule does not reach is kept by it.
An append-only table (``Meta.append_only``) may declare a retention too: its
trigger then lets a DELETE through only for a row PAST a rule of it — the
rules are written into the trigger (:func:`delete_passage`: the row's column
before the database's ``now()`` less the window, and the rule's ``where``),
so no session, whatever it sets, deletes a row inside its window — and only
with :data:`~hyperdjango.table_triggers.RETENTION_SWEEP_SETTING` on, which the
sweeper turns on around its own DELETE, in its own transaction. Every other
DELETE and every UPDATE is still refused. The window is fixed when the
trigger is installed, so such a table's ``keep`` is a ``timedelta`` (a
callable is refused at import), and the database's clock decides what has
expired: a sweep given a ``now`` past it deletes no row the trigger would
refuse.

A table whose rows carry their own end —
a session, a cache entry, an idempotency key — declares
``Retention.at_expiry("expires_at")``: a row goes once that moment has
passed, with no window after it. ``field`` names the timestamp column
(``created_at`` by default), ``where`` narrows the rows the window applies to
(a ``Q`` over the table's own columns, compiled once at class creation), and
``batch`` bounds one DELETE. The declaration is checked when the class is
built: a column the table does not have, a condition with no SQL spelling, or
a table whose ``Meta.write_authority`` does not name this module as one of its
writers, is refused at import.

:func:`add_retention_sweep` declares ONE schedule on an application's job
queue (``hyperdjango.jobs.queue.JobQueue``), fired once per tick across every
process; :func:`add_retention_sweep_in_process` adds the same pass to a
per-process ``TaskScheduler`` + ``TaskQueue``, for an application with no job
queue. Either way the pass walks every declared model: each pass deletes in
batches (``DELETE … WHERE ctid IN (SELECT ctid … LIMIT batch)``, so each
statement holds a bounded set of row locks), at most ``max_batches`` per model
per tick so one huge backlog cannot monopolise a tick, and counts what it
removed in ``hyperdjango_retention_rows_deleted_total{table}``. :func:`purge`
is the same batched delete as a verb, for a window that is not one per table
(an organization's plan decides how long its rows live).
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from hyperdjango.clock import utc_now
from hyperdjango.constraints import compile_condition
from hyperdjango.database import Database, get_db
from hyperdjango.db.pgzig_connection import is_undefined_table
from hyperdjango.expressions import Q
from hyperdjango.logging import logger
from hyperdjango.queueing import Queue
from hyperdjango.sqlident import qi
from hyperdjango.table_triggers import RETENTION_SWEEP_SETTING
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.write_authority import WriteAuthorityError

# Lazy: the job is the engine's, which a model module declaring a retention
# must not load -- nor the in-process task queue, which only an application
# adding the in-process sweep runs.
lazy from hyperdjango.retention_jobs import RetentionSweep
lazy from hyperdjango.tasks import TaskQueue, TaskScheduler, task

__all__ = [
    "Retention",
    "RetentionPass",
    "add_retention_sweep",
    "add_retention_sweep_in_process",
    "declares_retention",
    "delete_passage",
    "expire",
    "purge",
    "retained_models",
    "sweep_retention",
]

#: The schedule's name in ``jorb_schedule``: the same in every process, so a
#: declaration from any of them is the one row, fired once per tick.
SWEEP_JOB_NAME = "hyperdjango.retention.sweep"


def _refuse_window(window: timedelta, expiry: bool, where: str) -> None:
    """A window keeps rows for a positive time; an expiry for none or more.

    A zero window on a creation timestamp would delete every row the moment
    it is written, so it is refused; on an expiry column zero is the point —
    the row has said when it ends.
    """
    if expiry:
        if window < timedelta(0):
            raise ValueError(
                f"{where}: the grace after an expiry is zero or more, got {window!r}"
            )
    elif window <= timedelta(0):
        raise ValueError(
            f"{where}: the window read {window!r}; a window keeps rows for a "
            "positive time"
        )


@dataclass(frozen=True, slots=True)
class Retention:
    """How long a table's rows live: ``keep`` past their ``field`` timestamp.

    ``expiry`` says ``field`` is the moment each row ends rather than the
    moment it began: ``keep`` is then the grace after that moment, and zero is
    allowed. :meth:`at_expiry` builds that form.
    """

    keep: timedelta | Callable[[], timedelta]
    field: str = "created_at"
    where: Q | None = None
    batch: int = 5000
    expiry: bool = False

    def __post_init__(self) -> None:
        if self.batch < 1:
            raise ValueError(f"Retention(batch={self.batch}): a batch deletes >= 1 row")
        if isinstance(self.keep, timedelta):
            _refuse_window(self.keep, self.expiry, f"Retention(keep={self.keep!r})")

    @classmethod
    def at_expiry(
        cls,
        field: str = "expires_at",
        *,
        grace: timedelta = timedelta(0),
        where: Q | None = None,
        batch: int = 5000,
    ) -> Retention:
        """Rows go once their ``field`` — when each row ends — has passed.

        ``grace`` keeps them that much longer. A NULL ``field`` never ends.
        """
        return cls(keep=grace, field=field, where=where, batch=batch, expiry=True)


@dataclass(frozen=True, slots=True)
class _Bound:
    """A declaration resolved against its table."""

    model_name: str
    table: str
    column: str
    condition_sql: str | None
    retention: Retention
    #: The table is append-only: its DELETE passes the trigger only with the
    #: sweep setting on, and only for a row past a rule (:func:`delete_passage`).
    guarded: bool = False
    #: ``condition_sql`` over the trigger's ``old`` row.
    old_condition_sql: str | None = None

    def window(self) -> timedelta:
        keep = self.retention.keep
        window = keep if isinstance(keep, timedelta) else keep()
        _refuse_window(
            window, self.retention.expiry, f"{self.model_name} Meta.retention"
        )
        return window


@dataclass(frozen=True, slots=True)
class RetentionPass:
    """What one sweep removed, table by table."""

    deleted: dict[str, int] = field(default_factory=dict)
    #: Tables that still had rows past their window when the pass stopped at
    #: ``max_batches``; the next tick continues them.
    unfinished: tuple[str, ...] = ()

    @property
    def total(self) -> int:
        return sum(self.deleted.values())


_rows_deleted = _tel_metrics.CounterVec(
    "hyperdjango_retention_rows_deleted_total",
    "Rows the retention sweeper deleted, by table",
    ["table"],
)

#: table -> its resolved rules. Written at class creation (import time).
_RETAINED: dict[str, tuple[_Bound, ...]] = {}


def _this_module():
    return sys.modules[__name__]


def _check_authority(model: type, where: str) -> None:
    authority = model._meta.write_authority
    if authority is not None and not authority.admits(_this_module()):
        raise WriteAuthorityError(
            f"{where}: the table has one set of writers ({authority.label}); a "
            "table whose rows expire names 'hyperdjango.retention' among them"
        )


def _condition(
    model: type, where_q: Q | None, where: str, alias: str | None = None
) -> str | None:
    if where_q is None:
        return None
    meta = model._meta
    columns = frozenset(meta.fields) | frozenset(meta.sti_child_fields)
    return compile_condition(where_q, columns, where, alias)


def _interval_sql(window: timedelta) -> str:
    """``window`` as an interval literal of whole seconds and microseconds —
    never days, which a session's time zone would stretch across a DST
    change."""
    micros = window // timedelta(microseconds=1)
    seconds, rest = divmod(micros, 1_000_000)
    return f"interval '{seconds} seconds {rest} microseconds'"


def _expired_sql(bound: _Bound, alias: str | None) -> str:
    """A row of ``bound``'s table is past this rule, by the database's clock
    (``now()``): its column before now less the window, and the rule's
    ``where``. Over ``alias``'s row, or bare."""
    keep = bound.retention.keep
    if not isinstance(keep, timedelta):
        raise TypeError(
            f"{bound.model_name} Meta.retention: a window written into SQL is a "
            "timedelta, not a callable"
        )
    column = qi(bound.column) if alias is None else f"{alias}.{qi(bound.column)}"
    sql = f"{column} < now() - {_interval_sql(keep)}"
    condition = bound.condition_sql if alias is None else bound.old_condition_sql
    return sql if condition is None else f"{sql} AND ({condition})"


def delete_passage(table: str, alias: str | None = "old") -> str | None:
    """The rows of append-only ``table`` a DELETE may remove: past one of its
    retention rules by the database's clock, as SQL over ``alias``'s row
    (``old`` in its trigger; ``None`` bare, for the sweeper's own read).
    ``None`` when the table declares no retention — no row ever goes."""
    bounds = _RETAINED.get(table, ())
    if not bounds:
        return None
    return " OR ".join(f"({_expired_sql(bound, alias)})" for bound in bounds)


def register_retention(model: type, meta: type | None) -> None:
    """Resolve the ``Meta.retention`` ``model`` declares, at class creation."""
    # dynamic-attr: optional ``retention`` declaration on the user-defined Meta class
    declared = getattr(meta, "retention", None)
    if declared is None:
        return
    where = f"{model.__name__}.Meta.retention"
    rules = declared if isinstance(declared, tuple) else (declared,)
    if not rules:
        raise TypeError(f"{where} is an empty tuple; declare at least one Retention")
    table = model._meta.table
    bounds: list[_Bound] = []
    for rule in rules:
        if not isinstance(rule, Retention):
            raise TypeError(
                f"{where} is a Retention(...) or a tuple of them, got "
                f"{type(rule).__name__}: {rule!r}"
            )
        if rule.field not in model._meta.fields:
            raise TypeError(f"{where}: {rule.field!r} is not a column of {table!r}")
        guarded = model._meta.append_only
        if guarded and not isinstance(rule.keep, timedelta):
            raise TypeError(
                f"{where}: an append-only table's trigger fixes its window when "
                "it is installed; keep is a timedelta, not a callable"
            )
        bounds.append(
            _Bound(
                model_name=model.__name__,
                table=table,
                column=rule.field,
                condition_sql=_condition(model, rule.where, where),
                retention=rule,
                guarded=guarded,
                old_condition_sql=_condition(model, rule.where, where, "old"),
            )
        )
    if len(bounds) > 1 and any(bound.condition_sql is None for bound in bounds):
        raise TypeError(
            f"{where}: with several rules each names the rows it keeps (where=Q(...)); "
            "a rule without one reaches every row and overrules the rest"
        )
    _check_authority(model, where)
    _RETAINED[table] = tuple(bounds)


def declares_retention(table: str) -> bool:
    """Whether ``table``'s model declares a ``Meta.retention``."""
    return table in _RETAINED


def retained_models() -> dict[str, tuple[Retention, ...]]:
    """Every table that declares a retention, with its rules."""
    return {
        table: tuple(bound.retention for bound in bounds)
        for table, bounds in _RETAINED.items()
    }


def _delete_sql(
    table: str,
    column: str,
    condition_sql: str | None,
    batch: int,
    guarded: bool = False,
) -> str:
    name = qi(table)
    narrowed = "" if condition_sql is None else f" AND ({condition_sql})"
    if guarded:
        # The trigger's own passage: a batch never reaches a row the trigger
        # would refuse, so it never aborts on one.
        narrowed += f" AND ({delete_passage(table, None)})"
    return (
        f"DELETE FROM {name} WHERE ctid IN (SELECT ctid FROM {name} "
        f"WHERE {qi(column)} < $1{narrowed} LIMIT {batch})"
    )


async def _delete_one(db: Database, sql: str, cutoff: datetime, guarded: bool) -> int:
    """One batch. On an append-only table (``guarded``) the DELETE runs in
    its own transaction with the sweep setting on — the one DELETE its
    trigger lets through, for rows past a rule
    (:func:`~hyperdjango.table_triggers.append_only_trigger`) — and off again before that transaction goes on, so an enclosing
    caller's transaction is never left able to delete."""
    if not guarded:
        return await db.execute(sql, cutoff)
    async with db.transaction():
        await db.execute(_SWEEP_ON)
        removed = await db.execute(sql, cutoff)
        await db.execute(_SWEEP_OFF)
    return removed


_SWEEP_ON = f"SELECT set_config('{RETENTION_SWEEP_SETTING}', 'on', true)"
_SWEEP_OFF = f"SELECT set_config('{RETENTION_SWEEP_SETTING}', '', true)"


async def _delete_batches(
    db: Database,
    sql: str,
    cutoff: datetime,
    batch: int,
    max_batches: int | None,
    guarded: bool = False,
) -> tuple[int, bool]:
    """Run ``sql`` until a batch comes back short. Returns (rows, finished)."""
    deleted = 0
    rounds = 0
    while max_batches is None or rounds < max_batches:
        removed = await _delete_one(db, sql, cutoff, guarded)
        rounds += 1
        deleted += removed
        if removed < batch:
            return deleted, True
    return deleted, False


async def purge(
    model: type,
    *,
    before: datetime,
    field: str = "created_at",
    where: Q | None = None,
    batch: int = 5000,
    max_batches: int | None = None,
    db: Database | None = None,
) -> int:
    """Delete ``model``'s rows whose ``field`` is before ``before``, in batches.

    ``where`` narrows the rows (a ``Q`` over the table's columns). Each
    statement deletes at most ``batch`` rows; ``max_batches`` stops after that
    many (None: until none are left). Returns how many rows went. A table
    whose ``Meta.write_authority`` does not name this module is refused.
    """
    if before.tzinfo is None:
        raise ValueError("purge(before=...) takes an aware datetime")
    if batch < 1:
        raise ValueError(f"purge(batch={batch}): a batch deletes >= 1 row")
    label = f"retention.purge({model.__name__})"
    _check_authority(model, label)
    table = model._meta.table
    if field not in model._meta.fields:
        raise TypeError(f"{label}: {field!r} is not a column of {table!r}")
    guarded = model._meta.append_only and declares_retention(table)
    sql = _delete_sql(table, field, _condition(model, where, label), batch, guarded)
    deleted, _finished = await _delete_batches(
        db if db is not None else get_db(),
        sql,
        before,
        batch,
        max_batches,
        guarded,
    )
    if deleted:
        _rows_deleted.inc_tuple((table,), deleted)
    return deleted


async def expire(
    model: type,
    *,
    now: datetime | None = None,
    max_batches: int | None = None,
    db: Database | None = None,
) -> int:
    """Delete ``model``'s rows past its declared ``Meta.retention``, now.

    The sweeper's pass for one table (every rule it declares), for a caller
    that owns the moment — an operator command, a store trimming itself, a
    test. Returns how many rows went. A model that declares no retention is
    refused by name.
    """
    bounds = _RETAINED.get(model._meta.table, ())
    if not bounds or bounds[0].model_name != model.__name__:
        raise TypeError(
            f"retention.expire({model.__name__}): the model declares no Meta.retention"
        )
    moment = now if now is not None else utc_now()
    target = db if db is not None else get_db()
    deleted = 0
    for bound in bounds:
        removed, _finished = await _sweep_rule(target, bound, moment, max_batches)
        deleted += removed
    if deleted:
        _rows_deleted.inc_tuple((bounds[0].table,), deleted)
    return deleted


async def _sweep_rule(
    target: Database, bound: _Bound, moment: datetime, max_batches: int | None
) -> tuple[int, bool]:
    """One rule's pass: ``(rows deleted, finished)``."""
    sql = _delete_sql(
        bound.table,
        bound.column,
        bound.condition_sql,
        bound.retention.batch,
        bound.guarded,
    )
    return await _delete_batches(
        target,
        sql,
        moment - bound.window(),
        bound.retention.batch,
        max_batches,
        bound.guarded,
    )


async def sweep_retention(
    *,
    now: datetime | None = None,
    max_batches: int | None = 20,
    db: Database | None = None,
) -> RetentionPass:
    """Delete every declared table's rows past its window, once.

    At most ``max_batches`` batches per table (None: until done); a table
    left with rows past its window is named in ``unfinished``. A declared
    table this database does not have is skipped: every imported model with
    a declaration is registered, and an application that never provisioned
    the platform's security log, say, has no rows of it to expire. Any other
    failure of one table is logged and does not stop the others.
    """
    moment = now if now is not None else utc_now()
    target = db if db is not None else get_db()
    deleted: dict[str, int] = {}
    unfinished: list[str] = []
    for table, bounds in list(_RETAINED.items()):
        removed = 0
        finished = True
        try:
            for bound in bounds:
                gone, done = await _sweep_rule(target, bound, moment, max_batches)
                removed += gone
                finished = finished and done
        # One table's failure (a window callable that raised, a lock timeout)
        # must not keep every other table's rows forever; it is logged with
        # its table and the next tick retries it. A table this database was
        # never given holds nothing to expire and is passed over quietly.
        # blind-except: isolate one table's failure within the sweep.
        except Exception as err:
            if is_undefined_table(err):
                continue
            logger.warning(
                "retention sweep of {table} failed: {err!r}", table=table, err=err
            )
            continue
        if removed:
            deleted[table] = removed
            _rows_deleted.inc_tuple((table,), removed)
        if not finished:
            unfinished.append(table)
    return RetentionPass(deleted=deleted, unfinished=tuple(unfinished))


def add_retention_sweep(
    queue: Queue, *, every_seconds: float = 3600.0, max_batches: int = 20
) -> str:
    """Declare the one retention schedule on ``queue`` (a job queue), every
    ``every_seconds`` seconds -- any positive interval (the name the job
    queue's own ``schedule(every_seconds=)`` uses).

    Fired once per tick across every process running the queue, as a
    durable, idempotent job (:class:`~hyperdjango.retention_jobs.RetentionSweep`):
    a pass that runs long is not fired again beside itself (the schedule's
    ``max_active_runs`` is one). Returns the schedule's name.

    An application with no job queue runs the same sweep on its own
    scheduler: :func:`add_retention_sweep_in_process`.
    """
    return queue.schedule(
        RetentionSweep,
        every_seconds=every_seconds,
        name=SWEEP_JOB_NAME,
        kwargs={"max_batches": max_batches},
        description="every Meta.retention, in bounded batches",
    )


async def _sweep_in_process(max_batches: int) -> None:
    """One retention pass on an in-process task queue (the job queue's
    :class:`~hyperdjango.retention_jobs.RetentionSweep`, without the job)."""
    result = await sweep_retention(max_batches=max_batches)
    if result.total:
        logger.info(
            "retention sweep removed {n} rows: {detail}",
            n=result.total,
            detail=result.deleted,
        )


def add_retention_sweep_in_process(
    scheduler: TaskScheduler,
    queue: TaskQueue,
    *,
    every_seconds: float = 3600.0,
    max_batches: int = 20,
) -> str:
    """Add the retention sweep to ``scheduler``, run on ``queue`` -- this
    process's own scheduler and task queue (``hyperdjango.tasks``), for an
    application with no job queue -- every ``every_seconds`` seconds. Returns the
    schedule's id on that scheduler.

    A second function rather than :func:`add_retention_sweep` taking either
    kind of queue, because the two say different things and the name is
    where a reader sees it: the job-queue form fires ONCE per tick across
    every process, as a durable job; this one fires in EVERY process that
    adds it, each tick, on its in-memory queue -- harmless for a batched
    delete of what is past its window (running it twice is running it once),
    and exactly what a single-process application has. The scheduler is the
    caller's: one that runs in several processes says so itself
    (``TaskScheduler(per_process=True)``), or the doctor refuses it. A pass
    that runs long is not started again beside itself (``max_active_runs=1``).
    """
    return scheduler.add(
        task(_sweep_in_process, queue=queue),
        every_seconds=every_seconds,
        kwargs={"max_batches": max_batches},
        max_active_runs=1,
        tenant=None,
        name=SWEEP_JOB_NAME,
    )
