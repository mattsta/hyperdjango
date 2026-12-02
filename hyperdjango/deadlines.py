"""Deadlines: a durable ledger of instants at which something must happen.

An acknowledgement timeout, an escalation step, a snooze's end, a heartbeat
that did not arrive: each is a moment after which a piece of the system must
act, whether or not the process that set it is still alive, and exactly once
however many processes are watching. An in-memory timer is none of those, and
a periodic scan of "every open thing whose time has passed" is an unbounded
read that races the writes it scans. This module is the ledger instead:

* :func:`schedule` writes one row — ``(kind, subject, seq)`` and its
  ``due_at`` — on the caller's database handle, so inside the caller's
  transaction it appears at COMMIT and is gone on ROLLBACK. The key is
  unique: scheduling the same deadline twice is one row (the answer says
  whether this call made it).
* :func:`cancel` marks a subject's queued rows cancelled (an
  acknowledgement cancelling its timeout), never waiting on a row being
  fired — that fire's handler reads the subject's state instead.
* :func:`run_due` fires what is due by a BOUND instant (``at``, default the
  platform clock ``hyperdjango.clock.utc_now`` — never the database's
  ``now()``, so a test that moves the clock or names the instant moves the
  firing). Each row is claimed with ``FOR UPDATE SKIP LOCKED`` and fired in
  the SAME transaction its claim holds: the kind's handler runs inside it (in
  a savepoint) and the row is marked fired before COMMIT. A process that dies
  mid-fire rolls both back and another process fires it; two processes never
  fire one row. So a handler's database effects happen exactly once; an
  external effect must be enqueued from the handler onto a job queue (it
  rides the same transaction) — never performed inline.
* A handler that raises has its savepoint rolled back and the attempt
  recorded: the row is due again after its kind's backoff, and DEAD_LETTERED (with
  the error) once its attempts are spent — never silently dropped.
* :class:`DeadlineSweeper` is the runner: its own platform thread, one event
  loop, :func:`run_due` every ``interval_seconds`` (at once again while a
  batch came back full), on the application's shutdown path. Its
  :meth:`~DeadlineSweeper.is_running` is a readiness check that is true from
  the moment it starts. A process claims only the kinds it has registered
  (:func:`register_deadline_kind`), so two applications sharing a database
  never fire each other's rows.
* Every kind names its ONE runner (``DeadlineKind.runner``): the sweeper's
  (:data:`SWEEPER_RUNNER`, the default) or another loop's -- the job engine's
  monitor fires its own SLA, run-timeout and freshness kinds under its own
  name. :func:`run_due` claims only the kinds of the runner it is called for,
  so in a process that runs a sweeper beside a job queue's housekeeping each
  kind has one runner, and each runner's readiness, failures and lag describe
  one set of rows.

A row runs inside the tenant it was scheduled under (as a job does).
Fired, cancelled and dead-lettered rows are deleted by the retention sweep
:data:`KEEP_SETTLED` after they settled.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import ClassVar

from hyperdjango import deadletters
from hyperdjango.audit import Actor, EntityRef
from hyperdjango.backoff import exponential
from hyperdjango.clock import utc_now
from hyperdjango.constraints import Check
from hyperdjango.database import Database
from hyperdjango.deadletters import (
    MAX_BATCH,
    ListOrder,
    RetryOutcome,
    outcome_of,
    states_of,
)
from hyperdjango.enums import Enum
from hyperdjango.expressions import Q
from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Index, Model
from hyperdjango.periodic import PeriodicPass
from hyperdjango.retention import Retention
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.carry import TRACEPARENT_MAX, carried, continue_in
from hyperdjango.telemetry.tracing import Tracer
from hyperdjango.tenancy import (
    TenantColumns,
    TenantKind,
    TenantRef,
    context_in_tenant,
    get_tenant,
)
from hyperdjango.types import JSONValue

# Named only by DeadlineSweeper.install's annotation and call; the application
# module imports this one, so the import is deferred.
lazy from hyperdjango.app import HyperApp

__all__ = [
    "DEADLINE_SWEEPER_READINESS",
    "SWEEPER_RUNNER",
    "delete_tenant_deadlines",
    "KEEP_SETTLED",
    "Deadline",
    "DeadlineKind",
    "DeadlineState",
    "DeadlineSweeper",
    "Due",
    "SweepReport",
    "UnknownDeadlineKind",
    "cancel",
    "DeadlineDeadLetters",
    "next_seq",
    "register_deadline_kind",
    "registered_kinds",
    "reschedule",
    "run_due",
    "schedule",
]

#: The readiness check a sweeper installed with :meth:`DeadlineSweeper.install`
#: is reported under -- the platform's one name, so an application never spells
#: it (as ``channel_layer`` for the channel layer).
DEADLINE_SWEEPER_READINESS = "deadline_sweeper"

#: The runner a kind is fired by unless it names another: :class:`DeadlineSweeper`
#: (and :func:`run_due` called without ``runner=``).
SWEEPER_RUNNER = "deadline_sweeper"

KIND_MAX = 64
SUBJECT_TYPE_MAX = 64
ERROR_MAX = 2000
KEEP_SETTLED = timedelta(days=7)
"""How long a fired, cancelled or dead-lettered row is kept before retention."""
BACKOFF_MAX = timedelta(days=1)
"""The longest a failed attempt waits before the next."""


class DeadlineState(Enum):
    QUEUED = deadletters.QUEUED
    FIRED = "fired"
    CANCELLED = "cancelled"
    DEAD_LETTERED = deadletters.DEAD_LETTERED


_SETTLED = [
    DeadlineState.FIRED.value,
    DeadlineState.CANCELLED.value,
    DeadlineState.DEAD_LETTERED.value,
]


class Deadline(TimestampMixin, Model):
    """One instant at which ``kind``'s handler must run for ``subject``.

    ``seq`` tells apart the deadlines one subject has over its life (an
    incident's first and second escalation steps); ``(kind, subject_type,
    subject_id, seq)`` is unique, which is what makes :func:`schedule`
    idempotent.
    """

    class Meta:
        table = "hyper_deadlines"
        write_authority = ("hyperdjango.deadlines", "hyperdjango.retention")
        unique_together = [("kind", "subject_type", "subject_id", "seq")]
        indexes = [
            Index(fields=("state", "due_at", "id"), name="idx_hyper_deadlines_due"),
            Index(
                fields=("subject_type", "subject_id"),
                name="idx_hyper_deadlines_subject",
            ),
            # A tenant's purge (delete_tenant_deadlines) finds its rows here.
            Index(
                fields=("tenant_kind", "tenant_id"),
                name="idx_hyper_deadlines_tenant",
                where="tenant_id IS NOT NULL",
            ),
        ]
        constraints = [
            # A tenant is a kind AND an id or neither (TenantColumns).
            Check(
                "hyper_deadlines_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]
        retention = Retention(
            keep=KEEP_SETTLED, field="updated_at", where=Q(state__in=_SETTLED)
        )

    id: int = Field(primary_key=True, auto=True)
    kind: str = Field(min_length=1, max_length=KIND_MAX)
    subject_type: str = Field(min_length=1, max_length=SUBJECT_TYPE_MAX)
    subject_id: int = Field(big=True)
    seq: int = Field(default=0, ge=0, big=True)
    due_at: datetime = Field()
    """When it is next due — a retry moves it on by the kind's backoff."""
    first_due_at: datetime = Field()
    """When it was first due: :func:`schedule`'s instant, which no retry
    moves — how late a fire was is measured from here."""
    state: DeadlineState = Field(default=DeadlineState.QUEUED)
    attempts: int = Field(default=0, ge=0)
    fired_at: datetime | None = Field(default=None)
    last_error: str = Field(default="", max_length=ERROR_MAX)
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant it was scheduled under names; NULL for a
    deadline scheduled in no tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant it was scheduled under, in the id space tenant_kind names."""
    tenant_hierarchy: list[int] = Field(
        default_factory=list,
        db_type="BIGINT[]",
        db_default=DatabaseDefault("'{}'"),
    )
    """That tenant's ancestor chain (TenantRef.hierarchy); empty when none."""
    tenant_slug: str = Field(default="")
    """The name the scheduling request reached the tenant by; a label only."""
    trace: str = Field(default="", max_length=TRACEPARENT_MAX)
    """The span that scheduled it, as a ``traceparent`` ("" with none): its
    fire runs as that span's child (``telemetry.carry``)."""


def _tenant_params() -> tuple[str | None, int | None, list[int], str]:
    """The scheduling code's tenant as the row's four columns."""
    return TenantColumns.of(get_tenant()).as_params()


@dataclass(frozen=True, slots=True)
class Due:
    """What a handler is told: which deadline fired, and at what instant."""

    id: int
    kind: str
    subject: EntityRef
    seq: int
    due_at: datetime
    """When this attempt was due (a retry's instant after the first)."""
    first_due_at: datetime
    """When the deadline was first due — what a fire's lateness is measured
    from, whatever retries came between."""
    at: datetime
    attempts: int
    """Attempts before this one."""


type DeadlineHandler = Callable[[Due, Database], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class DeadlineKind:
    """A kind of deadline and what firing one does.

    ``handler(due, db)`` runs inside the fire's transaction on ``db``; its
    database writes commit with the row's FIRED, or roll back with it.
    ``max_attempts`` attempts that raise make the row DEAD_LETTERED; between them
    the row waits ``retry_delay`` doubled per attempt (at most
    :data:`BACKOFF_MAX`).

    ``runner`` is the one loop that fires this kind (:func:`run_due`'s
    ``runner=``): :data:`SWEEPER_RUNNER` -- an application's
    :class:`DeadlineSweeper` -- unless the kind belongs to another loop, as the
    job engine's kinds belong to its monitor.
    """

    name: str
    handler: DeadlineHandler
    max_attempts: int = 5
    retry_delay: timedelta = timedelta(seconds=30)
    runner: str = SWEEPER_RUNNER

    def __post_init__(self) -> None:
        if not 1 <= len(self.name) <= KIND_MAX:
            raise ValueError(f"a deadline kind is 1 to {KIND_MAX} characters")
        if self.max_attempts < 1:
            raise ValueError("a deadline kind makes at least one attempt")
        if self.retry_delay <= timedelta(0):
            raise ValueError("a retry waits a positive time")
        if not self.runner:
            raise ValueError("a deadline kind names the runner that fires it")

    def backoff(self, attempts: int) -> timedelta:
        """How long a row waits after its ``attempts``-th failed attempt."""
        return timedelta(
            seconds=exponential(
                attempts,
                first=self.retry_delay.total_seconds(),
                cap=BACKOFF_MAX.total_seconds(),
            )
        )


class UnknownDeadlineKind(LookupError):
    """A deadline scheduled for a kind this process has not registered."""


_KINDS: Registry[str, DeadlineKind] = Registry(
    subject="deadline kind", call="register_deadline_kind"
)


def register_deadline_kind(
    kind: DeadlineKind, *, replace: bool = False
) -> DeadlineKind:
    """Make ``kind`` schedulable and firable in this process."""
    return _KINDS.register(kind.name, kind, replace=replace)


def registered_kinds(runner: str = SWEEPER_RUNNER) -> list[str]:
    """The names of the kinds ``runner`` fires in this process, sorted."""
    return sorted(
        name for name, kind in _KINDS.snapshot().items() if kind.runner == runner
    )


@dataclass(frozen=True, slots=True)
class SweepReport:
    """What one :func:`run_due` did."""

    at: datetime
    fired: int
    retried: int
    dead_lettered: int
    lag: timedelta
    """How long the oldest row due at ``at`` had been due when the sweep began
    (zero when none was)."""

    @property
    def handled(self) -> int:
        return self.fired + self.retried + self.dead_lettered


_fired_total = _tel_metrics.CounterVec(
    "hyperdjango_deadlines_total",
    "Deadline attempts, by kind and outcome (fired, retried, dead_lettered).",
    label_names=("kind", "outcome"),
)
_sweeps_failed = _tel_metrics.Counter(
    "hyperdjango_deadlines_sweeps_failed_total",
    "Sweeps that raised (database unreachable, a schema error): nothing fired.",
)
_lag_seconds = _tel_metrics.GaugeVec(
    "hyperdjango_deadlines_lag_seconds",
    "How long the oldest due deadline had waited when the runner's last sweep "
    "began, by runner.",
    label_names=("runner",),
)


def _aware(value: datetime, what: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} must be an aware instant, got naive {value!r}")
    return value


_TRACER = Tracer("hyperdjango.deadlines")

_INSERT_SQL = (
    "INSERT INTO hyper_deadlines (kind, subject_type, subject_id, seq, due_at, "
    "first_due_at, state, attempts, last_error, tenant_kind, tenant_id, "
    "tenant_hierarchy, tenant_slug, trace, created_at, updated_at) "
    "VALUES ($1, $2, $3, $4, $5, $5, 'queued', 0, '', $6, $7, $8, $9, $11, $10, "
    "$10) "
    "ON CONFLICT (kind, subject_type, subject_id, seq) DO NOTHING RETURNING id"
)


async def schedule(
    kind: str,
    subject: EntityRef,
    due_at: datetime,
    *,
    seq: int = 0,
    db: Database,
) -> bool:
    """Write the deadline ``(kind, subject, seq)`` due at ``due_at`` on ``db``
    (inside the caller's transaction when one is open); False when it already
    existed — the row is not changed."""
    if _KINDS.get(kind) is None:
        raise UnknownDeadlineKind(f"no deadline kind {kind!r} is registered")
    if seq < 0:
        raise ValueError(f"a deadline's seq is zero or more, got {seq}")
    made = await db.query_val(
        _INSERT_SQL,
        kind,
        subject.type,
        subject.int_id,
        seq,
        _aware(due_at, "due_at"),
        *_tenant_params(),
        utc_now(),
        carried(),
    )
    return made is not None


_NEXT_SEQ_SQL = (
    "SELECT COALESCE(max(seq), -1) + 1 FROM hyper_deadlines "
    "WHERE kind = $1 AND subject_type = $2 AND subject_id = $3"
)


async def next_seq(kind: str, subject: EntityRef, *, db: Database) -> int:
    """The first ``seq`` ``subject`` has never used for ``kind``: what
    :func:`schedule` is given to arm a deadline the subject had before (a
    timer started again) as a new row rather than the settled one. Read on
    ``db`` -- inside the caller's transaction when one is open, where the
    caller's own lock on its subject keeps it the next."""
    seq: int = await db.query_val(_NEXT_SEQ_SQL, kind, subject.type, subject.int_id)
    return seq


_DELETE_TENANT_SQL = (
    "DELETE FROM hyper_deadlines WHERE tenant_kind = $1 AND tenant_id = $2"
)


async def delete_tenant_deadlines(tenant: TenantRef, *, db: Database) -> int:
    """Every deadline scheduled under ``tenant`` (queued or settled) — a
    tenant's purge: its subjects are gone, so nothing may fire for them.
    Matched by kind AND id: an organization's id and a plain tenant's are
    different id spaces. How many."""
    return int(
        await db.execute(_DELETE_TENANT_SQL, tenant.kind.value, tenant.tenant_id) or 0
    )


_CANCEL_SQL = (
    "UPDATE hyper_deadlines SET state = 'cancelled', updated_at = $4 "
    "WHERE id IN (SELECT id FROM hyper_deadlines WHERE kind = $1 "
    "AND subject_type = $2 AND subject_id = $3 AND state = 'queued'{seq} "
    "FOR UPDATE SKIP LOCKED)"
)


async def cancel(
    kind: str, subject: EntityRef, *, seq: int | None = None, db: Database
) -> int:
    """Cancel ``subject``'s pending ``kind`` deadlines (only ``seq`` when
    given); how many.

    Never waits: a row a sweep is firing at this moment is locked by that
    fire and skipped — it is not queued to anyone else, and its handler
    decides from the subject's state, which the caller's transaction is
    changing. So a caller holding its subject's lock (an acknowledgement)
    and a fire taking the same lock can never wait on each other here.
    """
    if seq is None:
        return await db.execute(
            _CANCEL_SQL.format(seq=""), kind, subject.type, subject.int_id, utc_now()
        )
    return await db.execute(
        _CANCEL_SQL.format(seq=" AND seq = $5"),
        kind,
        subject.type,
        subject.int_id,
        utc_now(),
        seq,
    )


_RESCHEDULE_SQL = (
    "UPDATE hyper_deadlines SET seq = $4, due_at = $5, first_due_at = $5, "
    "attempts = 0, last_error = '', trace = $7, updated_at = $6 "
    "WHERE id = (SELECT id FROM hyper_deadlines WHERE kind = $1 "
    "AND subject_type = $2 AND subject_id = $3 AND state = 'queued' "
    "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id"
)


async def reschedule(
    kind: str,
    subject: EntityRef,
    due_at: datetime,
    *,
    seq: int,
    db: Database,
) -> None:
    """Move ``subject``'s pending ``kind`` deadline to ``due_at`` under ``seq``
    in place — what :func:`cancel` then :func:`schedule` would leave queued,
    without a cancelled row per move. With none queued (or the one queued
    being fired at this moment — skipped, never waited on, as :func:`cancel`
    skips it) the deadline is scheduled anew.

    For a subject with at most one queued deadline of ``kind`` (a timer
    re-armed by each check-in); ``seq`` is one the subject never used."""
    if _KINDS.get(kind) is None:
        raise UnknownDeadlineKind(f"no deadline kind {kind!r} is registered")
    if seq < 0:
        raise ValueError(f"a deadline's seq is zero or more, got {seq}")
    when = _aware(due_at, "due_at")
    moved = await db.query_val(
        _RESCHEDULE_SQL,
        kind,
        subject.type,
        subject.int_id,
        seq,
        when,
        utc_now(),
        carried(),
    )
    if moved is None:
        await schedule(kind, subject, when, seq=seq, db=db)


#: The dead letters among $1 (None: any) of kind $2 (None: any).
_DEAD_LETTER_WHERE = (
    "state = 'dead_lettered' "
    "AND ($1::bigint[] IS NULL OR id = ANY($1::bigint[])) "
    "AND ($2::text IS NULL OR kind = $2::text)"
)
_RETRY_DEAD_LETTERS_SQL = (
    "UPDATE hyper_deadlines SET state = 'queued', due_at = $3, attempts = 0, "
    f"updated_at = $3 WHERE {_DEAD_LETTER_WHERE} RETURNING id"
)
_DEAD_LETTER_IDS_SQL = (
    f"SELECT id FROM hyper_deadlines WHERE {_DEAD_LETTER_WHERE} ORDER BY id LIMIT $3"
)


@dataclass(frozen=True, slots=True)
class DeadlineDeadLetters:
    """The ledger's dead letters on ``db`` (``deadletters.DeadLetters``): the
    deadlines whose handler failed on every attempt their kind allows, of a
    ``kind`` (``of``), newest first. Retention deletes them
    :data:`KEEP_SETTLED` after they were dead-lettered. A retry re-arms them
    due now with their kind's full attempt budget again (the last error kept
    until the next attempt replaces it); the next sweep fires them."""

    FILTER: ClassVar[str] = "kind"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "deadline"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.DEADLINES
    )

    db: Database

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[Deadline]:
        chosen = Deadline.objects.using(self.db).filter(
            state=DeadlineState.DEAD_LETTERED
        )
        if of is not None:
            chosen = chosen.filter(kind=of)
        return await chosen.order_by("-updated_at", "-id").limit(limit).all()

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        if dry_run:
            rows = await self.db.query(_DEAD_LETTER_IDS_SQL, asked, of, MAX_BATCH)
        else:
            rows = await self.db.query(_RETRY_DEAD_LETTERS_SQL, asked, of, utc_now())
        taken = [int(r["id"]) for r in rows]
        states = await states_of(self.db, Deadline._meta.table, asked)
        if taken and not dry_run:
            logger.info(
                "deadlines {ids} re-armed by actor {actor} ({via})",
                ids=sorted(taken),
                actor=actor.id,
                via=actor.via,
            )
        if not dry_run:
            await deadletters.count_requeued(self.SUBSYSTEM, len(taken), self.db)
        return outcome_of(asked, taken, states, noun=self.NOUN, dry_run=dry_run)

    def describe(self, row: Deadline) -> dict[str, JSONValue]:
        return {
            "id": row.id,
            "kind": row.kind,
            "subject": f"{row.subject_type}:{row.subject_id}",
            "seq": row.seq,
            "attempts": row.attempts,
            "last_error": row.last_error,
        }


_CLAIM_SQL = (
    "SELECT id, kind, subject_type, subject_id, seq, due_at, first_due_at, "
    "attempts, tenant_kind, tenant_id, tenant_hierarchy, tenant_slug, trace "
    "FROM hyper_deadlines WHERE state = 'queued' AND due_at <= $1 "
    "AND kind = ANY($2) ORDER BY due_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"
)
_OLDEST_SQL = (
    "SELECT min(due_at) FROM hyper_deadlines WHERE state = 'queued' "
    "AND due_at <= $1 AND kind = ANY($2)"
)
_FIRED_SQL = (
    "UPDATE hyper_deadlines SET state = 'fired', fired_at = $2, "
    "attempts = attempts + 1, updated_at = $3 WHERE id = $1"
)
_RETRY_SQL = (
    "UPDATE hyper_deadlines SET due_at = $2, attempts = attempts + 1, "
    "last_error = $3, updated_at = $4 WHERE id = $1"
)
_DEAD_LETTERED_SQL = (
    "UPDATE hyper_deadlines SET state = 'dead_lettered', attempts = attempts + 1, "
    "last_error = $2, updated_at = $3 WHERE id = $1"
)


@dataclass(frozen=True, slots=True)
class _Claimed:
    due: Due
    kind: DeadlineKind
    tenant: TenantColumns
    trace: str = ""


async def _fire_next(when: datetime, kinds: list[str], db: Database) -> str | None:
    """Claim and fire the next due row in one transaction; its outcome, or
    None when nothing is due."""
    async with db.transaction():
        row = await db.query_one(_CLAIM_SQL, when, kinds)
        if row is None:
            return None
        kind = _KINDS.get(row["kind"])
        assert kind is not None  # claimed by a registered name
        claimed = _Claimed(
            Due(
                id=row["id"],
                kind=row["kind"],
                subject=EntityRef(row["subject_type"], row["subject_id"]),
                seq=row["seq"],
                due_at=row["due_at"],
                first_due_at=row["first_due_at"],
                at=when,
                attempts=row["attempts"],
            ),
            kind,
            TenantColumns.stored(
                row["tenant_kind"],
                row["tenant_id"],
                row["tenant_hierarchy"],
                row["tenant_slug"],
            ),
            row["trace"],
        )
        error = await _run_handler(claimed, db)
        now = utc_now()
        if error is None:
            await db.execute(_FIRED_SQL, claimed.due.id, when, now)
            outcome = "fired"
        elif claimed.due.attempts + 1 >= kind.max_attempts:
            await db.execute(_DEAD_LETTERED_SQL, claimed.due.id, error, now)
            outcome = "dead_lettered"
        else:
            retry_at = when + kind.backoff(claimed.due.attempts + 1)
            await db.execute(_RETRY_SQL, claimed.due.id, retry_at, error, now)
            outcome = "retried"
    _fired_total.inc_tuple((claimed.due.kind, outcome))
    if outcome == "dead_lettered":
        deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.DEADLINES)
    if outcome != "fired":
        logger.warning(
            "deadline {kind} {subject} seq {seq}: attempt {n} {outcome}: {error}",
            kind=claimed.due.kind,
            subject=claimed.due.subject,
            seq=claimed.due.seq,
            n=claimed.due.attempts + 1,
            outcome=outcome,
            error=error,
        )
    return outcome


async def _run_handler(claimed: _Claimed, db: Database) -> str | None:
    """Run the handler in a savepoint, inside the row's tenant; the error it
    raised (its savepoint rolled back), or None."""

    async def attempt() -> None:
        async with (
            _TRACER.start_span_async(f"deadline {claimed.kind.name}"),
            db.transaction(),
        ):
            await claimed.kind.handler(claimed.due, db)

    ctx = context_in_tenant(claimed.tenant.ref())
    continue_in(ctx, claimed.trace)
    try:
        await asyncio.create_task(attempt(), context=ctx)
    # blind-except: a handler's failure of any kind is the attempt's outcome —
    # recorded on the row, retried or dead-lettered by its kind's policy; the sweep
    # must go on to the next row.
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"[:ERROR_MAX]
    return None


async def run_due(
    *,
    at: datetime | None = None,
    limit: int = 100,
    runner: str = SWEEPER_RUNNER,
    db: Database,
) -> SweepReport:
    """Fire up to ``limit`` deadlines of ``runner``'s kinds due by ``at``
    (default the platform clock's now), each in its own transaction, oldest
    first. A kind another runner owns is never claimed here."""
    when = _aware(at, "at") if at is not None else utc_now()
    kinds = registered_kinds(runner)
    counts = {"fired": 0, "retried": 0, "dead_lettered": 0}
    if not kinds:
        return SweepReport(when, 0, 0, 0, timedelta(0))
    oldest = await db.query_val(_OLDEST_SQL, when, kinds)
    lag = timedelta(0) if oldest is None else max(when - oldest, timedelta(0))
    _lag_seconds.set_tuple((runner,), int(lag.total_seconds()))
    for _ in range(limit):
        outcome = await _fire_next(when, kinds, db)
        if outcome is None:
            break
        counts[outcome] += 1
    return SweepReport(
        when, counts["fired"], counts["retried"], counts["dead_lettered"], lag
    )


@dataclass(slots=True, eq=False)
class DeadlineSweeper:
    """Runs :func:`run_due` for the :data:`SWEEPER_RUNNER` kinds on ``db``
    every ``interval_seconds`` -- a :class:`~hyperdjango.periodic.PeriodicPass`
    (its own thread and loop, the platform's readiness rule), until stopped
    (the application's shutdown sequence stops it once started). A sweep that
    handled a full ``batch`` sweeps again at once."""

    db: Database
    interval_seconds: float = 1.0
    batch: int = 100
    name: str = "deadline-sweeper"
    stale_seconds: float = 30.0
    """The least time without a completed sweep after which it is not
    running (``stale_after``: at least three intervals)."""
    last_report: SweepReport | None = None
    #: The monotonic clock readiness is measured on (PeriodicPass's; a test
    #: holds it with ``testkit.clock.HeldClock``).
    clock: Callable[[], float] = time.monotonic
    _runner: PeriodicPass = field(init=False)

    def __post_init__(self) -> None:
        if self.interval_seconds <= 0 or self.batch < 1:
            raise ValueError("a sweeper sweeps at a positive interval, >= 1 a batch")
        self._runner = PeriodicPass(
            name=self.name,
            run=self._sweep,
            interval_seconds=self.interval_seconds,
            failures=_sweeps_failed,
            stale_floor_seconds=self.stale_seconds,
            clock=self.clock,
        )

    def install(self, app: HyperApp) -> None:
        """Run this sweeper with ``app``, by the platform's one rule: started
        when ``app`` starts (which puts it on the shutdown path), and reported
        on its readiness route as :data:`DEADLINE_SWEEPER_READINESS`
        (``deadline_sweeper``) through :meth:`is_running` -- false once sweeps
        have failed for :meth:`stale_after`. An application never spells the
        check."""

        async def start() -> None:
            self.start()

        app.on_startup(start)
        app.add_health_check(DEADLINE_SWEEPER_READINESS, self.is_running)

    def start(self) -> None:
        self._runner.start()

    def stop(self) -> None:
        self._runner.stop()

    def stale_after(self) -> float:
        """Seconds without a completed sweep after which it is not running."""
        return self._runner.stale_after()

    def is_running(self) -> bool:
        """Started, its thread alive, and a sweep completed (or the sweeper
        started) within :meth:`stale_after` -- true from the start, false once
        sweeps have failed for that long."""
        return self._runner.is_running()

    async def _sweep(self) -> float | None:
        report = await run_due(limit=self.batch, db=self.db)
        self.last_report = report
        # A full batch means more are due: sweep again at once.
        return 0.0 if report.handled >= self.batch else None


for _cls in (Due, DeadlineKind, SweepReport, _Claimed, DeadlineDeadLetters):
    pin_class(_cls)
del _cls
