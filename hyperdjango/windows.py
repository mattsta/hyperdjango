"""Weekly recurring windows evaluated in a local time zone — a pricing primitive.

A rate card that says "09:00–17:00 weekdays, New York time" is not a pair of
UTC instants: it is a set of spans on the local week, and whether an instant
falls inside one depends on what the clock on the wall in that zone reads at
that instant. This module answers exactly that, and nothing about accounts,
listings or prices — a predicate or rate card references a
:class:`WeeklyWindow`, and :class:`WindowedChoice` picks between several.

The week
--------
A window's spans live on the local week as minutes from Monday 00:00:
``weekday * 1440 + hour * 60 + minute``, in ``[0, 10080)`` —
:func:`hyperdjango.civil.wall_minute_of_week`, the one formula. In SQL the
same number is ``(EXTRACT(ISODOW FROM ts AT TIME ZONE tz) - 1) * 1440 +
EXTRACT(HOUR FROM ts AT TIME ZONE tz) * 60 + EXTRACT(MINUTE FROM ts AT TIME
ZONE tz)`` (ISODOW counts Monday as 1), so spans stored as minute ranges —
``weekly_minutes`` is the merged set of them — and this module agree minute
for minute. The grain is the minute: seconds of the instant are floored, and a
span boundary with seconds is refused rather than silently truncated.

A span is half-open ``[start, end)`` and may cross midnight (Fri 22:00 → Sat
02:00) or the week wrap (Sun 22:00 → Mon 06:00). A span whose start equals its
end is refused — it is not "the whole week", it is nothing — and two spans of
one window that share any minute are refused by name, because an overlap is
always an authoring mistake and silently unioning it would hide the one that
was meant.

Daylight saving: the instant's actual wall clock decides
--------------------------------------------------------
Containment is decided by the local wall-clock minute the instant actually
shows in the zone (the offset in force at that instant). Two consequences,
stated because they are the only two DST cases and both are tested:

* **Spring forward.** Local 02:00–02:59 on the transition day does not exist,
  so no instant ever reads it. A span entirely inside the skipped hour is not
  open that day; a span that starts inside it (02:30 → 04:00) opens at the
  transition instant, the first instant whose wall clock reads past 02:30.
* **Fall back.** Local 01:00–01:59 occurs twice. Each instant reads the wall
  clock in force at that instant, so a span covering 01:30 is open during BOTH
  occurrences — two real hours of a one-hour wall span — and a span ending at
  01:30 closes at the first 01:30 and reopens when the clock falls back to
  01:00 if it started before that. Nothing is assigned by "the first" or "the
  second" occurrence; the wall clock is the rule.

:meth:`WeeklyWindow.next_change` honours both: the next instant at which
containment flips is either the next span boundary on the wall clock or an
offset transition of the zone at which the wall clock jumps across one.

Dated exceptions
----------------
A window may carry :class:`WindowException` s, each on one local calendar date
in the window's zone, that override the weekly pattern for that whole date
(local 00:00 up to the next local 00:00):

* ``CLOSED`` — the window is closed all that date (a holiday).
* ``OPEN_EXTRA`` — :class:`DaySpan` s opened on top of the weekly pattern; an
  extra span that shares a minute with the weekly spans that date is refused.
* ``REPLACE`` — that date's open time is exactly the given spans.

A :class:`DaySpan` is wall-clock time on its date and never crosses midnight;
``end`` 00:00 is the midnight that ENDS the date, so ``00:00 -> 00:00`` is the
whole date. The weekly part is unchanged: a date with no exception reads the
weekly pattern minute for minute, and a weekly span running over midnight into
or out of an exception date is cut at that midnight. The same wall-clock rule
decides on an exception date that is a DST transition day. Exceptions are
dated and finite, so every check on them — overlap inside a window, overlap
between the windows of a :class:`WindowedChoice` — is made at construction.

Bounds
------
Windows are authored input — a marketplace's providers write them — so what
one may hold is bounded, and more is refused by name at construction:
:data:`WINDOW_MAX_SPANS` weekly spans and :data:`WINDOW_MAX_EXCEPTIONS` dated
exceptions per window, :data:`EXCEPTION_MAX_SPANS` spans per exception, and
:data:`CHOICE_MAX_WINDOWS` windows with :data:`CHOICE_MAX_EXCEPTION_DATES`
exception dates between them per :class:`WindowedChoice`. Within them,
:meth:`WeeklyWindow.next_change` does work proportional to the exceptions and
offset transitions near the answer, never to the distance to it: the zone's
transitions are read from the zone's :class:`~hyperdjango.civil.ZoneClock`
shared tables, and a stretch where the wall clock provably cannot flip is
stepped over whole.

Refusals follow :mod:`hyperdjango.civil`'s convention: a wrong type is a
:class:`TypeError`, a refused value a :class:`ValueError`, and an instant whose
wall clock falls outside years 1..9999 a
:class:`~hyperdjango.civil.CalendarRangeError`.

Usage::

    from datetime import UTC, datetime, time
    from hyperdjango.civil import Weekday
    from hyperdjango.windows import WeeklySpan, WeeklyWindow, WindowChoice, WindowedChoice

    weekdays = (Weekday.MONDAY, Weekday.TUESDAY, Weekday.WEDNESDAY,
                Weekday.THURSDAY, Weekday.FRIDAY)
    business = WeeklyWindow("business", "America/New_York",
                            WeeklySpan.every(weekdays, time(9), time(17)))
    business.contains(datetime(2026, 3, 9, 20, 59, tzinfo=UTC))   # 16:59 EDT: True
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from hyperdjango.civil import (
    MINUTES_PER_DAY,
    MINUTES_PER_WEEK,
    CalendarRangeError,
    Weekday,
    ZoneClock,
    utc_instant,
    wall_minute_of_week,
    zone_clock,
)
from hyperdjango.enums import StrEnum
from hyperdjango.immortal import object_setattr, pin_class, pin_constants
from hyperdjango.padded import TWO_DIGITS

__all__ = [
    "CHOICE_MAX_EXCEPTION_DATES",
    "CHOICE_MAX_WINDOWS",
    "EXCEPTION_MAX_SPANS",
    "MINUTES_PER_DAY",
    "MINUTES_PER_WEEK",
    "WINDOW_MAX_EXCEPTIONS",
    "WINDOW_MAX_SPANS",
    "DaySpan",
    "ExceptionKind",
    "NoWindow",
    "WeeklySpan",
    "WeeklyWindow",
    "WindowChoice",
    "WindowException",
    "WindowMatch",
    "WindowedChoice",
]

#: Weekly spans one window may hold: one per quarter hour of the week.
WINDOW_MAX_SPANS = 672
#: Dated exceptions one window may hold: three years of daily dates.
WINDOW_MAX_EXCEPTIONS = 1_096
#: Spans one exception may hold: one per quarter hour of the date.
EXCEPTION_MAX_SPANS = 96
#: Windows one choice may hold.
CHOICE_MAX_WINDOWS = 32
#: Distinct exception dates across one choice's windows. Construction proves
#: the windows disjoint on each of them, reading every window's ranges there.
CHOICE_MAX_EXCEPTION_DATES = 2_048

# Every UTC offset is strictly inside (-24h, +24h), so two offsets differ by
# less than two days. An instant at least this far from both ends of a stretch
# whose wall clock does not flip therefore reads a wall clock strictly inside
# it, whatever offset the zone has there (see WeeklyWindow._next_change_from).
_OFFSET_SPREAD = timedelta(days=2)
_LAST_SPREAD_START = datetime.max.replace(tzinfo=UTC) - _OFFSET_SPREAD
# Built once: constructing a timedelta per call does not scale across threads
# (see hyperdjango.civil.utc_microseconds).
_ONE_DAY = timedelta(days=1)


def _midnight(day: date) -> datetime:
    """Naive local midnight starting ``day``. Built field by field:
    ``datetime.combine(day, time())`` measured 15 % of the machine's control
    at eight threads, the constructor above 130 %."""
    return datetime(day.year, day.month, day.day)


def _day_label(day: Weekday) -> str:
    return day.name[:3].title()


def _clock_label(t: time) -> str:
    """``HH:MM`` of a wall time, through the pinned two-digit table — an int
    format spec takes a reference on int's shared ``__format__`` per call."""
    return f"{TWO_DIGITS[t.hour]}:{TWO_DIGITS[t.minute]}"


# ── Spans ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class WeeklySpan:
    """One half-open span ``[start_day start, end_day end)`` of the local week.

    ``end`` on or before ``start`` in week order wraps: Sun 22:00 → Mon 06:00
    covers the Sunday night and the Monday morning of the next week. Times are
    naive wall-clock minutes (no seconds, no zone — the window owns the zone).
    """

    start_day: Weekday
    start: time
    end_day: Weekday
    end: time

    def __post_init__(self) -> None:
        for what, day in (("start_day", self.start_day), ("end_day", self.end_day)):
            if not isinstance(day, Weekday):
                raise TypeError(f"WeeklySpan.{what} must be a Weekday, got {day!r}")
        for what, moment in (("start", self.start), ("end", self.end)):
            if not isinstance(moment, time):
                raise TypeError(f"WeeklySpan.{what} must be a time, got {moment!r}")
            if moment.tzinfo is not None:
                raise ValueError(
                    f"WeeklySpan.{what} {moment.isoformat()} carries a zone: the "
                    "window owns the zone, a span is wall-clock time"
                )
            if moment.second or moment.microsecond:
                raise ValueError(
                    f"WeeklySpan.{what} {moment.isoformat()} is finer than a "
                    "minute: windows are evaluated by minute of the week"
                )
        if self.start_minute == self.end_minute:
            raise ValueError(f"WeeklySpan {self} is empty: start equals end")

    @classmethod
    def every(
        cls, days: Iterable[Weekday], start: time, end: time
    ) -> tuple[WeeklySpan, ...]:
        """One span per day in ``days`` from ``start`` to ``end`` that day;
        ``end`` at or before ``start`` ends on the following day (overnight)."""
        spans: list[WeeklySpan] = []
        for day in days:
            end_day = day if end > start else Weekday((day + 1) % 7)
            spans.append(cls(day, start, end_day, end))
        return tuple(spans)

    @property
    def start_minute(self) -> int:
        return (
            self.start_day * MINUTES_PER_DAY + self.start.hour * 60 + self.start.minute
        )

    @property
    def end_minute(self) -> int:
        return self.end_day * MINUTES_PER_DAY + self.end.hour * 60 + self.end.minute

    @property
    def length_minutes(self) -> int:
        return (self.end_minute - self.start_minute) % MINUTES_PER_WEEK

    def pieces(self) -> tuple[tuple[int, int], ...]:
        """The span as non-wrapping ``[a, b)`` minute ranges (two if it wraps)."""
        a, b = self.start_minute, self.end_minute
        if a < b:
            return ((a, b),)
        if b == 0:
            return ((a, MINUTES_PER_WEEK),)
        return ((a, MINUTES_PER_WEEK), (0, b))

    def __str__(self) -> str:
        return (
            f"{_day_label(self.start_day)} {_clock_label(self.start)} -> "
            f"{_day_label(self.end_day)} {_clock_label(self.end)}"
        )


def _first_overlap[T](
    owned: Iterable[tuple[int, int, T]],
) -> tuple[T, T] | None:
    """The owners of the first two ranges that share a minute, or ``None``."""
    ordered = sorted(owned, key=lambda piece: (piece[0], piece[1]))
    reach = -1
    reach_owner: T | None = None
    for start, end, owner in ordered:
        if reach_owner is not None and start < reach:
            return (reach_owner, owner)
        if end > reach:
            reach, reach_owner = end, owner
    return None


def _merge(ranges: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """Sorted ranges with touching neighbours joined (inputs share no minute)."""
    merged: list[tuple[int, int]] = []
    for a, b in sorted(ranges):
        if merged and a == merged[-1][1]:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return tuple(merged)


def _within(ranges: tuple[tuple[int, int], ...], minute: int) -> bool:
    # A plain loop, not any(<generator>): a generator per call is an object
    # built around one shared code object, on the containment path.
    for a, b in ranges:
        if a <= minute < b:
            return True
    return False


# ── Dated exceptions ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DaySpan:
    """One half-open ``[start, end)`` span of wall-clock time on one local date.

    It never crosses midnight: ``end`` 00:00 is the midnight that ends the
    date (24:00), so ``DaySpan(time(0), time(0))`` is the whole date. Any other
    ``end`` equal to ``start`` is empty and refused, and an ``end`` before
    ``start`` is refused — the rest belongs to the next date's exception.
    """

    start: time
    end: time

    def __post_init__(self) -> None:
        for what, moment in (("start", self.start), ("end", self.end)):
            if not isinstance(moment, time):
                raise TypeError(f"DaySpan.{what} must be a time, got {moment!r}")
            if moment.tzinfo is not None:
                raise ValueError(
                    f"DaySpan.{what} {moment.isoformat()} carries a zone: the "
                    "window owns the zone, an exception span is wall-clock time"
                )
            if moment.second or moment.microsecond:
                raise ValueError(
                    f"DaySpan.{what} {moment.isoformat()} is finer than a "
                    "minute: windows are evaluated by the minute"
                )
        if self.start == self.end and self.end != time(0):
            raise ValueError(f"DaySpan {self} is empty: start equals end")
        if self.end_minute < self.start_minute:
            raise ValueError(
                f"DaySpan {self} crosses midnight: an exception span stays on "
                "its date (end 00:00 is the midnight that ends it)"
            )

    @property
    def start_minute(self) -> int:
        return self.start.hour * 60 + self.start.minute

    @property
    def end_minute(self) -> int:
        """Minute of the date the span ends at; 1440 for an ``end`` of 00:00."""
        minute = self.end.hour * 60 + self.end.minute
        return minute or MINUTES_PER_DAY

    def __str__(self) -> str:
        end = "24:00" if self.end == time(0) else _clock_label(self.end)
        return f"{_clock_label(self.start)} -> {end}"


class ExceptionKind(StrEnum):
    """What a :class:`WindowException` does to its date."""

    CLOSED = "closed"
    OPEN_EXTRA = "open_extra"
    REPLACE = "replace"


@dataclass(frozen=True, slots=True)
class WindowException:
    """An override of a window's weekly pattern for one local calendar date.

    ``CLOSED`` has no spans; ``OPEN_EXTRA`` and ``REPLACE`` have at least one,
    no two sharing a minute. ``local_date`` is a ``date`` in the window's zone
    — a ``datetime`` is refused, it names an instant, not a local date.
    """

    local_date: date
    kind: ExceptionKind
    spans: tuple[DaySpan, ...] = ()
    # Derived: the spans as merged minute-of-day ranges.
    minutes: tuple[tuple[int, int], ...] = field(init=False, compare=False)

    def __post_init__(self) -> None:
        if isinstance(self.local_date, datetime):
            raise TypeError(
                f"WindowException.local_date {self.local_date!r} is a datetime: "
                "an exception is on a local calendar date, pass a date"
            )
        if not isinstance(self.local_date, date):
            raise TypeError(
                f"WindowException.local_date must be a date, got {self.local_date!r}"
            )
        if not isinstance(self.kind, ExceptionKind):
            raise TypeError(
                f"WindowException.kind must be an ExceptionKind, got {self.kind!r}"
            )
        spans = tuple(self.spans)
        if len(spans) > EXCEPTION_MAX_SPANS:
            raise ValueError(
                f"exception on {self.local_date.isoformat()} has {len(spans)} spans, "
                f"more than EXCEPTION_MAX_SPANS ({EXCEPTION_MAX_SPANS})"
            )
        for span in spans:
            if not isinstance(span, DaySpan):
                raise TypeError(
                    f"exception on {self.local_date.isoformat()} spans must be "
                    f"DaySpan, got {span!r}"
                )
        if self.kind is ExceptionKind.CLOSED and spans:
            raise ValueError(
                f"CLOSED exception on {self.local_date.isoformat()} has spans: "
                "a closed date is closed all day"
            )
        if self.kind is not ExceptionKind.CLOSED and not spans:
            raise ValueError(
                f"{self.kind.name} exception on {self.local_date.isoformat()} has "
                "no spans (a date with no open time is CLOSED)"
            )
        clash = _first_overlap(
            (span.start_minute, span.end_minute, span) for span in spans
        )
        if clash is not None:
            raise ValueError(
                f"exception on {self.local_date.isoformat()} spans {clash[0]} "
                f"and {clash[1]} overlap"
            )
        # dynamic-attr: frozen dataclass — object.__setattr__ is the only way __post_init__ can store its normalized and derived fields
        object.__setattr__(self, "spans", spans)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(
            self,
            "minutes",
            _merge((span.start_minute, span.end_minute) for span in spans),
        )

    @classmethod
    def closed(cls, local_date: date) -> WindowException:
        return cls(local_date, ExceptionKind.CLOSED)

    @classmethod
    def open_extra(cls, local_date: date, *spans: DaySpan) -> WindowException:
        return cls(local_date, ExceptionKind.OPEN_EXTRA, spans)

    @classmethod
    def replace(cls, local_date: date, *spans: DaySpan) -> WindowException:
        return cls(local_date, ExceptionKind.REPLACE, spans)

    def __str__(self) -> str:
        head = f"{self.local_date.isoformat()} {self.kind.value}"
        if not self.spans:
            return head
        return head + " " + ", ".join(str(span) for span in self.spans)


# ── Windows ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class WeeklyWindow:
    """A named set of non-overlapping :class:`WeeklySpan` in a named zone,
    with optional dated :class:`WindowException` s that override the weekly
    pattern on their local dates."""

    name: str
    zone: str
    spans: tuple[WeeklySpan, ...]
    exceptions: tuple[WindowException, ...] = ()
    # Derived at construction: the resolved zone (pinned, shared), the merged,
    # sorted, non-wrapping minute ranges and the minutes at which containment
    # flips.
    _clock: ZoneClock = field(init=False, repr=False, compare=False)
    weekly_minutes: tuple[tuple[int, int], ...] = field(init=False, compare=False)
    _starts: tuple[int, ...] = field(init=False, repr=False, compare=False)
    _flips: tuple[int, ...] = field(init=False, repr=False, compare=False)
    # The weekly pattern cut into its seven days (minute-of-day ranges), and
    # the final open ranges of every exception date, keyed and sorted by date.
    _weekday_ranges: tuple[tuple[tuple[int, int], ...], ...] = field(
        init=False, repr=False, compare=False
    )
    _by_date: dict[date, tuple[tuple[int, int], ...]] = field(
        init=False, repr=False, compare=False
    )
    exception_dates: tuple[date, ...] = field(init=False, compare=False)

    def __post_init__(self) -> None:
        clock = zone_clock(self.zone)
        spans = tuple(self.spans)
        exceptions = tuple(self.exceptions)
        if len(spans) > WINDOW_MAX_SPANS:
            raise ValueError(
                f"window {self.name!r} has {len(spans)} spans, more than "
                f"WINDOW_MAX_SPANS ({WINDOW_MAX_SPANS})"
            )
        if len(exceptions) > WINDOW_MAX_EXCEPTIONS:
            raise ValueError(
                f"window {self.name!r} has {len(exceptions)} exceptions, more than "
                f"WINDOW_MAX_EXCEPTIONS ({WINDOW_MAX_EXCEPTIONS})"
            )
        for span in spans:
            if not isinstance(span, WeeklySpan):
                raise TypeError(
                    f"window {self.name!r} spans must be WeeklySpan, got {span!r}"
                )
        for exception in exceptions:
            if not isinstance(exception, WindowException):
                raise TypeError(
                    f"window {self.name!r} exceptions must be WindowException, "
                    f"got {exception!r}"
                )
        if not spans and not any(
            e.kind is not ExceptionKind.CLOSED for e in exceptions
        ):
            raise ValueError(f"window {self.name!r} has no spans: it is never open")
        clash = _first_overlap((a, b, span) for span in spans for a, b in span.pieces())
        if clash is not None:
            raise ValueError(
                f"window {self.name!r} spans {clash[0]} and {clash[1]} overlap"
            )
        merged = _merge(piece for span in spans for piece in span.pieces())
        flips = {edge % MINUTES_PER_WEEK for piece in merged for edge in piece}
        if merged and merged[0][0] == 0 and merged[-1][1] == MINUTES_PER_WEEK:
            # Open across the week wrap: Monday 00:00 is not a flip.
            flips.discard(0)
        weekday_ranges = tuple(
            tuple(
                (max(a, low) - low, min(b, low + MINUTES_PER_DAY) - low)
                for a, b in merged
                if a < low + MINUTES_PER_DAY and b > low
            )
            for low in range(0, MINUTES_PER_WEEK, MINUTES_PER_DAY)
        )
        by_exception: dict[date, WindowException] = {}
        for exception in exceptions:
            held = by_exception.get(exception.local_date)
            if held is not None and held != exception:
                raise ValueError(
                    f"window {self.name!r} has two exceptions on "
                    f"{exception.local_date.isoformat()}: {held} and {exception}"
                )
            by_exception[exception.local_date] = exception
        by_date: dict[date, tuple[tuple[int, int], ...]] = {}
        for day, exception in sorted(by_exception.items()):
            weekly = weekday_ranges[day.weekday()]
            if exception.kind is ExceptionKind.CLOSED:
                by_date[day] = ()
            elif exception.kind is ExceptionKind.REPLACE:
                by_date[day] = exception.minutes
            else:
                extra = _first_overlap(
                    [(a, b, "the weekly spans") for a, b in weekly]
                    + [(s.start_minute, s.end_minute, str(s)) for s in exception.spans]
                )
                if extra is not None:
                    weekly_side, span_side = (
                        extra if extra[0] == "the weekly spans" else extra[::-1]
                    )
                    raise ValueError(
                        f"window {self.name!r} extra opening {span_side} on "
                        f"{day.isoformat()} overlaps {weekly_side} that day: an "
                        "extra opening adds time the window is closed"
                    )
                by_date[day] = _merge(weekly + exception.minutes)
        # dynamic-attr: frozen dataclass — object.__setattr__ is the only way __post_init__ can store its normalized and derived fields
        object.__setattr__(self, "spans", spans)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_clock", clock)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(
            self,
            "exceptions",
            tuple(sorted(by_exception.values(), key=lambda e: e.local_date)),
        )
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "weekly_minutes", merged)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_starts", tuple(a for a, _ in merged))
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_flips", tuple(sorted(flips)))
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_weekday_ranges", weekday_ranges)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_by_date", by_date)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "exception_dates", tuple(by_date))

    def contains_minute(self, minute: int) -> bool:
        """Whether local minute-of-week ``minute`` is inside the WEEKLY pattern.

        A minute of the week names no date, so exceptions do not apply here;
        :meth:`contains` and :meth:`ranges_on` see them.
        """
        index = bisect_right(self._starts, minute) - 1
        return index >= 0 and minute < self.weekly_minutes[index][1]

    def ranges_on(self, local_date: date) -> tuple[tuple[int, int], ...]:
        """The window's open minute-of-day ranges on ``local_date`` (half-open,
        merged, ``[0, 1440]``): the exception for that date, else the weekly
        pattern cut to that weekday."""
        found = self._by_date.get(local_date)
        if found is None:
            return self._weekday_ranges[local_date.weekday()]
        return found

    def _open_at_wall(self, local_date: date, minute: int) -> bool:
        return _within(self.ranges_on(local_date), minute)

    def contains_local(self, local: datetime) -> bool:
        """Whether a wall-clock reading in the window's zone is inside it; only
        its date, hour and minute are read (aware or naive alike)."""
        found = self._by_date.get(local.date()) if self._by_date else None
        if found is None:
            return self.contains_minute(wall_minute_of_week(local))
        return _within(found, local.hour * 60 + local.minute)

    def contains(self, at: datetime) -> bool:
        """Whether ``at`` reads a wall-clock minute inside the window."""
        return self.contains_local(self._clock.wall(utc_instant(at, "at")))

    @property
    def length_minutes(self) -> int:
        """Wall-clock minutes per week the WEEKLY pattern is open."""
        return sum(b - a for a, b in self.weekly_minutes)

    def _next_wall_flip(self, wall: datetime) -> datetime | None:
        """The first wall-clock minute strictly after naive ``wall`` at which
        the wall-clock containment differs from its value at ``wall``; ``None``
        when it never does (weekly pattern constant, no exception ahead)."""
        day = wall.date()
        minute = wall.hour * 60 + wall.minute
        state = self._open_at_wall(day, minute)
        while True:
            ranges = self.ranges_on(day)
            for a, b in ranges:
                for edge in (a, b):
                    if minute < edge < MINUTES_PER_DAY and (
                        _within(ranges, edge) != state
                    ):
                        return datetime(
                            day.year, day.month, day.day, edge // 60, edge % 60
                        )
            day += _ONE_DAY
            minute = 0
            if not self._flips and day not in self._by_date:
                # Every non-exception date reads the same constant; skip to
                # the next exception date, where only its midnight can flip.
                index = bisect_left(self.exception_dates, day)
                if self._open_at_wall(day, 0) != state:
                    return _midnight(day)
                if index == len(self.exception_dates):
                    return None
                day = self.exception_dates[index]
            if self._open_at_wall(day, 0) != state:
                return _midnight(day)

    def next_change(self, at: datetime) -> datetime | None:
        """The first instant strictly after ``at`` at which :meth:`contains`
        differs from its value at ``at``, in UTC; ``None`` when it never
        changes again.

        Containment is constant between wall-clock minute boundaries while the
        zone's offset holds, so the candidate is the next flip on the wall
        clock — a weekly span boundary, an exception span boundary, or the
        local midnight where an exception date starts or ends — under the
        current offset; an offset transition before that candidate is checked
        first, because the wall clock jumps there.

        Raises:
            CalendarRangeError: the search reaches the end of the
                representable calendar before containment changes or is
                proven constant.
        """
        if not self._flips and not self._by_date:
            return None
        cursor = utc_instant(at, "at")
        try:
            return self._next_change_from(cursor)
        except OverflowError as exc:
            raise CalendarRangeError(
                f"window {self.name!r}: no change after {cursor.isoformat()} is "
                "representable before the end of the calendar (year 9999)"
            ) from exc

    def _next_change_from(self, cursor: datetime) -> datetime | None:
        clock = self._clock
        state = self.contains_local(clock.wall(cursor))
        # `horizon` stands in for a wall-clock flip that never comes: past
        # every exception, with a constant weekly pattern, the wall clock alone
        # cannot flip; only an offset jump back onto the last exception date
        # could, and none reaches back two days. Built when first needed.
        horizon: datetime | None = None
        while True:
            offset = clock.offset_at(cursor)
            wall = (cursor + offset).replace(tzinfo=None, second=0, microsecond=0)
            flip = self._next_wall_flip(wall)
            if flip is None:
                if not self.exception_dates:
                    return None
                if horizon is None:
                    horizon = _midnight(self.exception_dates[-1] + _OFFSET_SPREAD)
                if wall >= horizon:
                    return None
                flip = horizon
            candidate = (flip - offset).replace(tzinfo=UTC)
            # Every wall-clock minute in [wall, flip) reads `state`. An instant
            # u with cursor + SPREAD <= u <= candidate - SPREAD reads the wall
            # clock u + offset(u), and |offset(u) - offset| < SPREAD, so that
            # reading lies strictly inside (wall, flip) whatever the zone does
            # there: containment is `state` throughout. Only the first SPREAD
            # (a transition there may throw the wall clock back before `wall`)
            # and the last (it may throw it past `flip`) need the transitions.
            # A cursor within the spread of the calendar's end is not added to
            # (it would pass datetime.max); nor is anything subtracted, which
            # would build a timedelta per call.
            if cursor >= _LAST_SPREAD_START or candidate <= cursor + _OFFSET_SPREAD:
                shift = clock.next_change(cursor, candidate)
            else:
                near = cursor + _OFFSET_SPREAD
                shift = clock.next_change(cursor, near)
                if shift is None:
                    resume = candidate - _OFFSET_SPREAD
                    if resume > near:
                        cursor = resume
                        continue
                    shift = clock.next_change(near, candidate)
            if shift is None:
                if flip is horizon:
                    return None
                return candidate
            if self.contains_local(clock.wall(shift)) != state:
                return shift
            cursor = shift

    def __str__(self) -> str:
        text = f"{self.name} ({self.zone}): " + ", ".join(str(s) for s in self.spans)
        if self.exceptions:
            text += "; except " + "; ".join(str(e) for e in self.exceptions)
        return text


# ── Choosing between windows ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class WindowChoice[V]:
    """One window and the value it selects (a rate card, a price, a route)."""

    window: WeeklyWindow
    value: V


pin_class(WindowChoice)


@dataclass(frozen=True, slots=True, init=False)
class WindowMatch[V]:
    """The choice whose window contains ``at``.

    One per :meth:`WindowedChoice.pick`, which a quote makes per offer, so the
    constructor is written rather than generated: a generated frozen
    constructor reads ``object.__setattr__`` from a closure cell every
    constructing thread shares (``tests/test_hot_dataclass_shape.py``).
    """

    at: datetime
    minute_of_week: int
    window: WeeklyWindow
    value: V

    def __init__(
        self, at: datetime, minute_of_week: int, window: WeeklyWindow, value: V
    ) -> None:
        object_setattr(self, "at", at)
        object_setattr(self, "minute_of_week", minute_of_week)
        object_setattr(self, "window", window)
        object_setattr(self, "value", value)


pin_class(WindowMatch)


@dataclass(frozen=True, slots=True, init=False)
class NoWindow:
    """No window contains ``at`` — stated, never replaced by a default. Built
    per :meth:`WindowedChoice.pick` that finds none (see :class:`WindowMatch`)."""

    at: datetime
    minute_of_week: int

    def __init__(self, at: datetime, minute_of_week: int) -> None:
        object_setattr(self, "at", at)
        object_setattr(self, "minute_of_week", minute_of_week)


@dataclass(frozen=True, slots=True)
class WindowedChoice[V]:
    """Several windows in ONE zone, none sharing a minute, each selecting a
    value. :meth:`pick` returns the one containing an instant or
    :class:`NoWindow`.

    All windows must share a zone: windows in two zones overlap on some dates
    and not others (their offsets drift apart across DST), so no check at
    construction could prove them disjoint. Within one zone the proof is
    finite: the weekly patterns must not share a minute of the week, and on
    every date any window has an exception, the windows' open time that date
    must not share a minute — two windows disjoint weekly but overlapping on
    an exception date are refused, naming the date.
    """

    choices: tuple[WindowChoice[V], ...]
    # The windows' shared zone, resolved once (pinned, shared).
    _clock: ZoneClock = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        choices = tuple(self.choices)
        if not choices:
            raise ValueError("WindowedChoice needs at least one window")
        if len(choices) > CHOICE_MAX_WINDOWS:
            raise ValueError(
                f"WindowedChoice has {len(choices)} windows, more than "
                f"CHOICE_MAX_WINDOWS ({CHOICE_MAX_WINDOWS})"
            )
        for choice in choices:
            if not isinstance(choice, WindowChoice):
                raise TypeError(
                    f"WindowedChoice choices must be WindowChoice, got {choice!r}"
                )
        zones = {choice.window.zone for choice in choices}
        if len(zones) > 1:
            raise ValueError(
                f"WindowedChoice windows are in several zones {sorted(zones)}: "
                "windows in different zones overlap on some dates and not others"
            )
        seen: set[str] = set()
        for choice in choices:
            name = choice.window.name
            if name in seen:
                raise ValueError(f"two windows are named {name!r}")
            seen.add(name)
        exception_dates = {
            d for choice in choices for d in choice.window.exception_dates
        }
        if len(exception_dates) > CHOICE_MAX_EXCEPTION_DATES:
            raise ValueError(
                f"WindowedChoice windows hold {len(exception_dates)} exception dates, "
                f"more than CHOICE_MAX_EXCEPTION_DATES ({CHOICE_MAX_EXCEPTION_DATES})"
            )
        clash = _first_overlap(
            (a, b, choice.window.name)
            for choice in choices
            for a, b in choice.window.weekly_minutes
        )
        if clash is not None:
            raise ValueError(f"windows {clash[0]!r} and {clash[1]!r} overlap")
        for day in sorted(exception_dates):
            clash = _first_overlap(
                (a, b, choice.window.name)
                for choice in choices
                for a, b in choice.window.ranges_on(day)
            )
            if clash is not None:
                raise ValueError(
                    f"windows {clash[0]!r} and {clash[1]!r} overlap on "
                    f"{day.isoformat()}, an exception date"
                )
        # dynamic-attr: frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own field to a tuple
        object.__setattr__(self, "choices", choices)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_clock", choices[0].window._clock)

    @property
    def zone(self) -> str:
        return self.choices[0].window.zone

    @property
    def covers_week(self) -> bool:
        """Whether every wall-clock minute of every date is in one window: the
        weekly patterns partition the week AND every exception date is fully
        covered."""
        if sum(c.window.length_minutes for c in self.choices) != MINUTES_PER_WEEK:
            return False
        dates = {d for choice in self.choices for d in choice.window.exception_dates}
        return all(
            sum(b - a for c in self.choices for a, b in c.window.ranges_on(day))
            == MINUTES_PER_DAY
            for day in dates
        )

    def pick(self, at: datetime) -> WindowMatch[V] | NoWindow:
        t = utc_instant(at, "at")
        local = self._clock.wall(t)
        minute = wall_minute_of_week(local)
        for choice in self.choices:
            if choice.window.contains_local(local):
                return WindowMatch(t, minute, choice.window, choice.value)
        return NoWindow(t, minute)

    def next_change(self, at: datetime) -> datetime | None:
        """The first instant after ``at`` at which :meth:`pick` changes."""
        changes = [
            change
            for choice in self.choices
            if (change := choice.window.next_change(at)) is not None
        ]
        return min(changes) if changes else None


pin_class(WindowedChoice)


pin_class(WindowMatch)
pin_class(NoWindow)
pin_constants(globals(), ("_OFFSET_SPREAD", "_LAST_SPREAD_START", "_ONE_DAY"))
