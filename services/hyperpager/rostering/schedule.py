"""A generated roster for a schedule: its slots, and the roster written as
overrides (plan row E4).

    slots = slots_for("Europe/Berlin", (480, 1200), date(2026, 11, 9), days=14)
    outcome = generate(Problem(people, slots), rules)
    shifts = shifts_of(outcome, slots)          # each person's runs as [start, end)
    await apply_shifts(schedule_id, shifts, orgs=orgs, by=lead, db=db)

The horizon's slots are cut at the schedule's handoff times in its zone —
each local day's handoffs, as instants by ``ZoneClock.at_or_after`` (the
platform's one rule for where a wall time falls, DST days included). A slot
is a NIGHT slot when it covers any local instant between 00:00 and 06:00, a
WEEKEND slot when it starts on a local Saturday or Sunday.

A roster is written as overrides — the one form that says exactly who is on
call for each interval, whatever pattern the rules produced (a layer's
rotation can say only "the same pattern, shifted") — one override per run of
consecutive slots a person works, through the schedule writer (its member,
lock and coverage checks). An override already in the horizon is the 409 the
writer answers: the roster is generated for a horizon nobody has overridden.
Only what is still to come is written: a shift already over when the roster
is applied is left out, one under way is written from that instant — the past
keeps who was on call.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from hyperdjango.civil import zone_clock
from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.orgs import OrgService
from services.hyperpager.models.schedules import Override
from services.hyperpager.rostering.catalog import Slot
from services.hyperpager.rostering.generate import Outcome, Roster
from services.hyperpager.schedules import ScheduleRefused, add_override, instant

NIGHT_START = time(0, 0)
NIGHT_END = time(6, 0)
"""A slot covering any local instant in [00:00, 06:00) is a night slot."""
WEEKEND = frozenset({5, 6})
"""Saturday and Sunday (``date.weekday()``)."""
MAX_DAYS = 56
"""The longest horizon a roster is generated for."""


@dataclass(frozen=True, slots=True)
class Shift:
    """``user_id`` on call for ``[start, end)``."""

    user_id: int
    start: datetime
    end: datetime


def _is_night(start: datetime, end: datetime, zone: str) -> bool:
    clock = zone_clock(zone)
    day = clock.wall(start).date()
    last = clock.wall(end).date()
    while day <= last:
        quiet_from = clock.at_or_after(datetime.combine(day, NIGHT_START))
        quiet_to = clock.at_or_after(datetime.combine(day, NIGHT_END))
        if start < quiet_to and quiet_from < end:
            return True
        day += timedelta(days=1)
    return False


def slots_for(
    zone: str, handoff_minutes: Sequence[int], first_day: date, *, days: int
) -> tuple[Slot, ...]:
    """The horizon's slots: between consecutive handoffs of ``days`` local
    days from ``first_day`` in ``zone``.

    Raises:
        ValueError: no handoff, a minute outside the day, or ``days`` outside
            1..MAX_DAYS.
    """
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"a roster's horizon is 1 to {MAX_DAYS} days, got {days}")
    minutes = sorted(set(handoff_minutes))
    if not minutes or not all(0 <= m < 24 * 60 for m in minutes):
        raise ValueError(
            "handoffs are minutes of the local day, 0 to 1439, at least one"
        )
    clock = zone_clock(zone)
    boundaries = [
        clock.at_or_after(
            datetime.combine(first_day + timedelta(days=d), time(m // 60, m % 60))
        )
        for d in range(days + 1)
        for m in minutes
    ]
    edges = sorted(set(boundaries))[: days * len(minutes) + 1]
    return tuple(
        Slot(
            start,
            end,
            night=_is_night(start, end, zone),
            weekend=clock.wall(start).weekday() in WEEKEND,
        )
        for start, end in zip(edges, edges[1:], strict=False)
    )


def shifts_of(outcome: Outcome, slots: Sequence[Slot]) -> tuple[Shift, ...]:
    """A roster's runs: one shift per run of consecutive slots a person works
    (none for an outcome that is not a roster)."""
    if not isinstance(outcome, Roster):
        return ()
    shifts: list[Shift] = []
    open_runs: dict[int, Shift] = {}
    for i, slot in enumerate(slots):
        working = set(outcome.on_call(i))
        for person, run in list(open_runs.items()):
            if person not in working:
                shifts.append(run)
                del open_runs[person]
        for person in working:
            run = open_runs.get(person)
            open_runs[person] = (
                Shift(person, slot.start, slot.end)
                if run is None
                else Shift(person, run.start, slot.end)
            )
    shifts.extend(open_runs.values())
    return tuple(sorted(shifts, key=_shift_order))


def _shift_order(shift: Shift) -> tuple[datetime, int]:
    return shift.start, shift.user_id


async def apply_shifts(
    schedule_id: int,
    shifts: Sequence[Shift],
    *,
    orgs: OrgService,
    by: int | None,
    at: datetime | None = None,
    db: Database,
) -> list[Override]:
    """Write the part of ``shifts`` still to come at ``at`` (now) as the
    schedule's overrides, all or none.

    The past keeps who was on call (as every schedule write does): a shift
    already over at ``at`` is not written, one under way is written from
    ``at`` (:func:`~services.hyperpager.schedules.add_override` clamps it).

    Raises:
        ScheduleRefused: two shifts share an instant — a schedule's overrides
            never do (one person on call per instant), so a roster with more
            than one on call per slot is a preview, not an override set; or
            the whole roster is already over at ``at``.
    """
    when = instant(at, "at")
    ordered = sorted(shifts, key=_shift_order)
    for before, after in zip(ordered, ordered[1:], strict=False):
        if after.start < before.end:
            raise ScheduleRefused(
                "a roster with more than one person on call at an instant cannot "
                "be written as one schedule's overrides (they never share an "
                "instant); generate it with coverage 1 to apply it"
            )
    ahead = [shift for shift in ordered if shift.end > when]
    if ordered and not ahead:
        raise ScheduleRefused(
            f"that roster is already over at {when.isoformat()} — the past keeps "
            "who was on call; generate one for a horizon still to come"
        )
    async with db.transaction():
        return [
            await add_override(
                schedule_id,
                shift.user_id,
                valid_from=shift.start,
                valid_until=shift.end,
                orgs=orgs,
                by=by,
                at=when,
                db=db,
            )
            for shift in ahead
        ]


pin_class(Shift)

__all__ = ["MAX_DAYS", "Shift", "apply_shifts", "shifts_of", "slots_for"]
