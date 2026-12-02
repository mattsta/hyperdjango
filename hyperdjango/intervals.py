"""Interval ledgers — every lifetime is a row with a start and an end.

A boolean (``is_active``) or a single timestamp (``trial_ends_at``) says what
is true NOW and forgets how it got there; worse, it stays true until something
remembers to flip it. An interval ledger records each lifetime of a thing as
its own row, ``[valid_from, valid_until)``, and "what is current" is never
stored — it is the interval that contains the instant asked about. A trial
that ends on the 14th is over on the 14th because its row says so, with no job
to run; a suspension lifted early keeps the record of when it started, when it
was lifted, by whom and why.

    class Subscription(IntervalLedgerMixin, TimestampMixin, Model):
        class Meta:
            table = "subscriptions"

        class LedgerConfig:
            key = ("org_id",)           # whose history this is

        id: int = Field(primary_key=True, auto=True)
        org_id: int = Field()
        plan: str = Field()

    trial = await Subscription.open(
        {"org_id": 7}, valid_until=now + timedelta(days=14), plan="trial"
    )
    now_on = await Subscription.objects.filter(org_id=7).current().first()
    await Subscription.close({"org_id": 7}, by=admin_id, reason="converted")
    history = await Subscription.objects.filter(org_id=7).history().all()

Three things hold the ledger to one lifetime at a time per key:

* **The database.** The mixin derives an exclusion constraint for the table —
  ``EXCLUDE USING gist (<key> WITH =, (tstzrange(valid_from, valid_until))
  WITH &&)`` — so no writer, however it reaches the table, can store two
  intervals of one key that share an instant.
* **A lock on the key.** :meth:`IntervalLedgerMixin.open`,
  :meth:`~IntervalLedgerMixin.close` and :meth:`~IntervalLedgerMixin.replace`
  take :func:`hyperdjango.locks.locked_key` on ``(table, *key)`` before they
  read, so two concurrent opens of a key with no interval yet have one winner
  and one clean refusal instead of one winner and one constraint error.
* **A conditional end.** A close is ``transition(expect=<the interval as read,
  still open>, set=<ended>)``: of two closes racing for one interval, one
  moves it and the other is told nothing was there to close.

**One clock, never backwards per key.** The ledger is judged on the platform
clock (``utc_now()``: :meth:`IntervalLedgerQuerySet.current`), so a write
stamps on it -- but every app host has its own, and a host whose clock is
behind would stamp "now" before an instant a faster host already recorded for
the key: its open overlaps, its replace closes nothing and is refused. So the
"now" of a write that does not name its instant is
:meth:`IntervalLedgerMixin.held_now`, read once the key's lock is held:
``max(utc_now(), the key's latest boundary)`` -- the latest instant a write
recorded on the key (a row's ``created_at``, a close's ``ended_at``). The lock
orders one key's writes; the boundary makes their instants follow that order,
so a lagging host records up to its skew later instead of being refused. Only
the DEFAULT is clamped: an instant the caller names (``valid_from=``, ``at=``)
is written as given, and an overlap it makes is refused by name
(:class:`IntervalConflictError`). A scheduled instant -- a ``valid_from`` or
``valid_until`` set in advance -- is not a boundary: the ledger has not reached
it, and a default write before it stays before it.

Nothing is open forever by accident: ``valid_until`` is a required argument of
:meth:`~IntervalLedgerMixin.open`, so an open-ended interval is one somebody
asked for with ``valid_until=None``.

Columns: ``valid_from`` (NOT NULL), ``valid_until`` (NULL = open), ``ended_at``
(when a close was recorded — distinct from ``valid_until``, which is when the
interval stops holding and may be set in advance), ``ended_by`` and ``reason``
(who closed it early and why). A CHECK holds ``valid_until >= valid_from``.

A ledger whose rows are terms declares ``frozen = True`` in its
``LedgerConfig``: every column is fixed at insert but the closing ones,
``valid_until`` may only be cut short (never lengthened, reopened or moved
before the moment of the write -- the instant the write carries, its
``ended_at`` or its ``updated_at``, never before the row's ``created_at``, or
the database's ``now()`` when that is earlier), and a closed interval is
sealed. The database holds it with
the trigger :mod:`hyperdjango.immutable_columns` describes, and the ORM
refuses the same writes before it sends them. A frozen ledger's rows are
never deleted either — unless it also declares ``deletable = True``: its rows
still never CHANGE, but a whole row may go, for history that belongs to
someone whose erasure must remove it (an organization's purge).
"""

import enum
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import ClassVar, Self

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.constraints import Check, Exclude, TableConstraint
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F, Max, Q
from hyperdjango.immutable_columns import ColumnFreeze
from hyperdjango.locks import LockOutsideTransactionError, locked_key
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.query import QuerySet
from hyperdjango.ranges import TsTzRange
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.write_authority import model_writes

__all__ = [
    "Holding",
    "HoldingsSource",
    "IntervalConflictError",
    "IntervalLedgerMixin",
    "IntervalLedgerQuerySet",
    "LEDGER_SPAN",
]

#: The range every interval-ledger row covers. One object, so the constraint
#: and every ``current()`` query render the same expression.
LEDGER_SPAN = TsTzRange("valid_from", "valid_until")

#: The columns a close writes, the only ones a frozen ledger's row may change
#: (``LedgerConfig.frozen``).
LEDGER_CLOSING_COLUMNS: frozenset[str] = frozenset(
    {"valid_until", "ended_at", "ended_by", "reason"}
)

_KeyValue = int | str | date | enum.Enum
_LockComponent = int | str | date


def _lock_component(value: _KeyValue) -> _LockComponent:
    """A key column's value as its lock names it: an enum column's member by
    the value the column stores (an ``int`` or ``str``)."""
    if isinstance(value, enum.Enum):
        stored = value.value
        if isinstance(stored, bool) or not isinstance(stored, int | str):
            raise TypeError(
                f"a ledger key's enum stores an int or a str, "
                f"{type(value).__name__} stores {type(stored).__name__}"
            )
        return stored
    return value


@dataclass(frozen=True, slots=True)
class Holding:
    """One interval of a ledger as a plain value: what held, from when, until when.

    ``label`` names what held (a plan name, a status); ``end`` is ``None`` for
    an interval still open. It is what a ledger hands to code that must not
    import the ledger's owner: a charge run rates an organization's plan
    periods from their holdings without ever naming an organization.

    Both bounds must be timezone-aware and ``end`` may not precede ``start``,
    the rule the ledger's CHECK holds its rows to. A zero-length holding
    (``end == start``: a period replaced at the instant it opened) is allowed
    and covers no instant.
    """

    label: str
    start: datetime
    end: datetime | None

    def __post_init__(self) -> None:
        if not self.label:
            raise ValueError("Holding.label must be non-empty")
        for bound, name in ((self.start, "start"), (self.end, "end")):
            if bound is not None and (
                bound.tzinfo is None or bound.utcoffset() is None
            ):
                raise ValueError(
                    f"Holding({self.label!r}).{name} must be timezone-aware, "
                    f"got naive {bound!r}"
                )
        if self.end is not None and self.end < self.start:
            raise ValueError(
                f"Holding({self.label!r}) ends {self.end.isoformat()} before it "
                f"starts {self.start.isoformat()}"
            )


#: Where a reader that must not name a ledger's owner gets its holdings: called
#: with ``(start, end, db)``, it returns the holdings over ``[start, end)`` read
#: on ``db`` — the caller's connection, inside the caller's transaction. A
#: charge run passes one to the recurring close, which calls it only after it
#: holds the account's lock, so what it rates is what the ledger said at that
#: moment rather than at some earlier read another writer may have overtaken.
type HoldingsSource = Callable[
    [datetime, datetime, Database], Awaitable[tuple[Holding, ...]]
]


class IntervalConflictError(ValueError):
    """An interval that would overlap one already on the ledger for its key.

    The message is what a client may read: the key the caller wrote under and
    the span it asked for. ``existing`` is the interval in the way, for the
    server's own use (logging, a retry that ends it first). Its id and start
    are never in the message: the caller of a ledger whose key it does not own
    (a slug another tenant holds) must not learn another tenant's row id or
    when that tenant took the key.
    """

    def __init__(self, message: str, existing: Model) -> None:
        super().__init__(message)
        self.existing = existing


# An overlap conflicts with the ledger as it stands: the request was well formed
# (not a 400) and nothing is broken (not a 500) — the caller asked for a span
# another interval of the same key already holds, and must pick another span or
# end the one in the way first. The message names only the key the caller wrote
# under and the span it asked for — both the caller's own input — so it is safe
# as the detail; the row in the way is logged server-side and never sent.
register_exception_status(IntervalConflictError, 409, safe_detail=True)

_interval_conflicts_total = _tel_metrics.CounterVec(
    "hyperdjango_interval_conflicts_total",
    "Interval-ledger writes refused because the key already holds an interval "
    "sharing an instant with the one asked for (a 409 when it reaches a "
    "client), by ledger table. Tables are declared models, so the label set is "
    "bounded by the application's code",
    label_names=("ledger",),
)


class IntervalLedgerQuerySet(QuerySet):
    """Queries over an interval ledger: which interval holds, and the history."""

    def current(self, at: datetime | None = None) -> Self:
        """The intervals that contain ``at`` (now when omitted).

        Per key there is at most one — the table's exclusion constraint says
        so. The condition is the constraint's own range expression, so its
        GiST index answers it.
        """
        return self.filter(LEDGER_SPAN.contains(at if at is not None else utc_now()))

    def overlapping(self, start: datetime | None, end: datetime | None) -> Self:
        """The intervals that share an instant with ``[start, end)``.

        ``None`` leaves that side unbounded. A zero-length interval covers no
        instant and overlaps nothing. The condition is the constraint's own
        range expression, so its GiST index answers it.
        """
        return self.filter(LEDGER_SPAN.overlaps(start, end))

    def history(self) -> Self:
        """Every interval, newest first; a start tie broken by insertion."""
        return self.order_by("-valid_from", f"-{self._model._meta.pk_field}")


class IntervalLedgerMixin(Model):
    """Abstract model mixin: rows are the lifetimes of the thing named by a key.

    A concrete subclass names the columns that identify "the thing" in a
    ``LedgerConfig`` inner class (``key = ("org_id",)``). See the module
    docstring for what the mixin guarantees and how.
    """

    class Meta:
        abstract = True
        constraints = [
            Check(
                "interval_ledger_ordered",
                Q(valid_until__isnull=True) | Q(valid_until__gte=F("valid_from")),
            )
        ]

    _queryset_class = IntervalLedgerQuerySet
    _ledger_key: ClassVar[tuple[str, ...]] = ()
    _ledger_frozen: ClassVar[bool] = False
    _ledger_deletable: ClassVar[bool] = False

    valid_from: datetime = Field()
    valid_until: datetime | None = Field(default=None)
    ended_at: datetime | None = Field(default=None)
    ended_by: int | None = Field(default=None)
    reason: str = Field(default="")

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        config = cls.__dict__.get("LedgerConfig")
        if config is None:
            return
        key = tuple(config.__dict__.get("key", ()))
        if not key or not all(isinstance(k, str) for k in key):
            raise ValueError(
                f"{cls.__name__}.LedgerConfig.key must name the columns whose "
                f"history this ledger is, e.g. key = ('org_id',); got {key!r}"
            )
        if not issubclass(cls, TimestampMixin):
            raise TypeError(
                f"{cls.__name__} is an interval ledger without TimestampMixin: a "
                "write's default instant follows the key's latest recorded write "
                "(held_now reads created_at), so every ledger row carries it"
            )
        cls._ledger_key = key
        frozen = config.__dict__.get("frozen", False)
        if not isinstance(frozen, bool):
            raise TypeError(
                f"{cls.__name__}.LedgerConfig.frozen is True or False, got {frozen!r}"
            )
        cls._ledger_frozen = frozen
        deletable = config.__dict__.get("deletable", False)
        if not isinstance(deletable, bool):
            raise TypeError(
                f"{cls.__name__}.LedgerConfig.deletable is True or False, got {deletable!r}"
            )
        if deletable and not frozen:
            raise ValueError(
                f"{cls.__name__}.LedgerConfig.deletable means something only for a "
                "frozen ledger (an unfrozen one's rows are deletable already)"
            )
        cls._ledger_deletable = deletable

    @classmethod
    def _derived_column_freeze(cls) -> ColumnFreeze | None:
        """A frozen ledger's terms: every column fixed at insert but the ones
        a close writes; ``valid_until`` only cut short, never retroactively;
        a closed interval sealed."""
        if not cls._ledger_frozen:
            return super()._derived_column_freeze()
        return ColumnFreeze(
            source=(
                "LedgerConfig.frozen, deletable"
                if cls._ledger_deletable
                else "LedgerConfig.frozen"
            ),
            mutable=LEDGER_CLOSING_COLUMNS,
            shorten_only=("valid_until",),
            seal="ended_at",
            undeletable=not cls._ledger_deletable,
            # A close carries its instant in ended_at (held_now); a scheduled
            # end sets no seal, and its instant is the updated_at stamp the
            # ORM writes from utc_now(); neither counts before the row was
            # written (TimestampMixin, which every ledger carries).
            write_instant=("ended_at", "updated_at"),
            written="created_at",
        )

    @classmethod
    def _derived_constraints(cls) -> tuple[TableConstraint, ...]:
        inherited = super()._derived_constraints()
        if not cls._ledger_key:
            raise ValueError(
                f"{cls.__name__} is an interval ledger with no key: declare "
                f"`class LedgerConfig: key = (...)` naming the columns whose "
                f"history it is"
            )
        exclusion = Exclude(
            None,
            expressions=[
                *((column, "=") for column in cls._ledger_key),
                (LEDGER_SPAN, "&&"),
            ],
        )
        return (*inherited, exclusion)

    @classmethod
    def _key_values(cls, key: Mapping[str, _KeyValue]) -> tuple[_LockComponent, ...]:
        """The key's values in key order, as the key's lock names them."""
        if set(key) != set(cls._ledger_key):
            raise ValueError(
                f"{cls.__name__}: key must name exactly {cls._ledger_key}, got "
                f"{tuple(key)}"
            )
        return tuple(_lock_component(key[column]) for column in cls._ledger_key)

    @classmethod
    async def held_now(cls, key: Mapping[str, _KeyValue], *, db) -> datetime:
        """The instant a write under ``key``'s lock records as "now".

        ``max(utc_now(), the key's latest boundary)``, the boundary being the
        latest instant a write recorded on the key: a row's ``created_at``
        (when an open was written) or a close's ``ended_at``. Read in ``db``'s
        transaction once it holds the key's lock (``locked_key(db,
        cls._meta.table, *key)``), so no write of the key lands between this
        read and the write that uses it.

        Why not ``utc_now()`` alone: several app hosts write one ledger, each
        on its own clock. A host whose clock is behind would stamp before an
        instant a faster host just recorded, and its write would overlap what
        is there (refused) or close nothing. Clamped to the boundary, it
        records up to its skew later, and the instants of one key's writes
        follow the order the lock gave them. One indexed read: the key's
        columns lead the exclusion constraint's index.

        Raises:
            LockOutsideTransactionError: ``db`` has no transaction open, so no
                lock is held and the boundary could move before it is used.
        """
        cls._key_values(key)
        if not db.in_transaction():
            raise LockOutsideTransactionError(
                f"{cls.__name__}.held_now() outside a transaction: the key's "
                "lock, and with it the boundary read, ends with its transaction"
            )
        now = utc_now()
        last = await (
            cls.objects.using(db)
            .filter(**key)
            .aggregate(written=Max("created_at"), ended=Max("ended_at"))
        )
        for boundary in (last["written"], last["ended"]):
            if boundary is not None and boundary > now:
                now = boundary
        return now

    @classmethod
    async def open(
        cls,
        key: Mapping[str, _KeyValue],
        *,
        valid_until: datetime | None,
        valid_from: datetime | None = None,
        db=None,
        **values,
    ) -> Self:
        """Start a new interval for ``key``: ``[valid_from, valid_until)``.

        ``valid_from`` defaults to now; ``valid_until`` must be given — a
        datetime, or ``None`` for an interval that stays open until closed.
        Refused with :class:`IntervalConflictError` (naming the interval in the
        way) when the key already has an interval sharing an instant with the
        new one. ``values`` are the row's other columns.

        "Now" is :meth:`held_now`, read once the key's lock is held: the
        platform clock -- the one :meth:`IntervalLedgerQuerySet.current` judges
        the ledger by and a caller's ``valid_until`` is computed on -- never
        before the key's latest recorded write. A ``valid_from`` the caller
        names is written as given.
        """
        key_values = cls._key_values(key)
        db = db if db is not None else cls.objects._get_db(for_write=True)
        async with db.transaction():
            await locked_key(db, cls._meta.table, *key_values)
            start = (
                valid_from if valid_from is not None else await cls.held_now(key, db=db)
            )
            return await cls._open_held(key, start, valid_until, db, **values)

    @classmethod
    async def _open_held(
        cls,
        key: Mapping[str, _KeyValue],
        start: datetime,
        valid_until: datetime | None,
        db,
        /,
        **values,
    ) -> Self:
        """Insert ``[start, valid_until)`` for ``key``, whose lock ``db``'s
        transaction already holds; refused when it would overlap."""
        existing = await (
            cls.objects.using(db)
            .filter(**key)
            .filter(LEDGER_SPAN.overlaps(start, valid_until))
            .history()
            .first()
        )
        if existing is not None:
            span = (
                f"[{start.isoformat()}, "
                f"{valid_until.isoformat() if valid_until else 'open'})"
            )
            _interval_conflicts_total.inc_tuple((cls._meta.table,))
            logger.info(
                "{ledger} {key}: {span} refused; it overlaps interval id "
                "{existing_id} from {existing_from}",
                ledger=cls._meta.table,
                key=dict(key),
                span=span,
                existing_id=existing.pk,
                existing_from=existing.valid_from.isoformat(),
            )
            raise IntervalConflictError(
                f"{cls.__name__} {dict(key)}: {span} overlaps an interval "
                "already on the ledger for this key",
                existing,
            )
        row = cls(**key, **values, valid_from=start, valid_until=valid_until)
        await row.save(db=db)
        return row

    @classmethod
    async def close(
        cls,
        key: Mapping[str, _KeyValue],
        *,
        at: datetime | None = None,
        by: int | None = None,
        reason: str = "",
        db=None,
    ) -> Self | None:
        """End ``key``'s interval that contains ``at`` (now) at ``at``.

        Returns the interval as it now stands, or ``None`` when no open
        interval contained ``at`` — nothing to close, or another writer closed
        it first. The end is a transition from the interval exactly as read
        and not yet ended, so of two concurrent closes one wins. "Now" -- the
        default ``at`` and the recorded ``ended_at`` -- is :meth:`held_now`.
        """
        key_values = cls._key_values(key)
        db = db if db is not None else cls.objects._get_db(for_write=True)
        async with db.transaction():
            await locked_key(db, cls._meta.table, *key_values)
            now = await cls.held_now(key, db=db)
            at = at if at is not None else now
            return await cls._close_locked(key, at, now, by, reason, db)

    @classmethod
    async def _close_locked(
        cls,
        key: Mapping[str, _KeyValue],
        at: datetime,
        now: datetime,
        by: int | None,
        reason: str,
        db,
    ) -> Self | None:
        current = await cls.objects.using(db).filter(**key).current(at).first()
        if current is None:
            return None
        # The ledger's own verbs are its table's writer's instruments, so
        # a declared write authority's queryset carries the end.
        return await (
            model_writes(cls)
            .using(db)
            .filter(pk=current.pk)
            .transition(
                expect={"valid_until": current.valid_until, "ended_at": None},
                set={
                    "valid_until": at,
                    "ended_at": now,
                    "ended_by": by,
                    "reason": reason,
                },
            )
        )

    @classmethod
    async def replace(
        cls,
        key: Mapping[str, _KeyValue],
        *,
        valid_until: datetime | None,
        at: datetime | None = None,
        by: int | None = None,
        reason: str = "",
        db=None,
        **values,
    ) -> Self:
        """Close ``key``'s current interval at ``at`` and open the next from ``at``.

        One transaction under the key's lock: the hand-off is ``[.., at)`` then
        ``[at, valid_until)``, never a gap another writer can fill and never an
        overlap. ``by``/``reason`` are recorded on the interval that ends.
        ``at`` defaults to :meth:`held_now`.
        """
        key_values = cls._key_values(key)
        db = db if db is not None else cls.objects._get_db(for_write=True)
        async with db.transaction():
            await locked_key(db, cls._meta.table, *key_values)
            return await cls.replace_held(
                key,
                now=await cls.held_now(key, db=db),
                valid_until=valid_until,
                at=at,
                by=by,
                reason=reason,
                db=db,
                **values,
            )

    @classmethod
    async def replace_held(
        cls,
        key: Mapping[str, _KeyValue],
        *,
        now: datetime,
        valid_until: datetime | None,
        at: datetime | None = None,
        by: int | None = None,
        reason: str = "",
        db,
        **values,
    ) -> Self:
        """:meth:`replace`, for a caller whose transaction already holds the
        key's lock.

        A writer that must read the current interval before deciding the next
        one (a plan binding carries the state and the end of the period it
        replaces) takes ``locked_key(db, cls._meta.table, *key)`` itself;
        ``now`` is the hand-off instant: :meth:`held_now`, read once the lock
        is held -- the clock the ledger is judged by (:meth:`current` judges
        against ``utc_now()``), never before the key's latest recorded write;
        a caller that reads the ledger before deciding reads it at that same
        instant. Taking the lock again inside
        :meth:`replace`, and a third time inside the open it made, cost two
        more round trips and two more savepoints for a lock the transaction
        already held. The hand-off is the same: close at ``at`` (default
        ``now``) and open from it, in ``db``'s open transaction.

        Raises:
            LockOutsideTransactionError: ``db`` has no transaction open, so no
                lock the caller took is still held.
        """
        cls._key_values(key)
        if not db.in_transaction():
            raise LockOutsideTransactionError(
                f"{cls.__name__}.replace_held() outside a transaction: a key "
                f"lock ends with its transaction, so none is held; use replace()"
            )
        at = at if at is not None else now
        await cls._close_locked(key, at, now, by, reason, db)
        return await cls._open_held(key, at, valid_until, db, **values)
