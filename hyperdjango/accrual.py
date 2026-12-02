"""Windowed accrual — a price owed over a billing window, accrued continuously.

A recurring price is an amount due over a civil billing window: 2,000 of rent
per calendar month, 300 of groceries per week. This module reads it as an
interval integral. The instantaneous rate is DERIVED from the window, so the
integral over the window equals the posted amount exactly::

    rate(k)       = amount / (end(k) - start(k))
    accrued(k, t) = amount * (t - start(k)) / (end(k) - start(k))

A 28-day February does not change the rent; it changes the density, so the
window still closes at exactly 2,000. Rates jump at window boundaries; posted
amounts never change.

It extends :mod:`hyperdjango.pricing` and keeps its rules. It knows windows,
instruments and schedules — never organizations, subscriptions or users. Time
itself — UTC instants, zones, weekdays — is :mod:`hyperdjango.civil`'s.

Exact rationals inside, Decimal at the edges
--------------------------------------------
Every amount enters as an exact :class:`decimal.Decimal` and every posted
total leaves as one. In between, time-proportional quantities are
:class:`fractions.Fraction`: ``2000 / 28 days`` has no finite decimal form, and
a 50-digit Decimal rate makes the identities this module exists for merely
close — the rate times the window length would miss the amount in the last
digit, and a forecast split at a boundary would not equal the forecast of the
whole. ``Fraction`` is closed under ``+ - * /``, so "the accrual at a window's
end is the posted amount" and "the sum of two partial integrals is the
integral" are equalities, tested as such. Time is measured in exact
microseconds (the resolution of :class:`datetime.datetime`), so an instant
contributes no error either.

A rational leaves the module through :func:`fraction_to_decimal`, which is the
same :data:`~hyperdjango.pricing.PRICING_CONTEXT` division
:attr:`~hyperdjango.pricing.Price.unit_price` performs. An instrument's amount
must fit the charge ledger's ``NUMERIC(LEDGER_DIGITS, LEDGER_SCALE)`` exactly
(refused at construction otherwise), so it has at most 38 significant digits
and a closed window's accrual converts to it digit for digit; an open one
converts to 50 significant digits. That is not rounding for anyone to read —
:func:`~hyperdjango.pricing.round_for_display` stays the only rounding, and
:func:`~hyperdjango.pricing.quantize_for_ledger` the only storage quantization.

Civil windows in a named zone
-----------------------------
A window starts and ends at local midnight in its tiling's ``zone``. A calendar
month in ``America/New_York`` containing the spring-forward transition is one
hour shorter than 31 days, and its rate per second is correspondingly higher;
November is one hour longer. Every instant is normalized to UTC before any
arithmetic, so wall-clock subtraction never enters a length.

Refusals follow :mod:`hyperdjango.civil`'s convention: a wrong type is a
:class:`TypeError`, a refused value a :class:`ValueError`, and a window outside
years 1..9999 a :class:`~hyperdjango.civil.CalendarRangeError`. A range walk
visits at most :data:`TILING_MAX_WINDOWS` windows.

Usage::

    from datetime import UTC, datetime
    from decimal import Decimal
    from hyperdjango.accrual import (
        CalendarMonth, Instrument, IsoWeek, Schedule, fraction_to_decimal,
    )
    from hyperdjango.civil import Weekday
    from hyperdjango.pricing import round_for_display

    household = Schedule("USD", (
        Instrument("rent", Decimal("2000.00"), CalendarMonth()),
        Instrument("groceries", Decimal("300.00"), IsoWeek(anchor=Weekday.MONDAY)),
    ))
    state = household.at(datetime(2026, 2, 14, 12, tzinfo=UTC))
    round_for_display(fraction_to_decimal(state.net_rate_per_day), 4)
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise

from hyperdjango.civil import (
    CalendarRangeError,
    Weekday,
    ZoneClock,
    add_months,
    utc_instant,
    utc_microseconds,
    zone_clock,
    zone_info,
)
from hyperdjango.currency import currency_of
from hyperdjango.enums import IntEnum
from hyperdjango.immortal import immortal, object_setattr, pin_class, pin_constants
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE, pricing_context, total

__all__ = [
    "FIXED_DAYS_MAX",
    "SECONDS_PER_DAY",
    "TILING_MAX_WINDOWS",
    "CalendarMonth",
    "FixedDays",
    "Forecast",
    "ForecastSegment",
    "Instrument",
    "InstrumentState",
    "IsoWeek",
    "Polarity",
    "PostedLine",
    "PostedTotal",
    "Schedule",
    "ScheduleState",
    "SemiMonthly",
    "Tiling",
    # IsoWeek's anchor type, owned by hyperdjango.civil.
    "Weekday",
    "Window",
    "check_amount",
    "fraction_to_decimal",
]

# A "day" in a rate per day is the nominal 86,400 seconds, not a civil day: a
# rate is a density, and the 23-hour day of a spring-forward transition bills
# less of it, not a different rate.
SECONDS_PER_DAY = 86_400

#: The most windows one range walk visits — :meth:`Tiling.windows`, and through
#: it :meth:`Schedule.boundaries`, :meth:`Schedule.forecast` and
#: :meth:`Schedule.posted_total`. A range holding more is refused by name when
#: the walk reaches the bound, so no call costs more than this many windows. A
#: century of calendar months is exactly 1,200; a ``FixedDays(days=1)`` tiling
#: reaches it in about three years. Walk a longer range in pieces.
TILING_MAX_WINDOWS = 1_200

#: The longest :class:`FixedDays` window, in days: a century. Longer is refused
#: at construction.
FIXED_DAYS_MAX = 36_525

_MICROSECONDS_PER_SECOND = 1_000_000
_ZERO = Fraction(0)
# The charge ledger's integer digits, and the finest fraction its columns hold.
_LEDGER_INTEGER_DIGITS = LEDGER_DIGITS - LEDGER_SCALE
_LEDGER_QUANTUM = Decimal(1).scaleb(-LEDGER_SCALE)
_FIRST_YEAR = 1
_LAST_YEAR = 9999
# Day steps built once: constructing any timedelta per call does not scale
# across threads (see hyperdjango.civil.utc_microseconds).
_DAY_STEPS = tuple(timedelta(days=days) for days in range(7))
_WEEK = timedelta(days=7)


def fraction_to_decimal(value: Fraction) -> Decimal:
    """An exact rational as a :class:`Decimal` in :data:`~hyperdjango.pricing.PRICING_CONTEXT`.

    A rational whose decimal form terminates within 50 significant digits
    converts digit for digit — every posted amount (an :class:`Instrument`
    amount fits the ledger's 38 digits) and so every closed window's accrual.
    One that does not terminate (a February rate) converts to 50 significant
    digits, the same division :attr:`hyperdjango.pricing.Price.unit_price`
    performs for a price that does not terminate. Pass the result to
    :func:`~hyperdjango.pricing.round_for_display` to show it, or to
    :func:`~hyperdjango.pricing.quantize_for_ledger` to store it.

    The division runs in this thread's own copy of the context
    (:func:`~hyperdjango.pricing.pricing_context`): a division that does not
    terminate raises the context's ``Inexact`` and ``Rounded`` flags, a WRITE
    to the context, and on the one shared context every converting thread
    would write the same object (measured at 7 % of the machine's control at
    eight threads; an owned copy at 155 %). The copy has the same precision,
    rounding and traps, so the result is identical.
    """
    return pricing_context().divide(
        Decimal(value.numerator), Decimal(value.denominator)
    )


def check_amount(owner: str, amount: Decimal) -> None:
    """Refuse a posted amount the charge ledger could not store exactly.

    A recurring amount is what a closed window posts, so it has to be a number
    the ledger's ``NUMERIC(LEDGER_DIGITS, LEDGER_SCALE)`` columns hold digit
    for digit: a finite, non-negative ``Decimal`` (the sign is the polarity's)
    with at most :data:`~hyperdjango.pricing.LEDGER_SCALE` decimal places and
    fewer than ``LEDGER_DIGITS - LEDGER_SCALE`` integer digits. ``owner`` names
    the amount's holder in the refusal.

    Raises:
        TypeError: ``amount`` is not a ``Decimal`` (a float is not the number
            the price list says).
        ValueError: non-finite, negative, too large or too fine.
    """
    if not isinstance(amount, Decimal):
        raise TypeError(
            f"{owner} amount must be an exact Decimal, got "
            f"{type(amount).__name__} {amount!r}"
        )
    if not amount.is_finite():
        raise ValueError(f"{owner} amount must be finite, got {amount}")
    if amount < 0:
        raise ValueError(
            f"{owner} amount must be non-negative, got {amount}: the sign is the "
            "polarity's"
        )
    if amount and amount.adjusted() >= _LEDGER_INTEGER_DIGITS:
        raise ValueError(
            f"{owner} amount {amount} exceeds the charge ledger's "
            f"{_LEDGER_INTEGER_DIGITS} integer digits "
            f"(NUMERIC({LEDGER_DIGITS}, {LEDGER_SCALE}))"
        )
    if pricing_context().quantize(amount, _LEDGER_QUANTUM) != amount:
        raise ValueError(
            f"{owner} amount {amount} is finer than the charge ledger's "
            f"{LEDGER_SCALE} decimal places: no window could post it as written"
        )


def _seconds_between(start: datetime, end: datetime) -> Fraction:
    """Exact seconds from ``start`` to ``end``; both already in UTC."""
    return Fraction(
        utc_microseconds(end) - utc_microseconds(start), _MICROSECONDS_PER_SECOND
    )


# ── Windows ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class Window:
    """One half-open billing interval ``[start, end)``, held in UTC.

    Built for every instant a tiling is asked about, which is a request path,
    so the constructor is written rather than generated: a generated frozen
    constructor reads ``object.__setattr__`` from a closure cell every
    constructing thread shares (``tests/test_hot_dataclass_shape.py``).
    """

    start: datetime
    end: datetime
    # The start as integer UTC microseconds, and the exact length in
    # microseconds — the integer every rate divides by (civil.utc_microseconds).
    start_us: int = field(init=False, repr=False, compare=False)
    length_us: int = field(init=False, repr=False, compare=False)

    def __init__(self, start: datetime, end: datetime) -> None:
        start = utc_instant(start, "Window.start")
        end = utc_instant(end, "Window.end")
        if end <= start:
            raise ValueError(
                f"Window end {end.isoformat()} is not after start "
                f"{start.isoformat()}: a zero- or negative-length window has no rate"
            )
        start_us = utc_microseconds(start)
        object_setattr(self, "start", start)
        object_setattr(self, "end", end)
        object_setattr(self, "start_us", start_us)
        object_setattr(self, "length_us", utc_microseconds(end) - start_us)

    @property
    def length_seconds(self) -> Fraction:
        """The window's exact length in seconds (DST included)."""
        return Fraction(self.length_us, _MICROSECONDS_PER_SECOND)

    def contains(self, at: datetime) -> bool:
        t = utc_instant(at, "at")
        return self.start <= t < self.end

    def elapsed_us(self, at: datetime) -> int:
        """Microseconds of the window elapsed at ``at``, clamped to
        ``[0, length_us]``."""
        t = utc_instant(at, "at")
        if t <= self.start:
            return 0
        if t >= self.end:
            return self.length_us
        return utc_microseconds(t) - self.start_us

    def elapsed_seconds(self, at: datetime) -> Fraction:
        """Seconds of the window elapsed at ``at``, clamped to ``[0, length]``."""
        return Fraction(self.elapsed_us(at), _MICROSECONDS_PER_SECOND)

    def progress(self, at: datetime) -> Fraction:
        """Fraction of the window elapsed at ``at``, in ``[0, 1]``."""
        return Fraction(self.elapsed_us(at), self.length_us)


# ── Tilings ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class Tiling:
    """How an instrument's windows tile time: consecutive, gapless, half-open.

    Every boundary is local midnight of a civil date in ``zone``, resolved once
    at construction (:func:`~hyperdjango.civil.zone_clock`). A subclass states
    only its calendar: the boundary date on or before a date (:meth:`_anchor`)
    and the boundary dates either side of a boundary date (:meth:`_following`,
    :meth:`_preceding`). Finding the window of an instant is shared, and walks
    from the local date to the boundary instants so a transition at midnight
    (a skipped or repeated midnight in some zones) still yields the window
    that actually contains the instant.

    A window that would open or close outside years 1..9999 is refused with
    :class:`~hyperdjango.civil.CalendarRangeError`.
    """

    zone: str = "UTC"
    _clock: ZoneClock = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object_setattr(self, "_clock", zone_clock(self.zone))

    def _anchor(self, day: date) -> date:
        raise NotImplementedError(f"{type(self).__name__} does not state its calendar")

    def _following(self, boundary: date) -> date:
        raise NotImplementedError(f"{type(self).__name__} does not state its calendar")

    def _preceding(self, boundary: date) -> date:
        raise NotImplementedError(f"{type(self).__name__} does not state its calendar")

    def _instant(self, boundary: date) -> datetime:
        """The UTC instant of local midnight starting ``boundary`` (the first
        reading of it when the clock falls back over it, the instant the clock
        jumps past it when it is skipped)."""
        return self._clock.midnight(boundary)

    def window_containing(self, at: datetime) -> Window:
        """The window ``[start, end)`` with ``start <= at < end``."""
        t = utc_instant(at, "at")
        try:
            start = self._anchor(self._clock.wall(t).date())
            opens = self._instant(start)
            while opens > t:
                start = self._preceding(start)
                opens = self._instant(start)
            end = self._following(start)
            closes = self._instant(end)
            while closes <= t:
                opens, end = closes, self._following(end)
                closes = self._instant(end)
            return Window(opens, closes)
        except (OverflowError, CalendarRangeError) as exc:
            raise CalendarRangeError(
                f"no {type(self).__name__} window containing {t.isoformat()} opens "
                "and closes inside the representable calendar (years 1..9999)"
            ) from exc

    def next_boundary(self, at: datetime) -> datetime:
        """The first boundary strictly after ``at``."""
        return self.window_containing(at).end

    def previous_boundary(self, at: datetime) -> datetime:
        """The last boundary at or before ``at``."""
        return self.window_containing(at).start

    def windows(self, start: datetime, end: datetime) -> Iterator[Window]:
        """Every window that overlaps ``[start, end)``, in order.

        At most :data:`TILING_MAX_WINDOWS`: a range holding more is refused
        with :class:`ValueError` when the walk reaches the bound.
        """
        a = utc_instant(start, "start")
        stop = utc_instant(end, "end")
        window = self.window_containing(a)
        walked = 0
        while window.start < stop:
            walked += 1
            if walked > TILING_MAX_WINDOWS:
                raise ValueError(
                    f"{type(self).__name__} range {a.isoformat()} -> "
                    f"{stop.isoformat()} holds more than TILING_MAX_WINDOWS "
                    f"({TILING_MAX_WINDOWS}) windows; walk it in pieces"
                )
            yield window
            window = self.window_containing(window.end)


@dataclass(frozen=True, slots=True, kw_only=True)
class CalendarMonth(Tiling):
    """Civil month: the 1st at local midnight to the next month's 1st."""

    def _anchor(self, day: date) -> date:
        return date(day.year, day.month, 1)

    def _following(self, boundary: date) -> date:
        return add_months(boundary, 1)

    def _preceding(self, boundary: date) -> date:
        return add_months(boundary, -1)


@dataclass(frozen=True, slots=True, kw_only=True)
class IsoWeek(Tiling):
    """Seven civil days starting at local midnight of ``anchor`` weekday."""

    anchor: Weekday = Weekday.MONDAY

    def __post_init__(self) -> None:
        Tiling.__post_init__(self)
        if not isinstance(self.anchor, Weekday):
            raise TypeError(f"IsoWeek.anchor must be a Weekday, got {self.anchor!r}")

    def _anchor(self, day: date) -> date:
        return day - _DAY_STEPS[(day.weekday() - self.anchor) % 7]

    def _following(self, boundary: date) -> date:
        return boundary + _WEEK

    def _preceding(self, boundary: date) -> date:
        return boundary - _WEEK


@dataclass(frozen=True, slots=True, kw_only=True)
class SemiMonthly(Tiling):
    """Two windows a month: the 1st to the 16th, the 16th to the next 1st."""

    def _anchor(self, day: date) -> date:
        return date(day.year, day.month, 1 if day.day < 16 else 16)

    def _following(self, boundary: date) -> date:
        if boundary.day == 1:
            return date(boundary.year, boundary.month, 16)
        return add_months(boundary, 1)

    def _preceding(self, boundary: date) -> date:
        if boundary.day == 16:
            return date(boundary.year, boundary.month, 1)
        previous = add_months(boundary, -1)
        return date(previous.year, previous.month, 16)


@dataclass(frozen=True, slots=True, kw_only=True)
class FixedDays(Tiling):
    """``days`` civil days per window, counted from local midnight of ``epoch``.

    Windows extend both ways from the epoch; the epoch only fixes the phase.
    ``days`` is at most :data:`FIXED_DAYS_MAX`, and ``epoch`` is a local
    calendar ``date`` — a ``datetime`` names an instant, not a date, and is
    refused.
    """

    days: int
    epoch: date

    def __post_init__(self) -> None:
        Tiling.__post_init__(self)
        if isinstance(self.days, bool) or not isinstance(self.days, int):
            raise TypeError(f"FixedDays.days must be an int, got {self.days!r}")
        if self.days <= 0:
            raise ValueError(
                f"FixedDays.days must be positive, got {self.days}: a zero- or "
                f"negative-length window has no rate"
            )
        if self.days > FIXED_DAYS_MAX:
            raise ValueError(
                f"FixedDays.days is {self.days}, more than FIXED_DAYS_MAX "
                f"({FIXED_DAYS_MAX} days, a century)"
            )
        if isinstance(self.epoch, datetime) or not isinstance(self.epoch, date):
            raise TypeError(
                "FixedDays.epoch must be a date (a local calendar day, not an "
                f"instant), got {type(self.epoch).__name__} {self.epoch!r}"
            )

    def _anchor(self, day: date) -> date:
        periods = (day - self.epoch).days // self.days
        return self.epoch + timedelta(days=periods * self.days)

    def _following(self, boundary: date) -> date:
        return boundary + timedelta(days=self.days)

    def _preceding(self, boundary: date) -> date:
        return boundary - timedelta(days=self.days)


# ── Instruments ───────────────────────────────────────────────────────────


class Polarity(IntEnum):
    """Which way an instrument moves money: an expense accrues negative."""

    EXPENSE = -1
    INCOME = 1


@dataclass(frozen=True, slots=True, init=False)
class InstrumentState:
    """One instrument at one instant. Rates and accruals are signed by polarity.

    ``remaining`` is what is still committed to the open window's end:
    ``posted - accrued``, exactly. Built per :meth:`Instrument.state_at`, so
    the constructor is written (see :class:`Window`).
    """

    name: str
    polarity: Polarity
    window: Window
    progress: Fraction
    posted: Decimal
    rate_per_second: Fraction
    accrued: Fraction
    remaining: Fraction

    def __init__(
        self,
        name: str,
        polarity: Polarity,
        window: Window,
        progress: Fraction,
        posted: Decimal,
        rate_per_second: Fraction,
        accrued: Fraction,
        remaining: Fraction,
    ) -> None:
        object_setattr(self, "name", name)
        object_setattr(self, "polarity", polarity)
        object_setattr(self, "window", window)
        object_setattr(self, "progress", progress)
        object_setattr(self, "posted", posted)
        object_setattr(self, "rate_per_second", rate_per_second)
        object_setattr(self, "accrued", accrued)
        object_setattr(self, "remaining", remaining)

    @property
    def rate_per_day(self) -> Fraction:
        return self.rate_per_second * SECONDS_PER_DAY


@dataclass(frozen=True, slots=True)
class Instrument:
    """A named amount owed (or earned) once per window of ``tiling``.

    ``amount`` is the unsigned posted amount, an exact :class:`Decimal` the
    charge ledger can store (:func:`check_amount`); the sign comes from
    ``polarity``. A float is refused: ``9.99`` as a float is not nine
    ninety-nine, and an amount that is not what the price list says cannot
    close out to it.
    ``currency`` is an ISO 4217 code the currency authority knows
    (:func:`~hyperdjango.currency.currency_of`); any other is refused by name.

    ``effective_from`` (inclusive) and ``effective_until`` (exclusive) date the
    price the way :class:`~hyperdjango.pricing.RateCardEntry` dates a usage
    price: ``None`` leaves that side open. A price change is a new instrument
    of the same name effective from where the old one ends, so a window sold
    at the old price keeps it however often it is re-rated. Both bounds must
    be boundaries of the instrument's own tiling — every window then lies
    wholly inside one version and has one price, and a change of tiling or
    zone (a new version whose ``effective_from`` is a boundary of the new
    tiling, closing an old version whose ``effective_until`` is a boundary of
    the old one) leaves the windows either side of it apart instead of
    overlapping. A bound inside a window is refused naming the window.
    """

    name: str
    amount: Decimal
    tiling: Tiling
    polarity: Polarity = Polarity.EXPENSE
    currency: str = "USD"
    effective_from: datetime | None = None
    effective_until: datetime | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Instrument.name must be non-empty")
        check_amount(f"Instrument {self.name!r}", self.amount)
        if type(self.tiling) is Tiling or not isinstance(self.tiling, Tiling):
            raise TypeError(
                f"Instrument {self.name!r} tiling must be a CalendarMonth, IsoWeek, "
                f"SemiMonthly or FixedDays, got {self.tiling!r}"
            )
        if not isinstance(self.polarity, Polarity):
            raise TypeError(f"Instrument {self.name!r} polarity must be a Polarity")
        # dynamic-attr: Instrument is a frozen dataclass — object.__setattr__ is the only way __post_init__ can hold its currency as the authority's code
        object.__setattr__(self, "currency", currency_of(self.currency).code)
        for label, bound in (
            ("effective_from", self.effective_from),
            ("effective_until", self.effective_until),
        ):
            if bound is None:
                continue
            at = utc_instant(bound, f"Instrument {self.name!r} {label}")
            window = self.tiling.window_containing(at)
            if window.start != at:
                raise ValueError(
                    f"Instrument {self.name!r} {label} {at.isoformat()} falls "
                    f"inside the window {window.start.isoformat()}.."
                    f"{window.end.isoformat()} of its tiling: a price takes "
                    "effect at a window boundary, so that every window has one "
                    "price"
                )
            # dynamic-attr: Instrument is a frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own effective bounds to UTC
            object.__setattr__(self, label, at)
        if (
            self.effective_from is not None
            and self.effective_until is not None
            and self.effective_until <= self.effective_from
        ):
            raise ValueError(
                f"Instrument {self.name!r} effective_until "
                f"{self.effective_until.isoformat()} is not after effective_from "
                f"{self.effective_from.isoformat()}"
            )

    def in_force(self, at: datetime) -> bool:
        """Whether this price applies at ``at``: inside its effective span."""
        t = utc_instant(at, "at")
        if self.effective_from is not None and t < self.effective_from:
            return False
        return self.effective_until is None or t < self.effective_until

    def overlaps(self, other: Instrument) -> bool:
        """Whether this price's effective span shares an instant with ``other``'s."""
        return (
            self.effective_until is None
            or other.effective_from is None
            or other.effective_from < self.effective_until
        ) and (
            other.effective_until is None
            or self.effective_from is None
            or self.effective_from < other.effective_until
        )

    def window_at(self, at: datetime) -> Window | None:
        """The window of this price containing ``at``; None when not in force."""
        return self.tiling.window_containing(at) if self.in_force(at) else None

    def windows(self, start: datetime, end: datetime) -> Iterator[Window]:
        """This price's windows overlapping ``[start, end)``, in order.

        Only the windows inside its effective span: the tiling's windows before
        ``effective_from`` or from ``effective_until`` on are another version's.
        """
        a = utc_instant(start, "start")
        b = utc_instant(end, "end")
        if self.effective_from is not None:
            a = max(a, self.effective_from)
        if self.effective_until is not None:
            b = min(b, self.effective_until)
        if b > a:
            yield from self.tiling.windows(a, b)

    @property
    def signed_amount(self) -> Decimal:
        """The posted amount with the polarity's sign.

        ``copy_negate`` — exact — not unary minus, which rounds to the
        thread's decimal context (28 digits by default) and would cut a
        38-digit amount the ledger stores exactly.
        """
        if self.polarity is Polarity.INCOME:
            return self.amount
        return self.amount.copy_negate()

    # Both rates are built as ONE Fraction of two ints — the amount's exact
    # integer ratio and the window's microseconds — rather than by Fraction
    # arithmetic over a Decimal: Fraction(Decimal) and int * Fraction reach
    # the numbers ABCs' shared instance-check caches on every call, which a
    # request path reading accruals from many threads cannot afford. The
    # value is the same exact rational.

    def rate_in(self, window: Window) -> Fraction:
        """Signed rate per second over ``window``: amount / length, exactly."""
        numerator, denominator = self.amount.as_integer_ratio()
        return Fraction(
            self.polarity * numerator * _MICROSECONDS_PER_SECOND,
            denominator * window.length_us,
        )

    def accrued_in(self, window: Window, at: datetime) -> Fraction:
        """Signed accrual of ``window`` at ``at``, clamped to the window.

        At ``window.end`` this is the signed amount exactly.
        """
        numerator, denominator = self.amount.as_integer_ratio()
        return Fraction(
            self.polarity * numerator * window.elapsed_us(at),
            denominator * window.length_us,
        )

    def state_at(self, at: datetime) -> InstrumentState:
        window = self.tiling.window_containing(at)
        accrued = self.accrued_in(window, at)
        signed = Fraction(*self.signed_amount.as_integer_ratio())
        return InstrumentState(
            self.name,
            self.polarity,
            window,
            window.progress(at),
            self.signed_amount,
            self.rate_in(window),
            accrued,
            signed - accrued,
        )


def _span(instrument: Instrument) -> str:
    """An instrument's effective span as a refusal names it."""
    start = (
        "open"
        if instrument.effective_from is None
        else instrument.effective_from.isoformat()
    )
    end = (
        "open"
        if instrument.effective_until is None
        else instrument.effective_until.isoformat()
    )
    return f"[{start}, {end})"


_OPEN_START = datetime.min.replace(tzinfo=UTC)


def _effective_order(instrument: Instrument) -> datetime:
    """Sort key of a version: its effective start, an open start first."""
    return (
        _OPEN_START if instrument.effective_from is None else instrument.effective_from
    )


# ── Schedules ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class ScheduleState:
    """A schedule at one instant: every instrument, and the net. Built per
    :meth:`Schedule.at`, so the constructor is written (see :class:`Window`)."""

    at: datetime
    currency: str
    instruments: tuple[InstrumentState, ...]
    net_rate_per_second: Fraction
    committed: Fraction
    next_boundary: datetime | None

    def __init__(
        self,
        at: datetime,
        currency: str,
        instruments: tuple[InstrumentState, ...],
        net_rate_per_second: Fraction,
        committed: Fraction,
        next_boundary: datetime | None,
    ) -> None:
        object_setattr(self, "at", at)
        object_setattr(self, "currency", currency)
        object_setattr(self, "instruments", instruments)
        object_setattr(self, "net_rate_per_second", net_rate_per_second)
        object_setattr(self, "committed", committed)
        object_setattr(self, "next_boundary", next_boundary)

    @property
    def net_rate_per_day(self) -> Fraction:
        return self.net_rate_per_second * SECONDS_PER_DAY

    def instrument(self, name: str) -> InstrumentState:
        for state in self.instruments:
            if state.name == name:
                return state
        raise KeyError(f"no instrument named {name!r} in this schedule")


@dataclass(frozen=True, slots=True)
class ForecastSegment:
    """A stretch with no boundary inside it: one constant net rate."""

    start: datetime
    end: datetime
    net_rate_per_second: Fraction
    amount: Fraction


@dataclass(frozen=True, slots=True)
class Forecast:
    """The net amount a schedule moves between two instants, exactly."""

    start: datetime
    end: datetime
    currency: str
    segments: tuple[ForecastSegment, ...]
    total: Fraction


@dataclass(frozen=True, slots=True)
class PostedLine:
    name: str
    windows: int
    amount: Decimal


@dataclass(frozen=True, slots=True)
class PostedTotal:
    """Posted amounts of every window that OPENS in ``[start, end)``.

    A sum of what the windows post, not a mean year: a year of calendar-month
    rent is twelve postings whatever the month lengths, and a year of weekly
    groceries is 52 or 53.
    """

    start: datetime
    end: datetime
    currency: str
    lines: tuple[PostedLine, ...]
    total: Decimal


@dataclass(frozen=True, slots=True)
class Schedule:
    """Instruments in one currency, netted live and forecast across boundaries.

    ``currency`` is an ISO 4217 code the currency authority knows, refused by
    name otherwise. ``instruments`` is a tuple of :class:`Instrument`.
    Instruments in two currencies are refused, naming both: there is no
    exchange rate here, and a net rate that is part euros is not a rate.

    One name may carry several instruments — the versions of one price over
    time — when their effective spans do not share an instant; two versions
    in force at once are refused, naming both spans, because an instant would
    then have two prices. Every reading (:meth:`at`, :meth:`forecast`,
    :meth:`posted_total`) uses the version in force at the instant it reads,
    and :meth:`instrument` finds the version of a name in force at an instant.
    """

    currency: str
    instruments: tuple[Instrument, ...] = ()
    # Each name's versions, in effective order (an open start first).
    _versions: dict[str, tuple[Instrument, ...]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        # dynamic-attr: Schedule is a frozen dataclass — see Instrument
        object.__setattr__(self, "currency", currency_of(self.currency).code)
        if not isinstance(self.instruments, tuple):
            raise TypeError(
                "Schedule.instruments must be a tuple of Instrument, got "
                f"{type(self.instruments).__name__}"
            )
        seen: dict[str, list[Instrument]] = {}
        for instrument in self.instruments:
            if not isinstance(instrument, Instrument):
                raise TypeError(
                    f"Schedule.instruments holds {instrument!r}, not an Instrument"
                )
            if instrument.currency != self.currency:
                raise ValueError(
                    f"instrument {instrument.name!r} is in {instrument.currency!r}, "
                    f"not the schedule's {self.currency!r}"
                )
            versions = seen.setdefault(instrument.name, [])
            for other in versions:
                if instrument.overlaps(other):
                    raise ValueError(
                        f"two instruments named {instrument.name!r} are in force "
                        f"at once: {_span(other)} and {_span(instrument)}; the "
                        "versions of one price must not overlap"
                    )
            versions.append(instrument)
        object_setattr(
            self,
            "_versions",
            {
                name: tuple(sorted(versions, key=_effective_order))
                for name, versions in seen.items()
            },
        )

    def instrument(self, name: str, at: datetime) -> Instrument:
        """The version of the price named ``name`` in force at ``at``.

        Raises:
            KeyError: no instrument has that name, or none of its versions is
                in force at ``at`` — a stretch between two versions has no
                price, and saying so is the answer.
        """
        versions = self._versions.get(name)
        if versions is None:
            raise KeyError(f"no instrument named {name!r} in this schedule")
        t = utc_instant(at, "at")
        for version in versions:
            if version.in_force(t):
                return version
        raise KeyError(
            f"no version of {name!r} is in force at {t.isoformat()}: its versions "
            f"cover {', '.join(_span(v) for v in versions)}"
        )

    def at(self, at: datetime) -> ScheduleState:
        t = utc_instant(at, "at")
        states = tuple(
            instrument.state_at(t)
            for instrument in self.instruments
            if instrument.in_force(t)
        )
        return ScheduleState(
            t,
            self.currency,
            states,
            sum((s.rate_per_second for s in states), _ZERO),
            sum((s.remaining for s in states), _ZERO),
            min((s.window.end for s in states), default=None),
        )

    def boundaries(self, start: datetime, end: datetime) -> tuple[datetime, ...]:
        """Every instrument's window boundary strictly inside ``(start, end)``."""
        a = utc_instant(start, "start")
        b = utc_instant(end, "end")
        found: set[datetime] = set()
        for instrument in self.instruments:
            for window in instrument.windows(a, b):
                if a < window.end < b:
                    found.add(window.end)
            # A version starting inside the range changes the rate there even
            # when no window of an earlier version ended at that instant.
            if (
                instrument.effective_from is not None
                and a < instrument.effective_from < b
            ):
                found.add(instrument.effective_from)
        return tuple(sorted(found))

    def forecast(self, start: datetime, end: datetime) -> Forecast:
        """Integrate the net rate from ``start`` to ``end``, exactly.

        Walks every boundary of every instrument in between; each segment has
        one constant net rate, and its amount is that rate times its length.
        """
        a = utc_instant(start, "start")
        b = utc_instant(end, "end")
        if b < a:
            raise ValueError(
                f"forecast end {b.isoformat()} is before start {a.isoformat()}"
            )
        points = (a, *self.boundaries(a, b), b)
        segments: list[ForecastSegment] = []
        for seg_start, seg_end in pairwise(points):
            if seg_end == seg_start:
                continue
            rate = sum(
                (
                    instrument.rate_in(instrument.tiling.window_containing(seg_start))
                    for instrument in self.instruments
                    if instrument.in_force(seg_start)
                ),
                _ZERO,
            )
            segments.append(
                ForecastSegment(
                    start=seg_start,
                    end=seg_end,
                    net_rate_per_second=rate,
                    amount=rate * _seconds_between(seg_start, seg_end),
                )
            )
        return Forecast(
            start=a,
            end=b,
            currency=self.currency,
            segments=tuple(segments),
            total=sum((s.amount for s in segments), _ZERO),
        )

    def posted_total(self, start: datetime, end: datetime) -> PostedTotal:
        """Sum of posted amounts of every window opening in ``[start, end)``."""
        a = utc_instant(start, "start")
        b = utc_instant(end, "end")
        if b < a:
            raise ValueError(
                f"posted_total end {b.isoformat()} is before start {a.isoformat()}"
            )
        # One line per name: a price's versions post into the same line, each
        # window at the version in force for it.
        counts: dict[str, int] = {}
        amounts: dict[str, Decimal] = {}
        for instrument in self.instruments:
            count = sum(
                1 for window in instrument.windows(a, b) if a <= window.start < b
            )
            counts[instrument.name] = counts.get(instrument.name, 0) + count
            context = pricing_context()
            amounts[instrument.name] = context.add(
                amounts.get(instrument.name, Decimal(0)),
                context.multiply(instrument.signed_amount, Decimal(count)),
            )
        lines = [
            PostedLine(name=name, windows=counts[name], amount=amounts[name])
            for name in counts
        ]
        return PostedTotal(
            start=a,
            end=b,
            currency=self.currency,
            lines=tuple(lines),
            total=total(line.amount for line in lines),
        )

    def posted_in_year(self, year: int, zone: str = "UTC") -> PostedTotal:
        """:meth:`posted_total` over the civil year ``year`` in ``zone``."""
        if isinstance(year, bool) or not isinstance(year, int):
            raise TypeError(f"posted_in_year year must be an int, got {year!r}")
        if not _FIRST_YEAR <= year < _LAST_YEAR:
            raise CalendarRangeError(
                f"posted_in_year({year}): the year and the one after it must lie "
                "inside the representable calendar (years 1..9999)"
            )
        tz = zone_info(zone)
        return self.posted_total(
            datetime(year, 1, 1, tzinfo=tz), datetime(year + 1, 1, 1, tzinfo=tz)
        )


pin_class(Window)
pin_class(InstrumentState)
pin_class(ScheduleState)
# Every accrual builds Fractions: a heap type whose allocation takes a
# reference on the type and whose ``numerator``/``denominator`` are properties
# reached by name per read. Pinned with its MRO and descriptors, once — a
# stdlib class lives for the process.
pin_class(Fraction)
# Fraction(int, int) — the one stdlib step accrued_in and rate_in take —
# reduces by ``math.gcd``, which its __new__ reaches through the ``math`` module
# per call: both are ordinary objects every accruing thread shared. Pinned, the
# step alone went from 7 % to 30 % of the machine's control at eight threads
# (the ``accrual_fraction`` scaling row). The rest is the interpreter's, not a
# shared object of ours: a three-line class of the same shape (a Python
# __new__ that allocates through super().__new__ and stores two slots) measures
# the same, while each of those steps alone scales. The platform does not
# bypass it: the only faster constructor, Fraction._from_coprime_ints, is
# private to the standard library, and a rational built around __new__ would
# depend on Fraction's private slot names. accrual_accrued, the whole read it
# sits in, runs at 76-93 % of control.
immortal(math)
immortal(math.gcd)
pin_constants(
    globals(),
    (
        "_ZERO",
        "_MICROSECONDS_PER_SECOND",
        "SECONDS_PER_DAY",
        "_DAY_STEPS",
        "_WEEK",
        "_OPEN_START",
        "_LEDGER_QUANTUM",
        "_LAST_YEAR",
        "TILING_MAX_WINDOWS",
        "FIXED_DAYS_MAX",
    ),
)
