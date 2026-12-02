"""Weekly recurring windows in a local zone (``hyperdjango.windows``).

Proves:
1. The marketplace fixture: one listing, a peak window (weekdays 09:00-17:00
   New York) and an off-peak window (the rest of the week), a request at 16:59
   vs 17:01 ET picks different cards with no overlap — in the weeks either side
   of the March and November 2026 DST changes, where 17:00 ET is 22:00Z one
   week and 21:00Z the next.
2. DST rule: containment is the wall clock the instant actually reads. Spring
   forward: a span inside the skipped hour is never open; one starting inside
   it opens at the transition. Fall back: a span over the repeated hour is open
   during both occurrences.
3. Spans crossing midnight and the Sunday -> Monday week wrap.
4. A half-hour zone (Asia/Kolkata) and a zone with no DST (Asia/Tokyo).
5. ``next_change`` examples, and Hypothesis over random windows, zones and
   instants: containment is constant on sampled points of [t, next_change(t))
   and flips at next_change(t).
6. Refusals by name: overlapping spans, empty span, sub-minute and zoned span
   times, unknown zone, no spans, naive instants, overlapping or multi-zone
   choices, duplicate window names. No window is ``NoWindow``, not a default.

# hyper-test: unit
"""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.civil import Weekday, minute_of_week
from hyperdjango.testkit import check, finish, run_main, run_property
from hyperdjango.windows import (
    MINUTES_PER_DAY,
    MINUTES_PER_WEEK,
    NoWindow,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowMatch,
)

_EXAMPLES = 200
_NY = "America/New_York"
_NEW_YORK = ZoneInfo(_NY)
_WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)


def _ny(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=_NEW_YORK)


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def _span(a: int, b: int) -> WeeklySpan:
    """A span from minute-of-week ``a`` to ``b`` (``b`` may be 10080)."""
    b %= MINUTES_PER_WEEK
    return WeeklySpan(
        Weekday(a // MINUTES_PER_DAY),
        time(a % MINUTES_PER_DAY // 60, a % 60),
        Weekday(b // MINUTES_PER_DAY),
        time(b % MINUTES_PER_DAY // 60, b % 60),
    )


def _raises(name: str, fn, needle: str) -> None:
    try:
        fn()
    except (ValueError, TypeError) as exc:
        check(name, needle in str(exc), f"message was {exc!s}")
        return
    check(name, False, "did not raise")


def _card_windows() -> WindowedChoice[str]:
    peak = WeeklyWindow("peak", _NY, WeeklySpan.every(_WEEKDAYS, time(9), time(17)))
    off_peak = WeeklyWindow(
        "off-peak",
        _NY,
        WeeklySpan.every(_WEEKDAYS[:4], time(17), time(9))
        + (WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),),
    )
    return WindowedChoice(
        (WindowChoice(peak, "card-peak"), WindowChoice(off_peak, "card-off-peak"))
    )


def test_marketplace_fixture() -> None:
    cards = _card_windows()
    check("fixture: the two windows partition the week", cards.covers_week)
    # Friday before / Monday after each 2026 change, and the change weeks' ends.
    days = [(2026, 3, 6), (2026, 3, 9), (2026, 10, 30), (2026, 11, 2)]
    for y, m, d in days:
        before = cards.pick(_ny(y, m, d, 16, 59))
        after = cards.pick(_ny(y, m, d, 17, 1))
        label = f"{y}-{m:02}-{d:02}"
        check(
            f"fixture {label}: 16:59 ET is the peak card",
            isinstance(before, WindowMatch) and before.value == "card-peak",
            repr(before),
        )
        check(
            f"fixture {label}: 17:01 ET is the off-peak card",
            isinstance(after, WindowMatch) and after.value == "card-off-peak",
            repr(after),
        )
        check(
            f"fixture {label}: the card changes at exactly 17:00 ET",
            cards.next_change(_ny(y, m, d, 16, 59)) == _ny(y, m, d, 17),
        )
    # The same wall time is a different UTC instant either side of the change.
    check(
        "fixture: 17:00 ET is 22:00Z before and 21:00Z after spring forward",
        _ny(2026, 3, 6, 17).astimezone(UTC) == _utc(2026, 3, 6, 22)
        and _ny(2026, 3, 9, 17).astimezone(UTC) == _utc(2026, 3, 9, 21),
    )
    check(
        "fixture: 21:30Z is off-peak on Mar 9 but peak on Mar 6",
        cards.pick(_utc(2026, 3, 9, 21, 30)).value == "card-off-peak"  # type: ignore[union-attr]
        and cards.pick(_utc(2026, 3, 6, 21, 30)).value == "card-peak",  # type: ignore[union-attr]
    )
    only_peak = WindowedChoice((cards.choices[0],))
    miss = only_peak.pick(_ny(2026, 3, 9, 17, 1))
    check(
        "fixture: an instant outside every window is NoWindow",
        isinstance(miss, NoWindow) and miss.minute_of_week == 17 * 60 + 1,
        repr(miss),
    )
    check(
        "fixture: a single peak window does not cover the week",
        not only_peak.covers_week,
    )


def test_dst_rule() -> None:
    sunday_march = Weekday.SUNDAY  # 2026-03-08, clocks go 02:00 EST -> 03:00 EDT
    skipped = WeeklyWindow(
        "skipped",
        _NY,
        (WeeklySpan(sunday_march, time(2, 30), sunday_march, time(2, 45)),),
    )
    minutes = {
        minute_of_week(_utc(2026, 3, 8, 6) + timedelta(minutes=k), _NY)
        for k in range(120)
    }
    check(
        "spring forward: no instant reads local 02:00-02:59",
        not any(
            6 * MINUTES_PER_DAY + 120 <= m < 6 * MINUTES_PER_DAY + 180 for m in minutes
        ),
    )
    check(
        "spring forward: a span inside the skipped hour is not open that day",
        not any(
            skipped.contains(_utc(2026, 3, 8, 6) + timedelta(minutes=k))
            for k in range(180)
        ),
    )
    check(
        "spring forward: its next change is the following Sunday 02:30 EDT",
        skipped.next_change(_utc(2026, 3, 8, 6, 50)) == _ny(2026, 3, 15, 2, 30),
        repr(skipped.next_change(_utc(2026, 3, 8, 6, 50))),
    )
    straddle = WeeklyWindow(
        "straddle", _NY, (WeeklySpan(sunday_march, time(2, 30), sunday_march, time(4)),)
    )
    check(
        "spring forward: a span starting in the gap opens at the transition 07:00Z",
        straddle.next_change(_utc(2026, 3, 8, 6, 50)) == _utc(2026, 3, 8, 7)
        and straddle.contains(_utc(2026, 3, 8, 7))
        and not straddle.contains(_utc(2026, 3, 8, 6, 59, 59)),
    )

    # 2026-11-01: 01:00-01:59 occurs at 05:00Z (EDT) and again at 06:00Z (EST).
    repeated = WeeklyWindow(
        "repeated",
        _NY,
        (WeeklySpan(Weekday.SUNDAY, time(1, 30), Weekday.SUNDAY, time(1, 45)),),
    )
    check(
        "fall back: the span is open in the first occurrence (01:35 EDT)",
        repeated.contains(_utc(2026, 11, 1, 5, 35)),
    )
    check(
        "fall back: and in the second occurrence (01:35 EST)",
        repeated.contains(_utc(2026, 11, 1, 6, 35)),
    )
    check(
        "fall back: it closes at 01:45 EDT and reopens at 01:30 EST",
        repeated.next_change(_utc(2026, 11, 1, 5, 35)) == _utc(2026, 11, 1, 5, 45)
        and repeated.next_change(_utc(2026, 11, 1, 5, 45)) == _utc(2026, 11, 1, 6, 30),
    )
    over = WeeklyWindow(
        "over", _NY, (WeeklySpan(Weekday.SUNDAY, time(1, 15), Weekday.SUNDAY, time(3)),)
    )
    check(
        "fall back: a span from 01:15 closes when the clock falls back to 01:00",
        over.contains(_utc(2026, 11, 1, 5, 45))
        and over.next_change(_utc(2026, 11, 1, 5, 45)) == _utc(2026, 11, 1, 6)
        and not over.contains(_utc(2026, 11, 1, 6))
        and over.next_change(_utc(2026, 11, 1, 6)) == _utc(2026, 11, 1, 6, 15),
    )


def test_crossings() -> None:
    late = WeeklyWindow(
        "late", _NY, (WeeklySpan(Weekday.FRIDAY, time(22), Weekday.SATURDAY, time(2)),)
    )
    check(
        "midnight: Fri 21:59 out, Sat 01:00 in, Sat 02:00 out",
        not late.contains(_ny(2026, 5, 8, 21, 59))
        and late.contains(_ny(2026, 5, 9, 1))
        and not late.contains(_ny(2026, 5, 9, 2)),
    )
    check(
        "midnight: the span is 240 minutes over one merged range",
        late.length_minutes == 240 and late.weekly_minutes == ((7080, 7320),),
    )
    overnight = WeeklySpan.every((Weekday.MONDAY,), time(22), time(6))
    check(
        "midnight: every() ends an overnight span on the following day",
        overnight == (WeeklySpan(Weekday.MONDAY, time(22), Weekday.TUESDAY, time(6)),),
    )

    wrap = WeeklyWindow(
        "wrap", _NY, (WeeklySpan(Weekday.SUNDAY, time(22), Weekday.MONDAY, time(6)),)
    )
    check(
        "week wrap: Sun 23:00 in, Mon 05:59 in, Mon 06:00 out, Sun 21:59 out",
        wrap.contains(_ny(2026, 5, 10, 23))
        and wrap.contains(_ny(2026, 5, 11, 5, 59))
        and not wrap.contains(_ny(2026, 5, 11, 6))
        and not wrap.contains(_ny(2026, 5, 10, 21, 59)),
    )
    check(
        "week wrap: stored as two ranges, the int4multirange form",
        wrap.weekly_minutes == ((0, 360), (9960, 10080)),
        repr(wrap.weekly_minutes),
    )
    check(
        "week wrap: Monday 00:00 is not a change",
        wrap.next_change(_ny(2026, 5, 10, 23)) == _ny(2026, 5, 11, 6)
        and wrap.next_change(_ny(2026, 5, 10, 21)) == _ny(2026, 5, 10, 22),
    )
    to_midnight = WeeklyWindow(
        "to-midnight",
        _NY,
        (WeeklySpan(Weekday.SUNDAY, time(20), Weekday.MONDAY, time(0)),),
    )
    check(
        "week wrap: a span ending Monday 00:00 closes there",
        to_midnight.next_change(_ny(2026, 5, 10, 21)) == _ny(2026, 5, 11)
        and not to_midnight.contains(_ny(2026, 5, 11)),
    )
    always = WeeklyWindow(
        "always",
        "UTC",
        (
            WeeklySpan(Weekday.MONDAY, time(0), Weekday.SUNDAY, time(23, 59)),
            WeeklySpan(Weekday.SUNDAY, time(23, 59), Weekday.MONDAY, time(0)),
        ),
    )
    check(
        "a window covering the whole week never changes",
        always.next_change(_utc(2026, 5, 10)) is None
        and always.contains(_utc(2026, 5, 10)),
    )


def test_other_zones() -> None:
    kolkata = "Asia/Kolkata"
    check(
        "half-hour zone: Monday 00:00Z is minute 330 in Kolkata",
        minute_of_week(_utc(2026, 5, 11), kolkata) == 330,
    )
    shift = WeeklyWindow(
        "shift",
        kolkata,
        (WeeklySpan(Weekday.MONDAY, time(9), Weekday.MONDAY, time(17)),),
    )
    check(
        "half-hour zone: 03:29Z (08:59 IST) out, 03:30Z (09:00 IST) in",
        not shift.contains(_utc(2026, 5, 11, 3, 29))
        and shift.contains(_utc(2026, 5, 11, 3, 30)),
    )
    check(
        "half-hour zone: next change lands on the half hour in UTC",
        shift.next_change(_utc(2026, 5, 11, 3)) == _utc(2026, 5, 11, 3, 30)
        and shift.next_change(_utc(2026, 5, 11, 4)) == _utc(2026, 5, 11, 11, 30),
    )
    tokyo = WeeklyWindow(
        "tokyo", "Asia/Tokyo", WeeklySpan.every(_WEEKDAYS, time(9), time(17))
    )
    # No DST: 09:00 JST is 00:00Z on every weekday of the year.
    mondays = [_utc(2026, 1, 5) + timedelta(weeks=k) for k in range(52)]
    check(
        "no-DST zone: opens at 00:00Z every Monday of 2026",
        all(
            tokyo.contains(m) and not tokyo.contains(m - timedelta(minutes=1))
            for m in mondays
        ),
    )
    check(
        "no-DST zone: next change is always eight hours after opening",
        all(tokyo.next_change(m) == m + timedelta(hours=8) for m in mondays),
    )
    check(
        "minute_of_week floors seconds",
        minute_of_week(_ny(2026, 5, 11, 16, 59, 59, 999999), _NY) == 16 * 60 + 59,
    )


def test_refusals() -> None:
    mon = Weekday.MONDAY
    _raises(
        "overlap within a window names both spans",
        lambda: WeeklyWindow(
            "w",
            _NY,
            (
                WeeklySpan(mon, time(9), mon, time(17)),
                WeeklySpan(mon, time(16), mon, time(18)),
            ),
        ),
        "Mon 09:00 -> Mon 17:00 and Mon 16:00 -> Mon 18:00 overlap",
    )
    _raises(
        "overlap across the week wrap is refused",
        lambda: WeeklyWindow(
            "w",
            _NY,
            (
                WeeklySpan(Weekday.SUNDAY, time(22), mon, time(6)),
                WeeklySpan(mon, time(5), mon, time(7)),
            ),
        ),
        "overlap",
    )
    _raises("empty span", lambda: WeeklySpan(mon, time(9), mon, time(9)), "is empty")
    _raises(
        "sub-minute span time",
        lambda: WeeklySpan(mon, time(9, 0, 30), mon, time(10)),
        "finer than a minute",
    )
    _raises(
        "zoned span time",
        lambda: WeeklySpan(mon, time(9, tzinfo=UTC), mon, time(10)),
        "window owns the zone",
    )
    _raises(
        "int day", lambda: WeeklySpan(0, time(9), mon, time(10)), "must be a Weekday"
    )  # type: ignore[arg-type]
    _raises(
        "unknown zone",
        lambda: WeeklyWindow(
            "w", "Mars/Olympus_Mons", (WeeklySpan(mon, time(9), mon, time(10)),)
        ),
        "unknown time zone",
    )
    _raises("no spans", lambda: WeeklyWindow("w", _NY, ()), "never open")
    window = WeeklyWindow("w", _NY, (WeeklySpan(mon, time(9), mon, time(10)),))
    _raises(
        "naive instant",
        lambda: window.contains(datetime(2026, 5, 11, 9)),
        "timezone-aware",
    )
    _raises(
        "naive minute_of_week",
        lambda: minute_of_week(datetime(2026, 5, 11), _NY),
        "timezone-aware",
    )
    cards = _card_windows()
    peak = cards.choices[0]
    clash = WeeklyWindow("lunch", _NY, (WeeklySpan(mon, time(12), mon, time(13)),))
    _raises(
        "overlapping choices name both windows",
        lambda: WindowedChoice((peak, WindowChoice(clash, "card-lunch"))),
        "windows 'peak' and 'lunch' overlap",
    )
    elsewhere = WeeklyWindow(
        "tokyo",
        "Asia/Tokyo",
        (WeeklySpan(Weekday.SATURDAY, time(9), Weekday.SATURDAY, time(10)),),
    )
    _raises(
        "choices in two zones",
        lambda: WindowedChoice((peak, WindowChoice(elsewhere, "card-tokyo"))),
        "several zones",
    )
    _raises(
        "duplicate window names",
        lambda: WindowedChoice((peak, peak)),
        "two windows are named 'peak'",
    )
    _raises("empty choice", lambda: WindowedChoice(()), "at least one window")


_ZONES = [
    "America/New_York",
    "Asia/Kolkata",
    "Asia/Tokyo",
    "Europe/London",
    "Australia/Lord_Howe",
    "UTC",
]
_instants = st.datetimes(
    min_value=datetime(2024, 1, 1),
    max_value=datetime(2029, 12, 31),
    timezones=st.just(UTC),
)


@st.composite
def _windows(draw) -> WeeklyWindow:
    count = draw(st.integers(min_value=1, max_value=4))
    points = sorted(
        draw(
            st.sets(
                st.integers(min_value=0, max_value=MINUTES_PER_WEEK - 1),
                min_size=2 * count,
                max_size=2 * count,
            )
        )
    )
    rotation = draw(st.integers(min_value=0, max_value=MINUTES_PER_WEEK - 1))
    spans = tuple(
        _span(
            (points[2 * i] + rotation) % MINUTES_PER_WEEK,
            (points[2 * i + 1] + rotation) % MINUTES_PER_WEEK,
        )
        for i in range(count)
    )
    return WeeklyWindow("random", draw(st.sampled_from(_ZONES)), spans)


@given(
    window=_windows(),
    t=_instants,
    fractions=st.lists(st.integers(0, 999_999), min_size=1, max_size=8),
)
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_next_change_is_the_next_flip(window, t, fractions):
    change = window.next_change(t)
    assert change is not None and change > t
    state = window.contains(t)
    assert window.contains(change) != state
    width = (change - t) // timedelta(microseconds=1)
    samples = [t + timedelta(microseconds=width * k // 1_000_000) for k in fractions]
    samples.append(change - timedelta(microseconds=1))
    for point in samples:
        assert window.contains(point) == state, (point, change)


def run_tests() -> bool:
    print("\n-- Weekly windows --\n")
    test_marketplace_fixture()
    test_dst_rule()
    test_crossings()
    test_other_zones()
    test_refusals()
    run_property(prop_next_change_is_the_next_flip)
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
