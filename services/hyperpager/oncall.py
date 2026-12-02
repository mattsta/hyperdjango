"""On-call resolution — who is on call at an instant, as a pure function.

Who is on call is a function of a schedule's definition and the zone rules,
never stored state (plan D5). This module is that function, with no I/O in
the core: :func:`resolve` answers one instant, :func:`materialize` lays out a
horizon as the exact intervals each person is on call, and the two are built
from the same pieces so they cannot disagree (claim I2, proven in
``scripts/test_hyperpager_oncall.py``). :func:`load_definition` reads a
schedule's rows into the plain values the core takes.

A rotation's turns end at wall-time boundaries (plan D16, D17). Boundary ``k``
is the ``k``-th handoff counted from the layer's start: handoff
``(start_index + k) mod n`` of local day ``start_date + (start_index + k) // n``,
resolved with ``ZoneClock.at_or_after`` — the first instant whose local
reading is at or past that wall time, so a handoff a jump forward skips
happens at the jump and a repeated one at its first reading. Turn ``j`` is
``[boundary(j·b), boundary((j+1)·b))`` and belongs to member ``j mod m``.
Consecutive turns share their boundary, so a rotation tiles time from its
first boundary on with no gap and no overlap, by construction. Two handoffs a
single jump skips name the same instant: the turn between them is empty that
day and its member's turn passes.

A layer's restriction spans (a :class:`~hyperdjango.windows.WeeklyWindow` in
the layer's zone, opening and closing at the same wall-time instants) clip
its turns; a layer with none applies at every instant. Where layers overlap
the highest position wins, and an override (a UTC interval) wins over every
layer. An instant nobody covers resolves to ``None`` — a gap, which the
coverage checker (row A4) reports and a published schedule may not have.
"""

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from hyperdjango.civil import (
    CalendarRangeError,
    Weekday,
    ZoneClock,
    utc_instant,
    zone_clock,
)
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.windows import (
    MINUTES_PER_DAY,
    MINUTES_PER_WEEK,
    WeeklySpan,
    WeeklyWindow,
)
from services.hyperpager.models import (
    LayerHandoff,
    LayerMember,
    LayerRestriction,
    Override,
    ScheduleLayer,
)

MATERIALIZE_MAX = timedelta(days=366)
"""The longest horizon :func:`materialize` lays out in one call."""

LAST_INSTANT = datetime.max.replace(tzinfo=UTC)
_LAST_ORDINAL = date.max.toordinal()
"""The calendar's last representable instant (9999-12-31T23:59:59.999999Z)."""


def ahead(start: datetime, span: timedelta) -> datetime:
    """``start + span``, or :data:`LAST_INSTANT` when that is past the calendar:
    a horizon a caller asks to run on from late in year 9999 stops at its end."""
    return start + span if start <= LAST_INSTANT - span else LAST_INSTANT


def _week_point(minute: int, what: str) -> tuple[Weekday, time]:
    if isinstance(minute, bool) or not isinstance(minute, int):
        raise ValueError(f"{what} must be a whole number of minutes, got {minute!r}")
    if not 0 <= minute < MINUTES_PER_WEEK:
        raise ValueError(
            f"{what} must be a minute of the week, 0 to {MINUTES_PER_WEEK - 1}, "
            f"got {minute}"
        )
    day, of_day = divmod(minute, MINUTES_PER_DAY)
    return Weekday(day), time(of_day // 60, of_day % 60)


def restriction_window(
    zone: str, spans: tuple[tuple[int, int], ...], name: str = "restriction"
) -> WeeklyWindow:
    """The weekly window a layer's restriction spans describe, in ``zone``.

    The platform's own window type decides overlap and wrap, so a span set it
    would refuse to evaluate is refused here (``ValueError`` / ``TypeError``
    naming the span), before a writer stores it.
    """
    built: list[WeeklySpan] = []
    for index, (start, end) in enumerate(spans):
        start_day, start_time = _week_point(start, f"restriction {index} start")
        end_day, end_time = _week_point(end, f"restriction {index} end")
        try:
            built.append(WeeklySpan(start_day, start_time, end_day, end_time))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"restriction {index}: {exc}") from None
    try:
        return WeeklyWindow(name, zone, tuple(built))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"restrictions: {exc}") from None


class CoverKind(Enum):
    """What put somebody on call for an interval."""

    LAYER = "layer"
    OVERRIDE = "override"


@dataclass(frozen=True, slots=True)
class Cover:
    """``user_id`` on call for ``[start, end)``, by a layer at ``position`` or
    by an override (``position`` is -1)."""

    user_id: int
    start: datetime
    end: datetime
    kind: CoverKind
    position: int


@dataclass(frozen=True, slots=True)
class OnCall:
    """Who is on call at one instant, and what put them there."""

    user_id: int
    kind: CoverKind
    position: int


@dataclass(frozen=True, slots=True)
class Rotation:
    """One layer definition, in force for ``[valid_from, valid_until)``.

    ``handoffs`` are sorted, distinct minutes of the local day; ``members``
    take turns in order; ``restrictions`` are ``(start, end)`` minutes of the
    local week (none: the layer applies at every instant). The values the
    writer accepted (:func:`services.hyperpager.schedules.checked_layer`).
    """

    position: int
    zone: str
    start_date: date
    handoffs: tuple[int, ...]
    members: tuple[int, ...]
    valid_from: datetime
    valid_until: datetime | None = None
    start_index: int = 0
    boundaries_per_turn: int = 1
    restrictions: tuple[tuple[int, int], ...] = ()
    name: str = field(default="", compare=False)
    """What the people editing it call it — carried for display, never read
    by resolution."""
    _clock: ZoneClock = field(init=False, repr=False, compare=False)
    _window: WeeklyWindow | None = field(init=False, repr=False, compare=False)
    _start_ordinal: int = field(init=False, repr=False, compare=False)
    """``start_date`` as a proleptic Gregorian ordinal: a boundary's day is
    this plus a count of days, placed with ``date.fromordinal``. Building a
    ``timedelta(days=…)`` per boundary instead runs through the datetime
    module's shared integer constants, which every thread contends on."""
    _handoff_times: tuple[time, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object_setattr(self, "_clock", zone_clock(self.zone))
        object_setattr(
            self,
            "_window",
            restriction_window(self.zone, self.restrictions)
            if self.restrictions
            else None,
        )
        object_setattr(self, "_start_ordinal", self.start_date.toordinal())
        object_setattr(
            self,
            "_handoff_times",
            tuple(time(minute // 60, minute % 60) for minute in self.handoffs),
        )

    def boundary(self, k: int) -> datetime:
        """The instant boundary ``k`` (``k >= 0``) names.

        Raises:
            CalendarRangeError: its day, or its wall time's reading in the
                zone, is after year 9999.
        """
        count = len(self._handoff_times)
        global_index = self.start_index + k
        ordinal = self._start_ordinal + global_index // count
        if ordinal > _LAST_ORDINAL:
            raise CalendarRangeError(
                f"boundary {k} of a rotation from {self.start_date.isoformat()} "
                "falls after the representable calendar (year 9999)"
            )
        return self._clock.at_or_after(
            datetime.combine(
                date.fromordinal(ordinal), self._handoff_times[global_index % count]
            )
        )

    def boundary_within(self, k: int) -> datetime | None:
        """Boundary ``k``, or None when it falls past the calendar's end — its
        day, or its wall time's reading in the zone, after year 9999. Days
        only increase with ``k``, so every later boundary is past it too: the
        turn that would end there runs to the end of time."""
        try:
            return self.boundary(k)
        except OverflowError, CalendarRangeError:
            return None

    def index_at(self, t: datetime) -> int:
        """The largest ``k`` whose boundary is at or before ``t``; -1 before
        the first boundary.

        Raises:
            CalendarRangeError: ``t``'s wall clock in the layer's zone reads
                outside years 1..9999, so no handoff of the zone's day can be
                placed against it.
        """
        count = len(self.handoffs)
        wall = self._clock.wall(t)
        days = wall.toordinal() - self._start_ordinal
        within = bisect_right(self.handoffs, wall.hour * 60 + wall.minute)
        k = max(days * count + within - 1 - self.start_index, -1)
        while (after := self.boundary_within(k + 1)) is not None and after <= t:
            k += 1
        while k >= 0 and self.boundary(k) > t:
            k -= 1
        return k

    def in_force(self, t: datetime) -> bool:
        return self.valid_from <= t and (
            self.valid_until is None or t < self.valid_until
        )

    def applies_at(self, t: datetime) -> bool:
        """Whether the layer's restrictions (if any) admit ``t``."""
        window = self._window
        return window is None or window.contains(t)

    def turn_at(self, t: datetime) -> tuple[int, datetime, datetime | None] | None:
        """The member whose turn contains ``t`` and that turn's bounds, ignoring
        restrictions and validity; None before the first boundary. The end is
        None when the turn's last boundary falls past the calendar."""
        k = self.index_at(t)
        if k < 0:
            return None
        turn = k // self.boundaries_per_turn
        return (
            self.members[turn % len(self.members)],
            self.boundary(turn * self.boundaries_per_turn),
            self.boundary_within((turn + 1) * self.boundaries_per_turn),
        )

    def user_at(self, t: datetime) -> int | None:
        """Who this layer puts on call at ``t``, or None.

        The member is the turn's, and the turn is the boundary index's: no
        bound of the turn is computed (each is a zone reading), only the index.
        """
        if not self.in_force(t) or not self.applies_at(t):
            return None
        k = self.index_at(t)
        if k < 0:
            return None
        return self.members[(k // self.boundaries_per_turn) % len(self.members)]

    def _open_pieces(
        self, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        """``[start, end)`` cut to where the restrictions admit it."""
        window = self._window
        if window is None:
            return [(start, end)] if start < end else []
        pieces: list[tuple[datetime, datetime]] = []
        cursor = start
        while cursor < end:
            try:
                flip = window.next_change(cursor)
            except CalendarRangeError:
                # No change of containment is representable after `cursor`
                # (the window's contract): it holds to the calendar's end. An
                # unreadable `cursor` is refused by contains() below.
                flip = None
            stop = end if flip is None or flip > end else flip
            if window.contains(cursor):
                pieces.append((cursor, stop))
            cursor = stop
        return pieces

    def covers(self, start: datetime, end: datetime) -> list[Cover]:
        """Every interval this layer puts somebody on call within ``[start, end)``."""
        lo = max(start, self.valid_from)
        hi = end if self.valid_until is None else min(end, self.valid_until)
        if lo >= hi:
            return []
        first = self.boundary_within(0)
        if first is None or first >= hi:
            return []
        cursor = max(lo, first)
        k = self.index_at(cursor)
        turn = k // self.boundaries_per_turn
        found: list[Cover] = []
        while True:
            turn_start = self.boundary_within(turn * self.boundaries_per_turn)
            if turn_start is None or turn_start >= hi:
                break
            turn_end = self.boundary_within((turn + 1) * self.boundaries_per_turn)
            stop = hi if turn_end is None else min(turn_end, hi)
            user = self.members[turn % len(self.members)]
            for a, b in self._open_pieces(max(turn_start, lo), stop):
                found.append(Cover(user, a, b, CoverKind.LAYER, self.position))
            if turn_end is None:
                break
            turn += 1
        return found


@dataclass(frozen=True, slots=True)
class ScheduleDefinition:
    """A schedule's layers (every version that matters to a horizon) and its
    overrides — the whole input of resolution."""

    rotations: tuple[Rotation, ...]
    overrides: tuple[Cover, ...] = ()
    _precedence: tuple[Rotation, ...] = field(init=False, repr=False, compare=False)
    """The rotations in the order :func:`resolve` asks them: highest position
    first, a position's versions by start — sorted once, not per lookup."""

    def __post_init__(self) -> None:
        object_setattr(
            self,
            "_precedence",
            tuple(sorted(self.rotations, key=_by_position_desc)),
        )


def _override_at(definition: ScheduleDefinition, t: datetime) -> Cover | None:
    for override in definition.overrides:
        if override.start <= t < override.end:
            return override
    return None


def resolve(definition: ScheduleDefinition, t: datetime) -> OnCall | None:
    """Who is on call at instant ``t``, or None when nobody is."""
    at = utc_instant(t, "t")
    override = _override_at(definition, at)
    if override is not None:
        return OnCall(override.user_id, CoverKind.OVERRIDE, -1)
    for rotation in definition._precedence:
        user = rotation.user_at(at)
        if user is not None:
            return OnCall(user, CoverKind.LAYER, rotation.position)
    return None


def _by_position_desc(rotation: Rotation) -> tuple[int, datetime]:
    return (-rotation.position, rotation.valid_from)


@dataclass(frozen=True, slots=True)
class _Layout:
    """A horizon's covers, per source, and the instants where any begins or
    ends — what :func:`materialize` and :func:`coverage` both sweep, so the
    two cannot disagree about where a source starts or stops."""

    layers: list[list[Cover]]
    """Each position's covers, highest position first, sorted by start."""
    starts: list[list[datetime]]
    overrides: list[Cover]
    override_starts: list[datetime]
    points: list[datetime]
    """Every cut in ``[lo, hi]``, sorted; between two consecutive ones every
    source is either on or off throughout."""


def horizon(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """``[start, end)`` as UTC instants, or the ValueError naming why it is no
    horizon: reversed, or longer than :data:`MATERIALIZE_MAX`. Every layout
    reads its horizon through this, and so does a caller checking one first."""
    lo = utc_instant(start, "start")
    hi = utc_instant(end, "end")
    if hi < lo:
        raise ValueError("a horizon ends after it starts")
    if hi - lo > MATERIALIZE_MAX:
        raise ValueError(
            f"a horizon is at most {MATERIALIZE_MAX.days} days; lay out a longer "
            "one in pieces"
        )
    return lo, hi


def _layout(definition: ScheduleDefinition, lo: datetime, hi: datetime) -> _Layout:
    # Versions of one position never share an instant (the ledger's
    # constraint), so their covers interleave cleanly in one list.
    by_position: dict[int, list[Cover]] = {}
    for rotation in definition.rotations:
        by_position.setdefault(rotation.position, []).extend(rotation.covers(lo, hi))
    layers = [
        sorted(by_position[position], key=_cover_start)
        for position in sorted(by_position, reverse=True)
    ]
    overrides = sorted(
        (
            Cover(o.user_id, max(o.start, lo), min(o.end, hi), CoverKind.OVERRIDE, -1)
            for o in definition.overrides
            if o.start < hi and o.end > lo
        ),
        key=_cover_start,
    )
    cuts = {lo, hi}
    for covers in layers:
        for cover in covers:
            cuts.add(cover.start)
            cuts.add(cover.end)
    for override in overrides:
        cuts.add(override.start)
        cuts.add(override.end)
    return _Layout(
        layers=layers,
        starts=[[cover.start for cover in covers] for covers in layers],
        overrides=overrides,
        override_starts=[o.start for o in overrides],
        points=sorted(cut for cut in cuts if lo <= cut <= hi),
    )


def _covering(covers: list[Cover], starts: list[datetime], a: datetime) -> Cover | None:
    index = bisect_right(starts, a) - 1
    if index >= 0 and a < covers[index].end:
        return covers[index]
    return None


def materialize(
    definition: ScheduleDefinition, start: datetime, end: datetime
) -> list[Cover]:
    """Who is on call over ``[start, end)``, as sorted, non-overlapping
    intervals; an instant inside no interval is a gap. Adjacent intervals of
    one person from one source are merged.

    Raises:
        ValueError: ``end`` before ``start``, or a horizon longer than
            :data:`MATERIALIZE_MAX` (lay a longer one out in pieces).
    """
    lo, hi = horizon(start, end)
    layout = _layout(definition, lo, hi)
    merged: list[Cover] = []
    for a, b in zip(layout.points, layout.points[1:], strict=False):
        winner = _covering(layout.overrides, layout.override_starts, a)
        if winner is None:
            for covers, starts in zip(layout.layers, layout.starts, strict=True):
                winner = _covering(covers, starts, a)
                if winner is not None:
                    break
        if winner is None:
            continue
        last = merged[-1] if merged else None
        if (
            last is not None
            and last.end == a
            and last.user_id == winner.user_id
            and last.kind is winner.kind
            and last.position == winner.position
        ):
            merged[-1] = Cover(last.user_id, last.start, b, last.kind, last.position)
        else:
            merged.append(Cover(winner.user_id, a, b, winner.kind, winner.position))
    return merged


@dataclass(frozen=True, slots=True)
class Span:
    """``[start, end)``."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class CoverageReport:
    """Where a schedule leaves ``[start, end)`` uncovered, and where it covers
    it with no second source behind the one on call.

    ``gaps`` are the instants nobody is on call. ``thin`` are the instants
    exactly one source (one layer, or an override with no layer beneath it)
    has somebody — a single point of failure: if that person cannot answer,
    the schedule names nobody else. Both are exact: they are cut at every
    instant a source begins or ends, never sampled.
    """

    start: datetime
    end: datetime
    gaps: tuple[Span, ...]
    thin: tuple[Span, ...]

    @property
    def covered(self) -> bool:
        """Whether every instant of the horizon has somebody on call."""
        return not self.gaps


def _extend(spans: list[Span], a: datetime, b: datetime) -> None:
    if spans and spans[-1].end == a:
        spans[-1] = Span(spans[-1].start, b)
    else:
        spans.append(Span(a, b))


def coverage(
    definition: ScheduleDefinition, start: datetime, end: datetime
) -> CoverageReport:
    """The exact gaps and single-source spans of ``[start, end)`` (claim I1).

    Raises:
        ValueError: as :func:`materialize`.
    """
    lo, hi = horizon(start, end)
    layout = _layout(definition, lo, hi)
    gaps: list[Span] = []
    thin: list[Span] = []
    points = layout.points or [lo, hi]
    for a, b in zip(points, points[1:], strict=False):
        depth = 1 if _covering(layout.overrides, layout.override_starts, a) else 0
        for covers, starts in zip(layout.layers, layout.starts, strict=True):
            if _covering(covers, starts, a) is not None:
                depth += 1
        if depth == 0:
            _extend(gaps, a, b)
        elif depth == 1:
            _extend(thin, a, b)
    return CoverageReport(start=lo, end=hi, gaps=tuple(gaps), thin=tuple(thin))


def _cover_start(cover: Cover) -> datetime:
    return cover.start


async def load_definition(
    schedule_id: int, start: datetime, end: datetime, *, db: Database
) -> ScheduleDefinition:
    """The schedule's layer versions and overrides that share an instant with
    ``[start, end)``, as the plain values :func:`resolve` and
    :func:`materialize` take. Run inside the organization's context."""
    lo = utc_instant(start, "start")
    hi = utc_instant(end, "end")
    versions = (
        await ScheduleLayer.objects.using(db)
        .filter(schedule_id=schedule_id)
        .overlapping(lo, hi)
        .order_by("position", "valid_from")
        .all()
    )
    ids = [version.id for version in versions]
    members: dict[int, list[tuple[int, int]]] = {}
    handoffs: dict[int, list[int]] = {}
    spans: dict[int, list[tuple[int, int]]] = {}
    if ids:
        for row in await LayerMember.objects.using(db).filter(layer_id__in=ids).all():
            members.setdefault(row.layer_id, []).append((row.position, row.user_id))
        for row in await LayerHandoff.objects.using(db).filter(layer_id__in=ids).all():
            handoffs.setdefault(row.layer_id, []).append(row.minute_of_day)
        for row in (
            await LayerRestriction.objects.using(db).filter(layer_id__in=ids).all()
        ):
            spans.setdefault(row.layer_id, []).append(
                (row.start_minute, row.end_minute)
            )
    rotations = tuple(
        Rotation(
            position=version.position,
            zone=version.zone,
            start_date=version.start_date,
            handoffs=tuple(sorted(handoffs.get(version.id, ()))),
            members=tuple(user for _turn, user in sorted(members.get(version.id, ()))),
            valid_from=version.valid_from,
            valid_until=version.valid_until,
            start_index=version.start_index,
            boundaries_per_turn=version.boundaries_per_turn,
            restrictions=tuple(sorted(spans.get(version.id, ()))),
            name=version.name,
        )
        for version in versions
        if handoffs.get(version.id) and members.get(version.id)
    )
    overrides = tuple(
        Cover(row.user_id, row.valid_from, row.valid_until, CoverKind.OVERRIDE, -1)
        for row in await Override.objects.using(db)
        .filter(schedule_id=schedule_id)
        .overlapping(lo, hi)
        .order_by("valid_from")
        .all()
        if row.valid_until is not None
    )
    return ScheduleDefinition(rotations=rotations, overrides=overrides)


# Built and read on every lookup from every thread: a class nobody pinned is a
# reference count every thread shares on each instance built and each method
# read through it (rule: pinned classes, docs/performance-ramp.md).
for _cls in (
    Cover,
    OnCall,
    Rotation,
    ScheduleDefinition,
    _Layout,
    Span,
    CoverageReport,
):
    pin_class(_cls)
del _cls

__all__ = [
    "LAST_INSTANT",
    "MATERIALIZE_MAX",
    "Cover",
    "CoverKind",
    "CoverageReport",
    "OnCall",
    "Rotation",
    "ScheduleDefinition",
    "Span",
    "ahead",
    "coverage",
    "horizon",
    "load_definition",
    "materialize",
    "resolve",
    "restriction_window",
]
