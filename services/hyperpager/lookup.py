"""Who is on call now — the lookup every page, escalation and API read takes
(plan row A5, decisions D5 and D18).

On-call is a pure function of a schedule's definition, its overrides and the
instant (:func:`services.hyperpager.oncall.resolve`). What costs is reading
the definition — a schedule's layer versions, their members, handoffs and
restrictions, and its overrides, five queries. A thread therefore HOLDS the
definition it last read for a schedule, as a frozen :class:`Held`, and answers
from it while it is still the schedule's definition.

How a replica knows it is: the schedule's ``version``, raised by every write
in the write's own transaction (:mod:`services.hyperpager.schedules`), is
read from the database on EVERY lookup — one primary-key read through the
organization's scoped manager. A held definition answers only at the version
it was read at, so a write committed by any process is seen by the next
lookup on every replica, with no message to lose and no recheck interval to
wait out. A channel-layer hint could only make that read optional, which is
the staleness this row refuses.

A miss reads the version and the definition in ONE snapshot (REPEATABLE READ,
or the caller's own transaction when there is one), so a write committing
between those reads cannot make the held definition a mixture of two
versions. The answer it gives is the definition at that snapshot's version —
never older than the version this lookup read first.

The zone rules a definition resolves with are the process's own:
:func:`hyperdjango.civil.zone_info` pins each zone's rules for the life of the
process, so they cannot change under a held definition. A tzdata update
reaches a process when it restarts, and its held definitions go with it.

What a thread holds is its own (a native thread slot): no lock, no shared
container on the read path. A thread holds at most :data:`HELD_PER_THREAD`
schedules; past it the one held longest gives way — a later lookup reads it
again; it is never a wrong answer. Only a schedule that exists in the acting
organization is ever held: the version read comes first.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.boundedmap import BoundedMap, ThreadBoundedMap
from hyperdjango.civil import CalendarRangeError, TruncUnit, utc_truncate
from hyperdjango.database import Database
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import require_org_id
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.oncall import (
    LAST_INSTANT,
    OnCall,
    ScheduleDefinition,
    ahead,
    load_definition,
    resolve,
)
from services.hyperpager.schedules import ScheduleNotFound, ScheduleRefused, instant

HELD_SPAN = timedelta(days=2)
"""How much time one held definition answers for: from the UTC midnight
before the instant asked about, two days on — so the lookups of a day and the
next are one read."""

HELD_PER_THREAD = 1024
"""Schedules one thread holds; past it the one held longest gives way and is
read again when it is next asked for."""

_SCHEDULE_ID_MAX = row_id_ceiling(Schedule)

_HELD: ThreadBoundedMap[HeldKey, Held] = ThreadBoundedMap(
    "hyperpager.oncall_held", HELD_PER_THREAD
)


@dataclass(frozen=True, slots=True)
class Held:
    """A schedule's definition as one thread holds it: the organization and
    version it was read at, and the horizon ``[lo, hi)`` it was read for
    (``hi`` included when it is the calendar's last instant)."""

    tenant_id: int
    version: int
    lo: datetime
    hi: datetime
    definition: ScheduleDefinition

    def answers(self, tenant_id: int, version: int, at: datetime) -> bool:
        """Whether this definition is the schedule's at ``version`` for
        ``at`` in organization ``tenant_id``."""
        return (
            self.version == version
            and self.tenant_id == tenant_id
            and self.lo <= at
            and (at < self.hi or at == self.hi == LAST_INSTANT)
        )


@dataclass(frozen=True, slots=True)
class OnCallAnswer:
    """Who is on call for ``schedule_id`` at ``at``: ``on_call`` (None when
    nobody is) under the schedule's ``version``. ``loaded`` says whether this
    lookup read the definition (True) or answered from the one its thread
    held."""

    schedule_id: int
    version: int
    at: datetime
    on_call: OnCall | None
    loaded: bool


type HeldKey = tuple[str, int]
"""``(database tag, schedule id)``: two databases never share a held
definition, two handles to one database do."""


def _table() -> BoundedMap[HeldKey, Held]:
    return _HELD.mine()


def held_for(key: HeldKey, tenant_id: int, version: int, at: datetime) -> Held | None:
    """This thread's held definition for ``key`` when it answers ``at`` at
    ``version`` in ``tenant_id``; None otherwise. No database."""
    held = _table().get(key)
    if held is not None and held.answers(tenant_id, version, at):
        return held
    return None


def hold(key: HeldKey, held: Held) -> None:
    """Make ``held`` this thread's definition for ``key``."""
    _table()[key] = held


def held_count() -> int:
    """How many schedules this thread holds (for tests and the doctor)."""
    return len(_table())


async def _version(schedule_id: int, db: Database) -> int:
    """The schedule's committed version, through the organization's scoped
    manager — another organization's schedule is not found."""
    version = (
        await Schedule.objects.using(db)
        .filter(id=schedule_id)
        .values_list("version", flat=True)
        .first()
    )
    if version is None:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    return version


def _horizon_of(at: datetime) -> tuple[datetime, datetime]:
    lo = utc_truncate(at, TruncUnit.DAY)
    return lo, ahead(lo, HELD_SPAN)


async def _read(schedule_id: int, tenant_id: int, at: datetime, db: Database) -> Held:
    lo, hi = _horizon_of(at)
    version = await _version(schedule_id, db)
    definition = await load_definition(schedule_id, lo, hi, db=db)
    return Held(tenant_id, version, lo, hi, definition)


async def _snapshot(
    schedule_id: int, tenant_id: int, at: datetime, db: Database
) -> Held:
    """The schedule's version and definition from one snapshot."""
    if db.in_transaction():
        # The caller's transaction is the snapshot (a savepoint inside it).
        async with db.transaction():
            return await _read(schedule_id, tenant_id, at, db)
    async with db.transaction(isolation_level="repeatable_read"):
        return await _read(schedule_id, tenant_id, at, db)


async def on_call(
    schedule_id: int, at: datetime | None = None, *, db: Database
) -> OnCallAnswer:
    """Who is on call for ``schedule_id`` at ``at`` (the platform clock's now).

    Raises:
        ScheduleRefused: the id is past the column, ``at`` is naive, or a
            layer's zone reads ``at`` outside years 1..9999 (400).
        ScheduleNotFound: no such schedule in the acting organization (404).
    """
    tenant_id = require_org_id()
    if not 1 <= schedule_id <= _SCHEDULE_ID_MAX:
        raise ScheduleRefused(
            f"schedule id must be between 1 and {_SCHEDULE_ID_MAX}, got {schedule_id}"
        )
    when = instant(at, "at")
    key: HeldKey = (database_tag(db), schedule_id)
    version = await _version(schedule_id, db)
    held = held_for(key, tenant_id, version, when)
    loaded = held is None
    if held is None:
        held = await _snapshot(schedule_id, tenant_id, when, db)
        hold(key, held)
    try:
        answer = resolve(held.definition, when)
    except CalendarRangeError as exc:
        raise ScheduleRefused(str(exc)) from None
    return OnCallAnswer(schedule_id, held.version, when, answer, loaded)


for _cls in (Held, OnCallAnswer):
    pin_class(_cls)
del _cls

__all__ = [
    "HELD_PER_THREAD",
    "HELD_SPAN",
    "Held",
    "HeldKey",
    "OnCallAnswer",
    "held_count",
    "held_for",
    "hold",
    "on_call",
]
