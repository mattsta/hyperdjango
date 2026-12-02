"""Civil time — UTC instants, named zones, the local week and offset transitions.

The one owner of the time questions every calendar-aware module asks, so each
has one answer:

* :func:`utc_instant` — an aware ``datetime`` as a UTC instant. A naive one
  names no instant (which midnight it is depends on a zone it does not carry),
  so it is refused, never assumed to be UTC — with ``ValueError``, the one
  naive refusal every civil function shares.
* :func:`add_months` — the calendar-month step (``CalendarRangeError`` past
  years 1..9999), and :func:`utc_truncate` / :class:`TruncUnit` — the start of
  the UTC minute, hour, day or month an instant falls in
  (``date_trunc(unit, at, 'UTC')``): the one step and the one bucket every
  tiling, partition, meter and rollup reads.
* :func:`zone_info` — a zone NAME resolved to its :class:`~zoneinfo.ZoneInfo`,
  once per process. The objects are pinned (:mod:`hyperdjango.immortal`):
  every local reading a request makes stores a reference to its zone, and an
  ordinary zone object read from many threads is one contended reference
  count. An unknown name is refused naming it.
* :class:`Weekday` and :func:`wall_minute_of_week` — the local week: Monday
  00:00 is minute 0, the week has :data:`MINUTES_PER_WEEK` minutes, and the
  formula lives here and nowhere else. In SQL the same number is
  ``(EXTRACT(ISODOW FROM ts AT TIME ZONE tz) - 1) * 1440 + EXTRACT(HOUR ...) *
  60 + EXTRACT(MINUTE ...)`` — ISODOW counts Monday as 1.
* :class:`ZoneClock` (:func:`zone_clock`) — a zone's offsets read from
  per-month tables built once and shared: the wall clock an instant reads
  (:meth:`~ZoneClock.wall`), the instant a wall clock names
  (:meth:`~ZoneClock.instant`; local midnight of a date is
  :meth:`~ZoneClock.midnight`, the one local-midnight rule) and the next offset change
  (:meth:`~ZoneClock.next_change`, :func:`next_offset_change`). They answer
  exactly what ``astimezone`` answers, from tables rather than from the zone's
  shared offset objects, so a request path reading wall clocks scales with
  its threads, and a search over days costs table lookups rather than an
  offset probe per hour.

Error convention (the platform's, applied to every calendar module): a value
of the wrong TYPE raises :class:`TypeError`; a value of the right type that the
domain refuses raises :class:`ValueError` — :class:`CalendarRangeError` when
the refusal is that the answer falls outside the calendar ``datetime`` can
represent (years 1 through 9999, in UTC and in the zone asked about).
"""

from __future__ import annotations

import threading
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hyperdjango.enums import IntEnum, StrEnum
from hyperdjango.immortal_compat import immortal, pin_constants

__all__ = [
    "MINUTES_PER_DAY",
    "MINUTES_PER_WEEK",
    "OFFSET_SEARCH_MAX",
    "ONE_MICROSECOND",
    "TRANSITION_TABLE_MAX_MONTHS",
    "CalendarRangeError",
    "TruncUnit",
    "ZoneClock",
    "Weekday",
    "add_months",
    "local_reading",
    "minute_of_week",
    "next_offset_change",
    "transition_table_count",
    "utc_truncate",
    "utc_microseconds",
    "utc_instant",
    "wall_minute_of_week",
    "zone_clock",
    "zone_info",
]

MINUTES_PER_DAY = 1440
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY
ONE_MICROSECOND = timedelta(microseconds=1)

#: How many (zone, month) offset-transition tables the process keeps. A table
#: is built once and never evicted — it is pinned, and a pinned object cannot
#: be freed — so the count is bounded here: a month past the bound is still
#: answered exactly, it is only built again per call instead of read. A whole
#: century for each of thirteen zones fits; the months a server is actually
#: asked about — this year and the next, in the zones its windows use — are a
#: few dozen.
TRANSITION_TABLE_MAX_MONTHS = 16_384

#: The longest span one :func:`next_offset_change` call searches: a year,
#: thirteen monthly tables at most.
OFFSET_SEARCH_MAX = timedelta(days=366)
# The last start from which a full search span is still inside the calendar;
# a later start cannot be searched past the bound however far it asks.
_LAST_SEARCH_START = datetime.max.replace(tzinfo=UTC) - OFFSET_SEARCH_MAX

# The table probes the zone's offset at this step and bisects each step whose
# offset differs. tzdb has no two offset transitions within one hour of each
# other, so a step this long cannot step over a pair of them.
_TRANSITION_PROBE = timedelta(hours=1)


class CalendarRangeError(ValueError):
    """The answer falls outside the calendar ``datetime`` represents.

    Years run from 1 to 9999, in UTC and in the zone a reading is made in: a
    window of a tiling that would close in year 10000, or an instant whose
    wall clock in a zone east of UTC would read year 10000, has no
    ``datetime`` to be.
    """


class Weekday(IntEnum):
    """ISO weekday numbering as :meth:`datetime.date.weekday` returns it."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


def utc_instant(ts: datetime, what: str) -> datetime:
    """``ts`` as a UTC instant.

    Raises:
        TypeError: ``ts`` is not a ``datetime`` (a ``date`` names a day, not
            an instant).
        ValueError: ``ts`` is naive.
        CalendarRangeError: ``ts`` in UTC falls outside years 1..9999.
    """
    if not isinstance(ts, datetime):
        raise TypeError(
            f"{what} must be a timezone-aware datetime, got {type(ts).__name__} {ts!r}"
        )
    tz = ts.tzinfo
    if tz is UTC:
        # Already an instant in UTC, the common case: returned as it is,
        # without asking the zone for its offset — a call whose shared
        # result does not scale across threads (see ZoneClock).
        return ts
    if tz is None or ts.utcoffset() is None:
        raise ValueError(f"{what} must be a timezone-aware datetime, got naive {ts!r}")
    try:
        return ts.astimezone(UTC)
    except OverflowError as exc:
        raise CalendarRangeError(
            f"{what} {ts.isoformat()} is outside the representable calendar in UTC "
            "(years 1..9999)"
        ) from exc


# Zone name -> its pinned ZoneInfo. A name is only stored once ZoneInfo has
# resolved it to a tzdb file, so the table is bounded by the zone database
# (a few hundred names), not by what callers pass.
_ZONES: dict[str, ZoneInfo] = immortal({})
_ZONES_LOCK = threading.Lock()


def zone_info(key: str) -> ZoneInfo:
    """The pinned :class:`ZoneInfo` named ``key``.

    Raises:
        TypeError: ``key`` is not a string.
        ValueError: no zone of that name exists.
    """
    found = _ZONES.get(key)
    if found is not None:
        return found
    if not isinstance(key, str):
        raise TypeError(
            f"a time zone is named by a str, got {type(key).__name__} {key!r}"
        )
    try:
        zone = ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        # OSError: a key naming a tzdata DIRECTORY ("America") or an
        # unreadable entry reaches the filesystem and fails there.
        raise ValueError(f"unknown time zone {key!r}") from exc
    with _ZONES_LOCK:
        held = _ZONES.get(key)
        if held is None:
            held = immortal(zone)
            _ZONES[immortal("".join([key[:1], key[1:]]))] = held
    return held


def local_reading(t: datetime, zone: ZoneInfo) -> datetime:
    """The wall clock instant ``t`` reads in ``zone`` (an aware datetime):
    the reading whose own offset names ``t`` again.

    ``t`` may carry any zone: it is read as the instant it names (normalised
    to UTC first, which is exact). The check below compares walls in UTC, and
    a caller that passed an instant already in ``zone`` -- a schedule's own
    "after" -- got a reading rebuilt one offset away. A naive ``t`` names no
    instant and is refused.

    ``astimezone`` gives that reading everywhere but one place, which is
    repaired here. zoneinfo's ``fromutc`` (C and Python alike) evaluates a
    zone's rule footer for the UTC year of the instant only. A footer whose
    year opens before the UTC year does is then read at the wrong rule for
    the hours in between: Casablanca and El Aaiun after their last listed
    transition (2087) are ``XXX-2<+01>-1,0/0,J365/23`` — tzdata's permanent
    DST, +01 all year — and every year's +01 opens at Dec 31 22:00Z, so
    ``astimezone`` reads 22:00-24:00Z of each Dec 31 at the unused standard
    offset +02 (22:00Z reads Jan 1 00:00+01:00, a wall whose own offset names
    23:00Z). The offset that reading states is the one in force (zoneinfo's
    wall-to-offset path reads the wall's own year), so the reading is rebuilt
    at it, with the fold that states it.

    Raises:
        ValueError: ``t`` is naive -- refused by :func:`utc_instant`, the one
            naive check, so every civil function refuses it the same way.
        CalendarRangeError: that wall clock would read outside years 1..9999.
        ValueError: no reading of the zone names ``t`` (the zone's rules
            leave the instant without a wall clock).
    """
    if t.tzinfo is not UTC:
        t = utc_instant(t, "local_reading's instant")
    try:
        local = t.astimezone(zone)
        offset = local.utcoffset()
        if offset is None:  # a ZoneInfo reading always has an offset
            raise ValueError(f"zone {zone.key!r} gave no offset at {t.isoformat()}")
        if local.replace(tzinfo=None) - offset == t.replace(tzinfo=None):
            return local
        wall = (t + offset).replace(tzinfo=zone)
    except OverflowError as exc:
        raise CalendarRangeError(
            f"{t.isoformat()} in {zone.key} reads outside the representable "
            "calendar (years 1..9999)"
        ) from exc
    for fold in (0, 1):
        reading = wall.replace(fold=fold)
        if reading.utcoffset() == offset:
            return reading
    raise ValueError(
        f"zone {zone.key!r} has no wall clock naming {t.isoformat()}: "
        f"astimezone read {local.isoformat()}"
    )


def utc_microseconds(t: datetime) -> int:
    """UTC instant ``t`` as integer microseconds from 0001-01-01T00:00Z.

    Differences of these are exact lengths. They are computed from the
    instant's fields in integer arithmetic rather than as ``t - other`` (a
    ``timedelta``): building any ``timedelta`` measured 19 % of the machine's
    control at eight threads, the field arithmetic at control.
    """
    return (
        (t.toordinal() * 86_400 + t.hour * 3_600 + t.minute * 60 + t.second) * 1_000_000
    ) + t.microsecond


# ── Calendar steps and UTC buckets ────────────────────────────────────────

_FIRST_YEAR = 1
_LAST_YEAR = 9999


def add_months(day: date, months: int) -> date:
    """The first day of the month ``months`` after ``day``'s month (before it
    when negative): the one calendar-month step every tiling, partition and
    bucket takes. Only ``day``'s year and month are read.

    Raises:
        CalendarRangeError: that month falls outside years 1..9999.
    """
    index = day.year * 12 + (day.month - 1) + months
    year = index // 12
    if not _FIRST_YEAR <= year <= _LAST_YEAR:
        raise CalendarRangeError(
            f"a month boundary would fall in year {year}: outside the "
            "representable calendar (years 1..9999)"
        )
    return date(year, index % 12 + 1, 1)


class TruncUnit(StrEnum):
    """The UTC buckets :func:`utc_truncate` floors an instant to."""

    MINUTE = "minute"
    HOUR = "hour"
    DAY = "day"
    MONTH = "month"


def utc_truncate(at: datetime, unit: TruncUnit) -> datetime:
    """The start of the UTC ``unit`` holding instant ``at``, in UTC — what
    PostgreSQL's ``date_trunc(unit, at, 'UTC')`` answers. A naive ``at`` names
    no instant and is refused (:func:`utc_instant`)."""
    t = utc_instant(at, "at")
    if unit is TruncUnit.MINUTE:
        return t.replace(second=0, microsecond=0)
    if unit is TruncUnit.HOUR:
        return t.replace(minute=0, second=0, microsecond=0)
    if unit is TruncUnit.DAY:
        return datetime(t.year, t.month, t.day, tzinfo=UTC)
    return datetime(t.year, t.month, 1, tzinfo=UTC)


def wall_minute_of_week(local: datetime) -> int:
    """The minute of the local week a wall-clock reading shows: ``[0, 10080)``,
    Monday 00:00 = 0. Only its date, hour and minute are read (seconds floor);
    it may be aware or naive."""
    return local.weekday() * MINUTES_PER_DAY + local.hour * 60 + local.minute


def minute_of_week(at: datetime, zone: str) -> int:
    """The local minute of the week instant ``at`` reads in ``zone``:
    ``[0, 10080)``, Monday 00:00 = 0. Seconds are floored. A naive ``at`` is
    refused."""
    return wall_minute_of_week(local_reading(utc_instant(at, "at"), zone_info(zone)))


# ── Zone clocks: offsets from shared tables ───────────────────────────────

# Every offset is inside (-24h, +24h): the instant reading a wall clock lies
# within a day of it, and two days bound every offset it can have.
_TWO_DAYS = timedelta(days=2)
_ONE_DAY = timedelta(days=1)
_LAST_MONTH = 9999 * 12 + 11  # month index of 9999-12
_FIRST_INSTANT = datetime.min.replace(tzinfo=UTC)
_LAST_INSTANT = datetime.max.replace(tzinfo=UTC)
# A wall time read as UTC inside these is two days from both ends, so the
# offsets around it are searched whole; outside them the search stops at the
# calendar's end. Pinned instants, compared — never a subtraction per call.
_SPANS_WHOLE_FROM = _FIRST_INSTANT + _TWO_DAYS
_SPANS_WHOLE_UNTIL = _LAST_INSTANT - _TWO_DAYS
# (offset in force at the month's first instant, the transition instants of
# the month, the offset in force from each). ``None`` as the first offset: the
# month opens where the zone's wall clock is outside the calendar.
type _MonthTable = tuple[timedelta | None, tuple[datetime, ...], tuple[timedelta, ...]]

# Tables built across every clock; bounded by TRANSITION_TABLE_MAX_MONTHS.
_TABLES_LOCK = threading.Lock()
_TABLES_HELD = [0]


def _offset(zone: ZoneInfo, at: datetime) -> timedelta | None:
    """The UTC offset in force at UTC instant ``at``, read through
    :func:`local_reading` (the one reading that names ``at`` again); ``None``
    where the wall clock would read outside the representable calendar."""
    try:
        return local_reading(at, zone).utcoffset()
    except CalendarRangeError:
        return None


def _month_bounds(index: int) -> tuple[datetime, datetime]:
    """UTC ``[start, stop]`` of month ``index`` (``year * 12 + month - 1``);
    the last month stops at ``datetime.max``."""
    start = datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)
    if index >= _LAST_MONTH:
        return start, datetime.max.replace(tzinfo=UTC)
    following = index + 1
    return start, datetime(following // 12, following % 12 + 1, 1, tzinfo=UTC)


def _probe_month(zone: ZoneInfo, index: int) -> _MonthTable:
    """Month ``index`` of ``zone``: the offset at its first instant, and every
    instant ``t`` in ``(start, stop]`` at which the offset differs from the
    offset just before ``t`` (to the microsecond) with the offset from ``t``."""
    start, stop = _month_bounds(index)
    instants: list[datetime] = []
    offsets: list[timedelta] = []
    probe = start
    first = offset = _offset(zone, probe)
    while probe < stop:
        # Compared before adding: the last month stops at datetime.max, and a
        # probe an hour past it does not exist.
        step = probe + _TRANSITION_PROBE if stop - probe > _TRANSITION_PROBE else stop
        after = _offset(zone, step)
        if after != offset and offset is not None and after is not None:
            low, high = probe, step
            while high - low > ONE_MICROSECOND:
                middle = low + (high - low) // 2
                if _offset(zone, middle) == offset:
                    low = middle
                else:
                    high = middle
            instants.append(high)
            offsets.append(after)
        probe, offset = step, after
    return first, tuple(instants), tuple(offsets)


def _reading_of(
    spans: list[tuple[datetime, timedelta]], w: datetime, later: bool
) -> datetime | None:
    """The instant whose reading is ``w`` (a wall time read as UTC) — the
    first of them, or the last when ``later`` — or ``None`` when the clock
    never shows it. The fold is read, never assumed: a caller naming the
    second reading of a repeated hour is answered with it."""
    found: datetime | None = None
    for position, (begins, offset) in enumerate(spans):
        ends = spans[position + 1][0] if position + 1 < len(spans) else None
        try:
            u = w - offset
        except OverflowError:
            # At this offset `w` names an instant past the calendar's end:
            # not a reading there is a datetime for.
            continue
        if begins <= u and (ends is None or u < ends):
            if found is None or (u > found if later else u < found):
                found = u
    return found


def _jump_over(
    spans: list[tuple[datetime, timedelta]], w: datetime
) -> tuple[datetime, timedelta, timedelta] | None:
    """The jump forward that skips ``w`` (a wall time read as UTC): its
    instant and the offsets before and after it; ``None`` when none does."""
    for position in range(1, len(spans)):
        jump, after = spans[position]
        before = spans[position - 1][1]
        try:
            skipped = jump + before <= w < jump + after
        except OverflowError:
            # The jump's wall time is past the calendar's end, so no wall
            # time inside it is skipped by this jump.
            continue
        if skipped:
            return jump, before, after
    return None


@dataclass(slots=True, eq=False)
class ZoneClock:
    """One zone's UTC offsets, read from month tables the process shares.

    ``datetime.astimezone``, ``utcoffset`` and the zone's ``fromutc`` hand every
    reading thread a new reference to objects the zone shares — its offset
    ``timedelta`` s — so a request path that reads wall clocks through them
    does not scale past a thread or two (measured at 13-17 % of the machine's
    control at eight threads). A clock answers the same questions from pinned
    per-month tables — an offset probe per hour, bisected to the microsecond,
    built once per (zone, month) — with ``datetime + timedelta``, which
    parallelises. Every answer equals what ``astimezone`` gives (tested zone by
    zone); where a table cannot be kept (:data:`TRANSITION_TABLE_MAX_MONTHS`
    reached) the clock asks the zone directly, correct and merely slower.

    One clock per zone name, pinned: :func:`zone_clock`.
    """

    zone: ZoneInfo
    key: str = field(init=False)
    _months: dict[int, _MonthTable] = field(init=False)
    _lock: threading.Lock = field(init=False)

    def __post_init__(self) -> None:
        self.key = self.zone.key
        self._months = immortal({})
        self._lock = threading.Lock()

    def _table(self, index: int, build_uncached: bool) -> _MonthTable | None:
        """Month ``index``'s table: the kept one, else built and kept while
        the bound allows; past it, built anyway when ``build_uncached``, else
        ``None`` (the caller asks the zone instead)."""
        found = self._months.get(index)
        if found is not None:
            return found
        with _TABLES_LOCK:
            full = _TABLES_HELD[0] >= TRANSITION_TABLE_MAX_MONTHS
        if full and not build_uncached:
            return None
        table = _probe_month(self.zone, index)
        if full:
            return table
        with self._lock:
            held = self._months.get(index)
            if held is not None:
                return held
            with _TABLES_LOCK:
                if _TABLES_HELD[0] >= TRANSITION_TABLE_MAX_MONTHS:
                    return table
                _TABLES_HELD[0] += 1
            first, instants, offsets = table
            for value in (*instants, *offsets):
                immortal(value)
            if first is not None:
                immortal(first)
            immortal(instants)
            immortal(offsets)
            self._months[immortal(index)] = immortal(table)
        return table

    def offset_at(self, t: datetime) -> timedelta:
        """The UTC offset in force at UTC instant ``t``.

        Raises:
            CalendarRangeError: the wall clock at ``t`` would read outside
                years 1..9999.
        """
        table = self._table(t.year * 12 + t.month - 1, False)
        if table is not None:
            first, instants, offsets = table
            position = bisect_right(instants, t)
            if position:
                return offsets[position - 1]
            if first is not None:
                return first
        offset = local_reading(t, self.zone).utcoffset()
        if offset is None:  # a ZoneInfo reading always has an offset
            raise ValueError(f"zone {self.key!r} gave no offset at {t.isoformat()}")
        return offset

    def wall(self, t: datetime) -> datetime:
        """The wall clock UTC instant ``t`` reads in the zone, as a naive
        ``datetime`` — the same reading as ``t.astimezone(zone)``.

        Raises:
            CalendarRangeError: that reading is outside years 1..9999.
        """
        offset = self.offset_at(t)
        try:
            return (t + offset).replace(tzinfo=None)
        except OverflowError as exc:
            raise CalendarRangeError(
                f"{t.isoformat()} in {self.key} reads outside the representable "
                "calendar (years 1..9999)"
            ) from exc

    def instant(self, wall: datetime) -> datetime:
        """The UTC instant at which the zone's wall clock reads naive ``wall``,
        by the rule ``datetime`` applies to ``wall.fold`` (PEP 495) — the same
        instant as ``wall.replace(tzinfo=zone).astimezone(UTC)``. When the
        clock falls back and reads ``wall`` twice, ``fold=0`` is the first
        reading and ``fold=1`` the second; when a jump forward skips ``wall``,
        ``fold=0`` reads it at the offset in force before the jump and
        ``fold=1`` at the offset in force after it. A reading the clock shows
        once is that one instant whatever the fold.

        Raises:
            CalendarRangeError: the instant is outside years 1..9999.
        """
        w = wall.replace(tzinfo=UTC)
        spans = self._spans_around(w, wall)
        later = wall.fold == 1
        found = _reading_of(spans, w, later)
        if found is not None:
            return found
        # Skipped: the jump moves the clock from before `wall` to after it;
        # fold=0 reads `wall` at the offset in force before the jump, fold=1
        # at the offset in force after it.
        skip = _jump_over(spans, w)
        if skip is not None:
            _jump, before, after = skip
            return w - (after if later else before)
        raise self._no_reading(w, wall)

    def midnight(self, day: date) -> datetime:
        """The UTC instant local midnight starts ``day`` in the zone — the
        first reading of it when the clock falls back over it, and, when a
        jump skips it, the instant :meth:`instant` names for the skipped wall
        (the offset in force before the jump). The one local-midnight rule:
        tilings and time-window partitions both read their boundaries here.

        Raises:
            CalendarRangeError: the instant is outside years 1..9999.
        """
        return self.instant(datetime(day.year, day.month, day.day))

    def at_or_after(self, wall: datetime) -> datetime:
        """The first instant at which the zone's wall clock reads naive
        ``wall`` or later: the boundary a wall time names.

        A wall time the clock shows is its FIRST reading — the earlier of the
        two across a fall back (PEP 495 ``fold=0``), whatever ``wall.fold``
        says. A wall time a jump forward skips is the instant of that jump:
        the first instant whose reading is past it. That is where a
        :class:`~hyperdjango.windows.WeeklyWindow` span starting or ending at
        ``wall`` toggles on a jump day, so a boundary computed here and a
        window edge at the same wall time are the same instant — where
        :meth:`instant`'s RFC 5545 reading of a skipped time (the offset
        before the jump: 02:30 reads 03:30) lands later than the window's
        edge. Turns that end at wall times computed this way tile time with
        no gap and no overlap, on every day of every zone.

        Raises:
            CalendarRangeError: the instant is outside years 1..9999.
        """
        first = wall.replace(fold=0)
        w = first.replace(tzinfo=UTC)
        spans = self._spans_around(w, first)
        found = _reading_of(spans, w, False)
        if found is not None:
            return found
        skip = _jump_over(spans, w)
        if skip is not None:
            return skip[0]
        raise self._no_reading(w, first)

    def _spans_around(
        self, w: datetime, wall: datetime
    ) -> list[tuple[datetime, timedelta]]:
        """Every ``(begins, offset)`` in force within two days of ``w`` — the
        wall time ``wall`` read as if it were UTC.

        Every offset is inside (-24h, +24h), so an instant reading ``wall``
        lies within a day of ``w``, and the offsets in force over
        ``[w - 2 days, w + 2 days]`` are every offset it can have.

        Near the calendar's ends the search stops at them: past an end there
        is no instant, so no offset there can name one. Where the zone's clock
        reads before year 1 at the calendar's first instant (a zone west of
        UTC), the search starts at the first instant it reads inside it.

        Raises:
            CalendarRangeError: the offsets around ``w`` cannot be read inside
                years 1..9999.
        """
        try:
            edge = w - _TWO_DAYS if w >= _SPANS_WHOLE_FROM else self._first_readable()
            spans: list[tuple[datetime, timedelta]] = [(edge, self.offset_at(edge))]
            stop = w + _TWO_DAYS if w <= _SPANS_WHOLE_UNTIL else _LAST_INSTANT
            cursor = edge
            while True:
                change = self.next_change(cursor, stop)
                if change is None:
                    break
                spans.append((change, self.offset_at(change)))
                cursor = change
        except OverflowError as exc:
            raise CalendarRangeError(
                f"{wall.isoformat()} in {self.key} names no instant inside the "
                "representable calendar (years 1..9999)"
            ) from exc
        return spans

    def _no_reading(self, w: datetime, wall: datetime) -> ValueError:
        """Why ``wall`` names no instant: within two days of the calendar's
        ends, because the instant it would name is past one of them
        (:class:`CalendarRangeError`); elsewhere every wall time has a reading
        or is skipped, so this is the zone answering nothing."""
        if w < _SPANS_WHOLE_FROM or w > _SPANS_WHOLE_UNTIL:
            return CalendarRangeError(
                f"{wall.isoformat()} in {self.key} names no instant inside the "
                "representable calendar (years 1..9999)"
            )
        return ValueError(f"zone {self.key!r}: no reading of {wall.isoformat()}")

    def _first_readable(self) -> datetime:
        """The calendar's first instant the zone's clock reads inside it: the
        first instant itself, or — west of UTC, where that instant reads in
        year 0 — the instant the clock first reads 0001-01-01 00:00.

        tzdb's earliest offset for every zone is its local mean time, which
        holds for centuries after year 1, so the offset a day in is the one at
        the start; that is checked, never assumed.

        Raises:
            CalendarRangeError: no such instant found within the first day.
        """
        try:
            self.offset_at(_FIRST_INSTANT)
        except CalendarRangeError:
            pass
        else:
            return _FIRST_INSTANT
        offset = self.offset_at(_FIRST_INSTANT + _ONE_DAY)
        start = _FIRST_INSTANT - offset
        if self.offset_at(start) != offset:
            raise CalendarRangeError(
                f"zone {self.key!r}: no reading inside the representable calendar "
                "(years 1..9999) at its first day"
            )
        return start

    def next_change(self, start: datetime, stop: datetime) -> datetime | None:
        """The first instant in ``(start, stop]`` at which the zone's UTC
        offset differs from the offset in force just before it; ``None`` when
        it holds throughout. ``start`` and ``stop`` are UTC instants.

        Raises:
            ValueError: the span is longer than :data:`OFFSET_SEARCH_MAX` — a
                search reads one table per month it crosses, so a longer one
                is refused rather than left to cost what its length costs.
        """
        if stop <= start:
            return None
        # Compared by adding a pinned span, not by subtracting: a subtraction
        # builds a timedelta per call (see utc_microseconds).
        if start < _LAST_SEARCH_START and stop > start + OFFSET_SEARCH_MAX:
            raise ValueError(
                f"offset search {start.isoformat()} -> {stop.isoformat()} is "
                f"longer than OFFSET_SEARCH_MAX ({OFFSET_SEARCH_MAX.days} days); "
                "search it in pieces"
            )
        # The month holding `start` keeps every transition in (its start, its
        # stop]: those after `start` are the candidates, then the months after.
        index = start.year * 12 + start.month - 1
        while index <= _LAST_MONTH:
            month_start, month_stop = _month_bounds(index)
            if month_start >= stop:
                return None
            table = self._table(index, True)
            if table is None:  # built uncached: never None here
                return None
            instants = table[1]
            position = bisect_right(instants, start)
            if position < len(instants):
                found = instants[position]
                return found if found <= stop else None
            if month_stop >= stop:
                return None
            index += 1
        return None


_CLOCKS: dict[str, ZoneClock] = immortal({})


def zone_clock(key: str) -> ZoneClock:
    """The pinned :class:`ZoneClock` of the zone named ``key``.

    Raises:
        TypeError: ``key`` is not a string.
        ValueError: no zone of that name exists.
    """
    found = _CLOCKS.get(key)
    if found is not None:
        return found
    zone = zone_info(key)
    with _ZONES_LOCK:
        held = _CLOCKS.get(key)
        if held is None:
            held = immortal(ZoneClock(zone))
            _CLOCKS[immortal("".join([key[:1], key[1:]]))] = held
    return held


def transition_table_count() -> int:
    """How many (zone, month) transition tables the process holds — at most
    :data:`TRANSITION_TABLE_MAX_MONTHS`. What a search built is read here, so
    a caller can see how much of the calendar an answer touched."""
    with _TABLES_LOCK:
        return _TABLES_HELD[0]


def next_offset_change(
    zone: ZoneInfo, start: datetime, stop: datetime
) -> datetime | None:
    """:meth:`ZoneClock.next_change` of ``zone``'s clock."""
    return zone_clock(zone.key).next_change(start, stop)


# The constants a reading uses, pinned: each is read per call from many threads.
pin_constants(
    globals(),
    (
        "UTC",
        "ONE_MICROSECOND",
        "_TWO_DAYS",
        "_TRANSITION_PROBE",
        "OFFSET_SEARCH_MAX",
        "MINUTES_PER_DAY",
        "MINUTES_PER_WEEK",
        "_LAST_MONTH",
        "_LAST_SEARCH_START",
    ),
)
