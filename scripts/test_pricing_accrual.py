"""Windowed accrual (``hyperdjango.accrual``): a price owed over a billing
window, accrued continuously, closing out on the posted amount exactly.

Proves:
1. The household example: 2026-02-14T12:00Z nets -118.2139 USD/day and
   2026-03-14T12:00Z nets -110.9213 (rounded for display only, at the end).
2. Exact closeout at every boundary of every tiling across 2024-2029: the
   accrual at a window's end equals the posted amount as a Fraction AND as a
   Decimal, windows tile with no gap, and a forecast over one window is the
   amount.
3. Leap February 2028, the DST months of America/New_York (March one hour
   short, November one hour long), semi-monthly and fixed-day tilings
   (including windows before the epoch), half-open boundaries.
4. A forecast across a month boundary equals the sum of its two partial
   integrals exactly; posted annual totals count windows, not a mean year.
5. Refusals by name: zero/negative-length window, naive datetime, a float
   amount, an unknown zone, mixed currencies, two versions of one name in force at once.
6. Hypothesis: within a window, accrual is monotone in t and stays in
   [0, amount]; a forecast split at any instant sums to the whole.

# hyper-test: unit
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango import accrual as accrual_module
from hyperdjango import windows as windows_module
from hyperdjango.accrual import (
    FIXED_DAYS_MAX,
    SECONDS_PER_DAY,
    TILING_MAX_WINDOWS,
    CalendarMonth,
    FixedDays,
    Instrument,
    IsoWeek,
    Polarity,
    Schedule,
    SemiMonthly,
    Tiling,
    Window,
    fraction_to_decimal,
)
from hyperdjango.civil import CalendarRangeError, Weekday
from hyperdjango.pricing import round_for_display
from hyperdjango.testkit import check, finish, run_main, run_property

_EXAMPLES = 200
_NEW_YORK = ZoneInfo("America/New_York")

_TILINGS: tuple[Tiling, ...] = (
    CalendarMonth(),
    CalendarMonth(zone="America/New_York"),
    IsoWeek(anchor=Weekday.MONDAY),
    IsoWeek(anchor=Weekday.WEDNESDAY, zone="America/New_York"),
    SemiMonthly(),
    SemiMonthly(zone="Europe/London"),
    FixedDays(days=14, epoch=date(2026, 1, 2)),
    FixedDays(days=10, epoch=date(2026, 3, 1), zone="America/New_York"),
)


def _household(*, salary: bool = False) -> Schedule:
    instruments = [
        Instrument("rent", Decimal("2000.00"), CalendarMonth()),
        Instrument("phone", Decimal("100.00"), CalendarMonth()),
        Instrument("saas", Decimal("9.99"), CalendarMonth()),
        Instrument("groceries", Decimal("300.00"), IsoWeek(anchor=Weekday.MONDAY)),
    ]
    if salary:
        instruments.append(
            Instrument("salary", Decimal("6000.00"), CalendarMonth(), Polarity.INCOME)
        )
    return Schedule("USD", tuple(instruments))


def _per_day(value: Fraction) -> Decimal:
    return round_for_display(fraction_to_decimal(value), 4)


def _refusal(
    fn: Callable[[], object], needle: str, kind: type[Exception] = ValueError
) -> tuple[bool, str]:
    """(refused as ``kind`` with ``needle`` in the message, the message).

    The calendar modules' convention: a wrong type is a ``TypeError``, a
    refused value a ``ValueError`` — so the class is asserted, not only the
    words.
    """
    try:
        fn()
    except (TypeError, ValueError) as exc:
        return isinstance(exc, kind) and needle in str(exc), repr(exc)
    return False, "not refused"


# ---------------------------------------------------------------------------
# 1. The household example
# ---------------------------------------------------------------------------


def test_household_example() -> None:
    household = _household()
    feb = household.at(datetime(2026, 2, 14, 12, tzinfo=UTC))
    check(
        "household.2026-02-14 nets -118.2139/day",
        _per_day(feb.net_rate_per_day) == Decimal("-118.2139"),
        str(_per_day(feb.net_rate_per_day)),
    )
    expected = {
        "rent": Decimal("-71.4286"),
        "phone": Decimal("-3.5714"),
        "saas": Decimal("-0.3568"),
        "groceries": Decimal("-42.8571"),
    }
    got = {s.name: _per_day(s.rate_per_day) for s in feb.instruments}
    check("household.2026-02-14 per-instrument rates", got == expected, repr(got))
    rent = feb.instrument("rent")
    check(
        "household.February rent is exactly 2000/28 per day",
        rent.rate_per_day == Fraction(-2000, 28),
        str(rent.rate_per_day),
    )
    check(
        "household.February window is Feb 1 -> Mar 1",
        rent.window
        == Window(datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
    )
    check(
        "household.February progress is 13.5/28",
        rent.progress == Fraction(27, 56),
        str(rent.progress),
    )
    groceries = feb.instrument("groceries")
    check(
        "household.groceries week is Mon Feb 9 -> Mon Feb 16",
        groceries.window.start == datetime(2026, 2, 9, tzinfo=UTC)
        and groceries.window.end == datetime(2026, 2, 16, tzinfo=UTC),
        repr(groceries.window),
    )
    check(
        "household.committed = sum of remainders to each open window's end",
        feb.committed == sum((s.remaining for s in feb.instruments), Fraction(0))
        and all(s.accrued + s.remaining == Fraction(s.posted) for s in feb.instruments),
    )
    check(
        "household.next boundary is the groceries week end",
        feb.next_boundary == datetime(2026, 2, 16, tzinfo=UTC),
    )
    half = household.at(datetime(2026, 2, 15, tzinfo=UTC)).instrument("rent")
    check(
        "household.Feb 15 00:00 is exactly half of February rent",
        half.accrued == Fraction(-1000),
        str(half.accrued),
    )

    mar = household.at(datetime(2026, 3, 14, 12, tzinfo=UTC))
    check(
        "household.2026-03-14 nets -110.9213/day",
        _per_day(mar.net_rate_per_day) == Decimal("-110.9213"),
        str(_per_day(mar.net_rate_per_day)),
    )
    check(
        "household.March rent is exactly 2000/31 per day",
        mar.instrument("rent").rate_per_day == Fraction(-2000, 31),
    )

    paid = _household(salary=True).at(datetime(2026, 2, 14, 12, tzinfo=UTC))
    check(
        "household.salary is income: the net turns positive by 6000/28",
        paid.net_rate_per_day - feb.net_rate_per_day == Fraction(6000, 28)
        and _per_day(paid.net_rate_per_day) == Decimal("96.0718"),
        str(_per_day(paid.net_rate_per_day)),
    )


# ---------------------------------------------------------------------------
# 2. Exact closeout at every boundary of every tiling
# ---------------------------------------------------------------------------


def test_exact_closeout_everywhere() -> None:
    span_start = datetime(2024, 1, 1, tzinfo=UTC)
    span_end = datetime(2029, 1, 1, tzinfo=UTC)
    amount = Decimal("9.99")
    for tiling in _TILINGS:
        label = repr(tiling)
        for polarity in (Polarity.EXPENSE, Polarity.INCOME):
            instrument = Instrument("x", amount, tiling, polarity)
            schedule = Schedule("USD", (instrument,))
            signed = instrument.signed_amount
            windows = list(tiling.windows(span_start, span_end))
            failures: list[str] = []
            for previous, window in zip(windows, windows[1:], strict=False):
                if previous.end != window.start:
                    failures.append(f"gap {previous.end} -> {window.start}")
            for window in windows:
                at_end = instrument.accrued_in(window, window.end)
                if at_end != Fraction(signed):
                    failures.append(f"{window.end}: Fraction {at_end}")
                if fraction_to_decimal(at_end) != signed:
                    failures.append(
                        f"{window.end}: Decimal {fraction_to_decimal(at_end)}"
                    )
                if instrument.accrued_in(window, window.start) != 0:
                    failures.append(f"{window.start}: opens non-zero")
                if tiling.window_containing(window.start) != window:
                    failures.append(f"{window.start}: start not in its own window")
                if (
                    tiling.window_containing(window.end - timedelta(microseconds=1))
                    != window
                ):
                    failures.append(f"{window.end}: last microsecond not in window")
                if schedule.forecast(window.start, window.end).total != Fraction(
                    signed
                ):
                    failures.append(f"{window.start}: forecast of one window")
            check(
                f"closeout.{label}.{polarity.name} over {len(windows)} windows",
                not failures and len(windows) > 50,
                "; ".join(failures[:5]),
            )


# ---------------------------------------------------------------------------
# 3. Calendars: leap February, DST, semi-monthly, fixed days, half-open
# ---------------------------------------------------------------------------


def test_calendars() -> None:
    feb = CalendarMonth().window_containing(datetime(2028, 2, 29, 23, tzinfo=UTC))
    check(
        "calendar.leap February 2028 is 29 days",
        feb.length_seconds == 29 * SECONDS_PER_DAY
        and feb.end == datetime(2028, 3, 1, tzinfo=UTC),
        repr(feb),
    )
    rent = Instrument("rent", Decimal("2000.00"), CalendarMonth())
    check(
        "calendar.leap February rent is 2000/29 per day",
        rent.rate_in(feb) * SECONDS_PER_DAY == Fraction(-2000, 29),
    )

    ny = CalendarMonth(zone="America/New_York")
    march = ny.window_containing(datetime(2026, 3, 15, tzinfo=UTC))
    check(
        "calendar.NY March 2026 opens at 00:00 EST and closes at 00:00 EDT",
        march.start == datetime(2026, 3, 1, 5, tzinfo=UTC)
        and march.end == datetime(2026, 4, 1, 4, tzinfo=UTC),
        repr(march),
    )
    check(
        "calendar.NY March 2026 is 31 days less one hour",
        march.length_seconds == 31 * SECONDS_PER_DAY - 3600,
        str(march.length_seconds),
    )
    november = ny.window_containing(datetime(2026, 11, 10, tzinfo=UTC))
    check(
        "calendar.NY November 2026 is 30 days plus one hour",
        november.length_seconds == 30 * SECONDS_PER_DAY + 3600,
        str(november.length_seconds),
    )
    ny_rent = Instrument("rent", Decimal("2000.00"), ny)
    check(
        "calendar.NY March rate is 2000 over its real length",
        ny_rent.rate_in(march) == Fraction(-2000, 31 * SECONDS_PER_DAY - 3600)
        and ny_rent.accrued_in(march, march.end) == -2000,
    )
    local_midnight = datetime(2026, 3, 1, tzinfo=_NEW_YORK)
    check(
        "calendar.a local-midnight instant opens its own window (half-open)",
        ny.window_containing(local_midnight).start == local_midnight
        and ny.window_containing(local_midnight - timedelta(microseconds=1)).end
        == local_midnight,
    )
    utc_month = CalendarMonth().window_containing(datetime(2026, 3, 1, 3, tzinfo=UTC))
    check(
        "calendar.the same instant is in March UTC and February New York",
        utc_month.start == datetime(2026, 3, 1, tzinfo=UTC)
        and ny.window_containing(datetime(2026, 3, 1, 3, tzinfo=UTC)).start
        == datetime(2026, 2, 1, 5, tzinfo=UTC),
    )

    semi = SemiMonthly()
    first = semi.window_containing(datetime(2026, 2, 15, 23, tzinfo=UTC))
    second = semi.window_containing(datetime(2026, 2, 16, tzinfo=UTC))
    check(
        "calendar.semi-monthly February is [1st, 16th) + [16th, Mar 1st)",
        first
        == Window(datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 2, 16, tzinfo=UTC))
        and second
        == Window(datetime(2026, 2, 16, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
        f"{first!r} {second!r}",
    )
    check(
        "calendar.semi-monthly December rolls into January",
        semi.next_boundary(datetime(2026, 12, 20, tzinfo=UTC))
        == datetime(2027, 1, 1, tzinfo=UTC)
        and semi.previous_boundary(datetime(2027, 1, 3, tzinfo=UTC))
        == datetime(2027, 1, 1, tzinfo=UTC),
    )

    biweekly = FixedDays(days=14, epoch=date(2026, 1, 2))
    before = biweekly.window_containing(datetime(2025, 12, 25, tzinfo=UTC))
    check(
        "calendar.fixed days extend before the epoch",
        before
        == Window(datetime(2025, 12, 19, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)),
        repr(before),
    )
    check(
        "calendar.fixed days: 14 days after the epoch is a boundary",
        biweekly.previous_boundary(datetime(2026, 1, 16, 1, tzinfo=UTC))
        == datetime(2026, 1, 16, tzinfo=UTC),
    )

    wednesday = IsoWeek(anchor=Weekday.WEDNESDAY)
    week = wednesday.window_containing(datetime(2026, 2, 14, tzinfo=UTC))
    check(
        "calendar.a Wednesday-anchored week runs Wed -> Wed",
        week.start == datetime(2026, 2, 11, tzinfo=UTC)
        and week.end == datetime(2026, 2, 18, tzinfo=UTC),
        repr(week),
    )


# ---------------------------------------------------------------------------
# 4. Forecasts and posted totals
# ---------------------------------------------------------------------------


def test_forecast_and_posted() -> None:
    household = _household()
    a = datetime(2026, 2, 20, 6, tzinfo=UTC)
    b = datetime(2026, 3, 1, tzinfo=UTC)
    c = datetime(2026, 3, 10, 18, tzinfo=UTC)
    whole = household.forecast(a, c)
    check(
        "forecast.across a month boundary = sum of the two partial integrals",
        whole.total == household.forecast(a, b).total + household.forecast(b, c).total,
    )
    by_instrument = Fraction(0)
    for instrument in household.instruments:
        for window in instrument.tiling.windows(a, c):
            by_instrument += instrument.accrued_in(window, c) - instrument.accrued_in(
                window, a
            )
    check(
        "forecast.total = sum of every instrument's accrual differences",
        whole.total == by_instrument,
        f"{whole.total} vs {by_instrument}",
    )
    starts = [s.start for s in whole.segments]
    check(
        "forecast.walks every boundary (Feb 23, Mar 1, Mar 2, Mar 9)",
        starts
        == [
            a,
            datetime(2026, 2, 23, tzinfo=UTC),
            datetime(2026, 3, 1, tzinfo=UTC),
            datetime(2026, 3, 2, tzinfo=UTC),
            datetime(2026, 3, 9, tzinfo=UTC),
        ],
        repr(starts),
    )
    march_rate = [
        s for s in whole.segments if s.start == datetime(2026, 3, 2, tzinfo=UTC)
    ]
    check(
        "forecast.the rate after Mar 1 is the March density",
        _per_day(march_rate[0].net_rate_per_second * SECONDS_PER_DAY)
        == Decimal("-110.9213"),
    )
    check(
        "forecast.an empty interval moves nothing",
        household.forecast(a, a).total == 0 and household.forecast(a, a).segments == (),
    )
    monthly = Schedule(
        "USD",
        tuple(i for i in household.instruments if isinstance(i.tiling, CalendarMonth)),
    )
    february = monthly.forecast(
        datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)
    )
    check(
        "forecast.February's monthly instruments close on the nose",
        february.total == Fraction(Decimal("-2109.99"))
        and fraction_to_decimal(february.total) == Decimal("-2109.99"),
        str(february.total),
    )

    year = household.posted_in_year(2026)
    lines = {line.name: (line.windows, line.amount) for line in year.lines}
    check(
        "posted.2026: twelve months, 52 Monday weeks",
        lines
        == {
            "rent": (12, Decimal("-24000.00")),
            "phone": (12, Decimal("-1200.00")),
            "saas": (12, Decimal("-119.88")),
            "groceries": (52, Decimal("-15600.00")),
        },
        repr(lines),
    )
    check(
        "posted.2026 total is the sum of posted windows",
        year.total == Decimal("-40919.88"),
        str(year.total),
    )
    leap = household.posted_in_year(2024)
    check(
        "posted.2024 starts on a Monday: 53 grocery weeks, not a mean year",
        {line.name: line.windows for line in leap.lines}["groceries"] == 53,
    )


# ---------------------------------------------------------------------------
# 5. Refusals
# ---------------------------------------------------------------------------


def test_refusals() -> None:
    t = datetime(2026, 2, 1, tzinfo=UTC)
    cases = [
        ("zero-length window", lambda: Window(t, t), "zero- or negative-length"),
        (
            "negative-length window",
            lambda: Window(t, t - timedelta(seconds=1)),
            "zero- or negative-length",
        ),
        (
            "zero fixed days",
            lambda: FixedDays(days=0, epoch=date(2026, 1, 1)),
            "must be positive",
        ),
        (
            "negative fixed days",
            lambda: FixedDays(days=-7, epoch=date(2026, 1, 1)),
            "must be positive",
        ),
        (
            "naive window",
            lambda: Window(datetime(2026, 2, 1), datetime(2026, 3, 1)),
            "timezone-aware",
        ),
        (
            "naive instant",
            lambda: CalendarMonth().window_containing(datetime(2026, 2, 1)),
            "timezone-aware",
        ),
        (
            "naive schedule instant",
            lambda: _household().at(datetime(2026, 2, 1)),
            "timezone-aware",
        ),
        (
            "float amount",
            lambda: Instrument("saas", 9.99, CalendarMonth()),  # type: ignore[arg-type]
            "exact Decimal, got float",
            TypeError,
        ),
        (
            "int amount",
            lambda: Instrument("saas", 10, CalendarMonth()),  # type: ignore[arg-type]
            "exact Decimal, got int",
            TypeError,
        ),
        (
            "infinite amount",
            lambda: Instrument("saas", Decimal("Infinity"), CalendarMonth()),
            "must be finite",
        ),
        (
            "negative amount",
            lambda: Instrument("saas", Decimal(-1), CalendarMonth()),
            "the sign is the polarity's",
        ),
        (
            "bare tiling",
            lambda: Instrument("saas", Decimal(1), Tiling()),
            "tiling must be",
            TypeError,
        ),
        (
            "unknown zone",
            lambda: CalendarMonth(zone="Mars/Olympus_Mons"),
            "unknown time zone",
        ),
        (
            "mixed currencies",
            lambda: Schedule(
                "USD",
                (Instrument("rent", Decimal(1), CalendarMonth(), currency="EUR"),),
            ),
            "'EUR', not the schedule's 'USD'",
        ),
        (
            "duplicate names",
            lambda: Schedule(
                "USD",
                (
                    Instrument("rent", Decimal(1), CalendarMonth()),
                    Instrument("rent", Decimal(2), CalendarMonth()),
                ),
            ),
            "two instruments named 'rent' are in force at once",
        ),
        (
            "forecast backwards",
            lambda: _household().forecast(t, t - timedelta(days=1)),
            "is before start",
        ),
    ]
    for name, fn, needle, *kind in cases:
        ok, message = _refusal(fn, needle, kind[0] if kind else ValueError)
        check(f"refuses.{name}", ok, message)


# ---------------------------------------------------------------------------
# 6. Properties
# ---------------------------------------------------------------------------

_instants = st.datetimes(
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2040, 1, 1),
    timezones=st.just(UTC),
)
_amounts = st.decimals(
    min_value=Decimal(0),
    max_value=Decimal(1_000_000),
    allow_nan=False,
    allow_infinity=False,
    places=6,
)
_tilings = st.sampled_from(_TILINGS)
_steps = st.integers(min_value=0, max_value=1_000_000)


@given(
    t=_instants,
    tiling=_tilings,
    amount=_amounts,
    polarity=st.sampled_from(Polarity),
    k1=_steps,
    k2=_steps,
)
@settings(max_examples=_EXAMPLES)
def prop_accrual_is_monotone_and_bounded(t, tiling, amount, polarity, k1, k2):
    instrument = Instrument("x", amount, tiling, polarity)
    window = tiling.window_containing(t)
    assert window.start <= t < window.end
    left = (window.end - t) // timedelta(microseconds=1)
    lo, hi = sorted((k1, k2))
    t1 = t + timedelta(microseconds=left * lo // 1_000_000)
    t2 = t + timedelta(microseconds=left * hi // 1_000_000)
    # Unsigned: an expense accrues negative, so undo the polarity to compare.
    a1 = instrument.accrued_in(window, t1) * polarity.value
    a2 = instrument.accrued_in(window, t2) * polarity.value
    assert 0 <= a1 <= a2 <= Fraction(amount), (a1, a2, amount)
    assert instrument.accrued_in(window, window.end) == Fraction(
        instrument.signed_amount
    )


@given(
    t=_instants, span=st.integers(min_value=0, max_value=90 * SECONDS_PER_DAY), k=_steps
)
@settings(max_examples=_EXAMPLES)
def prop_forecast_splits_exactly(t, span, k):
    household = _household(salary=True)
    end = t + timedelta(seconds=span)
    mid = t + timedelta(
        microseconds=(end - t) // timedelta(microseconds=1) * k // 1_000_000
    )
    whole = household.forecast(t, end).total
    assert (
        whole == household.forecast(t, mid).total + household.forecast(mid, end).total
    )


# ---------------------------------------------------------------------------
# 5b. Extremes: the calendar's ends, hostile sizes, one error convention
# ---------------------------------------------------------------------------


def test_extremes() -> None:
    utc = datetime(2026, 2, 1, tzinfo=UTC)
    widest = Decimal("99999999999999999999.999999999999999999")  # NUMERIC(38, 18)
    cases = [
        (
            "a month closing in year 10000",
            lambda: CalendarMonth().window_containing(
                datetime(9999, 12, 15, tzinfo=UTC)
            ),
            "representable calendar",
            CalendarRangeError,
        ),
        (
            "a Tokyo month opening before year 1",
            lambda: CalendarMonth(zone="Asia/Tokyo").window_containing(
                datetime(1, 1, 1, tzinfo=UTC)
            ),
            "representable calendar",
            CalendarRangeError,
        ),
        (
            "a year-1 instant east of UTC",
            lambda: CalendarMonth().window_containing(
                datetime(1, 1, 1, 3, tzinfo=ZoneInfo("Asia/Tokyo"))
            ),
            "representable calendar",
            CalendarRangeError,
        ),
        (
            "fixed days past a century",
            lambda: FixedDays(days=10**9, epoch=date(2026, 1, 1)),
            "FIXED_DAYS_MAX",
        ),
        (
            "fixed days epoch that is not a date",
            lambda: FixedDays(days=7, epoch="x"),  # type: ignore[arg-type]
            "must be a date",
            TypeError,
        ),
        (
            "fixed days epoch that is an instant",
            lambda: FixedDays(days=7, epoch=datetime(2026, 1, 1, tzinfo=UTC)),
            "must be a date",
            TypeError,
        ),
        (
            "fixed days as a float",
            lambda: FixedDays(days=7.0, epoch=date(2026, 1, 1)),  # type: ignore[arg-type]
            "must be an int",
            TypeError,
        ),
        (
            "iso week anchor as an int",
            lambda: IsoWeek(anchor=0),  # type: ignore[arg-type]
            "must be a Weekday",
            TypeError,
        ),
        (
            "an amount past the ledger's integer digits",
            lambda: Instrument("x", Decimal("1e999999"), CalendarMonth()),
            "integer digits",
        ),
        (
            "an amount of 10**20",
            lambda: Instrument("x", Decimal("1e20"), CalendarMonth()),
            "integer digits",
        ),
        (
            "an amount finer than the ledger",
            lambda: Instrument("x", Decimal("1." + "3" * 59), CalendarMonth()),
            "decimal places",
        ),
        (
            "a polarity that is not a Polarity",
            lambda: Instrument("x", Decimal(1), CalendarMonth(), 1),  # type: ignore[arg-type]
            "must be a Polarity",
            TypeError,
        ),
        (
            "instruments as a list",
            lambda: Schedule("USD", [Instrument("x", Decimal(1), CalendarMonth())]),  # type: ignore[arg-type]
            "must be a tuple",
            TypeError,
        ),
        (
            "a date where an instant belongs",
            lambda: CalendarMonth().window_containing(date(2026, 2, 1)),  # type: ignore[arg-type]
            "timezone-aware datetime",
            TypeError,
        ),
        (
            "a century of daily windows",
            lambda: Schedule(
                "USD",
                (
                    Instrument(
                        "x", Decimal(1), FixedDays(days=1, epoch=date(2026, 1, 1))
                    ),
                ),
            ).forecast(utc, utc + timedelta(days=36_525)),
            "TILING_MAX_WINDOWS",
        ),
        (
            "posted_in_year(9999): its end is year 10000",
            lambda: _household().posted_in_year(9999),
            "representable calendar",
            CalendarRangeError,
        ),
        (
            "posted_in_year as a str",
            lambda: _household().posted_in_year("2026"),  # type: ignore[arg-type]
            "must be an int",
            TypeError,
        ),
    ]
    for name, fn, needle, *kind in cases:
        ok, message = _refusal(fn, needle, kind[0] if kind else ValueError)
        check(f"extremes.refuses {name}", ok, message)

    check(
        "extremes.a century of days is the bound, and FIXED_DAYS_MAX itself is allowed",
        FixedDays(days=FIXED_DAYS_MAX, epoch=date(2026, 1, 1)).days == FIXED_DAYS_MAX,
    )
    century = Schedule("USD", (Instrument("rent", Decimal("1.00"), CalendarMonth()),))
    posted = century.posted_total(
        datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)
    )
    check(
        "extremes.a century of months is exactly TILING_MAX_WINDOWS and is walked",
        posted.lines[0].windows == TILING_MAX_WINDOWS == 1_200,
        repr(posted.lines[0]),
    )
    last = CalendarMonth().window_containing(datetime(9999, 11, 15, tzinfo=UTC))
    check(
        "extremes.November 9999 is still a window",
        last.end == datetime(9999, 12, 1, tzinfo=UTC),
        repr(last),
    )
    for amount in (
        widest,
        Decimal("0.000000000000000001"),
        Decimal("1.000000000000000000000"),
    ):
        instrument = Instrument("x", amount, CalendarMonth(zone="America/New_York"))
        window = instrument.tiling.window_containing(utc)
        # copy_negate, not unary minus: minus rounds to the default 28 digits.
        closed = fraction_to_decimal(instrument.accrued_in(window, window.end))
        check(
            f"extremes.{amount} closes out digit for digit",
            closed == amount.copy_negate() == instrument.signed_amount,
            f"{closed} / {instrument.signed_amount}",
        )
    household = _household()
    check(
        "extremes.Schedule.instrument finds by name",
        household.instrument("rent", utc) is household.instruments[0],
    )
    cutover = datetime(2026, 7, 1, tzinfo=UTC)
    old = Instrument("pro", Decimal("49.00"), CalendarMonth(), effective_until=cutover)
    new = Instrument("pro", Decimal("59.00"), CalendarMonth(), effective_from=cutover)
    versioned = Schedule("USD", (new, old))
    check(
        "extremes.Schedule.instrument finds the version in force",
        versioned.instrument("pro", cutover - timedelta(microseconds=1)) is old
        and versioned.instrument("pro", cutover) is new,
    )
    gap = Schedule("USD", (old,))
    for name, fn, needle in (
        ("a missing name", lambda: household.instrument("yacht", utc), "yacht"),
        (
            "an instant no version covers",
            lambda: gap.instrument("pro", cutover),
            "no version of 'pro' is in force",
        ),
    ):
        try:
            fn()
            missing = "not raised"
        except KeyError as exc:
            missing = str(exc)
        check(
            f"extremes.Schedule.instrument refuses {name}", needle in missing, missing
        )
    check(
        "extremes.Weekday has one owner",
        accrual_module.Weekday is Weekday and windows_module.Weekday is Weekday,
    )


def run_tests() -> bool:
    print("\n-- Windowed accrual --\n")
    test_household_example()
    test_exact_closeout_everywhere()
    test_calendars()
    test_forecast_and_posted()
    test_refusals()
    test_extremes()
    run_property(prop_accrual_is_monotone_and_bounded)
    run_property(prop_forecast_splits_exactly)
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
