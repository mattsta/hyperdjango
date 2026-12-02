"""Dated exceptions on weekly windows (``hyperdjango.windows``).

Proves:
1. A holiday: peak CLOSED on Memorial Day 2026 (Mon May 25) — 16:59 ET that
   day is no window with the peak card alone, and 17:01 ET is off-peak; with
   off-peak REPLACE'd to the whole day the pair partitions every date again.
   ``next_change`` skips the closed day and lands on local midnights where an
   exception date starts or ends.
2. An extra opening (OPEN_EXTRA) adds time, merges with a touching weekly span,
   and is refused when it shares a minute with the weekly spans that date.
3. A replaced day (REPLACE) is exactly its spans.
4. ``WindowedChoice``: two windows disjoint weekly but overlapping on an
   exception date are refused at construction, naming the date.
5. DST: exceptions on 2026-03-08 and 2026-11-01 (New York spring forward and
   fall back) follow the wall clock the instant reads; Santiago's transitions
   at local midnight meet an exception date's midnight exactly.
6. Refusals by name: two different exceptions on one date, an empty span,
   a span crossing midnight, zoned and sub-minute span times, a datetime as
   the date, CLOSED with spans, REPLACE/OPEN_EXTRA with none, overlapping
   exception spans.
7. Hypothesis over random windows, zones, instants near offset transitions and
   random exceptions: ``contains`` matches a direct reading of the exception,
   containment is constant on ``[t, next_change(t))`` and flips at it; and a
   ``WindowedChoice`` with random exceptions is accepted exactly when no
   wall-clock minute of an exception date is in two windows.

# hyper-test: unit
"""

from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.civil import Weekday
from hyperdjango.testkit import check, finish, run_main, run_property
from hyperdjango.windows import (
    MINUTES_PER_DAY,
    MINUTES_PER_WEEK,
    DaySpan,
    ExceptionKind,
    NoWindow,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowException,
    WindowMatch,
)

_EXAMPLES = 200
_CHOICE_EXAMPLES = 60
_NY = "America/New_York"
_NEW_YORK = ZoneInfo(_NY)
_SANTIAGO = "America/Santiago"
_WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
_MEMORIAL_DAY = date(2026, 5, 25)  # a Monday
_WHOLE_DAY = DaySpan(time(0), time(0))


def _ny(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=_NEW_YORK)


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def _raises(name: str, fn, needle: str) -> None:
    try:
        fn()
    except (ValueError, TypeError) as exc:
        check(name, needle in str(exc), f"message was {exc!s}")
        return
    check(name, False, "did not raise")


def _peak(*exceptions: WindowException) -> WeeklyWindow:
    return WeeklyWindow(
        "peak", _NY, WeeklySpan.every(_WEEKDAYS, time(9), time(17)), exceptions
    )


def _off_peak(*exceptions: WindowException) -> WeeklyWindow:
    return WeeklyWindow(
        "off-peak",
        _NY,
        WeeklySpan.every(_WEEKDAYS[:4], time(17), time(9))
        + (WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),),
        exceptions,
    )


def _cards(peak: WeeklyWindow, off_peak: WeeklyWindow) -> WindowedChoice[str]:
    return WindowedChoice(
        (WindowChoice(peak, "card-peak"), WindowChoice(off_peak, "card-off-peak"))
    )


def _value(match: WindowMatch[str] | NoWindow) -> str | None:
    return match.value if isinstance(match, WindowMatch) else None


def test_holiday() -> None:
    holiday = WindowException.closed(_MEMORIAL_DAY)
    cards = _cards(_peak(holiday), _off_peak())
    check(
        "holiday: 16:59 ET on the closed day is no window",
        isinstance(cards.pick(_ny(2026, 5, 25, 16, 59)), NoWindow),
    )
    check(
        "holiday: 17:01 ET on the closed day is off-peak",
        _value(cards.pick(_ny(2026, 5, 25, 17, 1))) == "card-off-peak",
    )
    check(
        "holiday: the Monday after is peak at 16:59 again",
        _value(cards.pick(_ny(2026, 6, 1, 16, 59))) == "card-peak",
    )
    check(
        "holiday: the pair no longer covers every date",
        not cards.covers_week,
    )
    check(
        "holiday: peak's next change from Friday 17:01 skips to Tuesday 09:00",
        cards.choices[0].window.next_change(_ny(2026, 5, 22, 17, 1))
        == _ny(2026, 5, 26, 9),
    )
    check(
        "holiday: off-peak closes at 09:00 on the holiday into no window",
        cards.next_change(_ny(2026, 5, 25, 8)) == _ny(2026, 5, 25, 9)
        and isinstance(cards.pick(_ny(2026, 5, 25, 9)), NoWindow),
    )

    covered = _cards(
        _peak(holiday), _off_peak(WindowException.replace(_MEMORIAL_DAY, _WHOLE_DAY))
    )
    check(
        "holiday: with off-peak REPLACE'd to the whole day, 16:59 ET is off-peak",
        _value(covered.pick(_ny(2026, 5, 25, 16, 59))) == "card-off-peak",
    )
    check(
        "holiday: and the pair covers every date again",
        covered.covers_week,
    )
    check(
        "holiday: off-peak runs Friday 17:00 through Tuesday 09:00",
        covered.choices[1].window.next_change(_ny(2026, 5, 22, 17, 1))
        == _ny(2026, 5, 26, 9),
    )

    # Local midnights: an exception date that starts or ends a closed stretch.
    closed_monday = _off_peak(WindowException.closed(_MEMORIAL_DAY))
    check(
        "midnight: off-peak closed Monday closes at Monday 00:00 ET exactly",
        closed_monday.next_change(_ny(2026, 5, 24, 23)) == _ny(2026, 5, 25)
        and closed_monday.contains(_ny(2026, 5, 24, 23, 59))
        and not closed_monday.contains(_ny(2026, 5, 25)),
    )
    check(
        "midnight: the closed date ends at Tue 00:00 ET, inside the weekly overnight span",
        closed_monday.next_change(_ny(2026, 5, 25, 12)) == _ny(2026, 5, 26)
        and closed_monday.contains(_ny(2026, 5, 26)),
    )
    check(
        "midnight: str names the exception",
        str(closed_monday).endswith("; except 2026-05-25 closed"),
        str(closed_monday),
    )


def test_extra_and_replace() -> None:
    saturday = date(2026, 5, 30)
    extra = _peak(WindowException.open_extra(saturday, DaySpan(time(10), time(14))))
    check(
        "extra: Saturday 10:00-14:00 is open, 09:59 and 14:00 are not",
        extra.contains(_ny(2026, 5, 30, 10))
        and extra.contains(_ny(2026, 5, 30, 13, 59))
        and not extra.contains(_ny(2026, 5, 30, 9, 59))
        and not extra.contains(_ny(2026, 5, 30, 14)),
    )
    check(
        "extra: next change finds the extra opening and its close",
        extra.next_change(_ny(2026, 5, 30, 8)) == _ny(2026, 5, 30, 10)
        and extra.next_change(_ny(2026, 5, 30, 10, 30)) == _ny(2026, 5, 30, 14)
        and extra.next_change(_ny(2026, 5, 30, 14)) == _ny(2026, 6, 1, 9),
    )
    check(
        "extra: the Saturday after is closed as usual",
        not extra.contains(_ny(2026, 6, 6, 11)),
    )
    check(
        "extra: ranges_on gives the exception day and the weekly day",
        extra.ranges_on(saturday) == ((600, 840),)
        and extra.ranges_on(date(2026, 6, 6)) == ()
        and extra.ranges_on(date(2026, 6, 1)) == ((540, 1020),),
    )
    touching = _peak(
        WindowException.open_extra(date(2026, 5, 20), DaySpan(time(17), time(19)))
    )
    check(
        "extra: an extra span touching the weekly span merges — one close at 19:00",
        touching.next_change(_ny(2026, 5, 20, 16)) == _ny(2026, 5, 20, 19)
        and touching.contains(_ny(2026, 5, 20, 18, 30))
        and touching.ranges_on(date(2026, 5, 20)) == ((540, 1140),),
    )
    _raises(
        "extra: an extra span sharing a minute with the weekly spans",
        lambda: _peak(
            WindowException.open_extra(date(2026, 5, 20), DaySpan(time(16), time(18)))
        ),
        "extra opening 16:00 -> 18:00 on 2026-05-20 overlaps the weekly spans",
    )

    friday = date(2026, 7, 3)
    replaced = _peak(WindowException.replace(friday, DaySpan(time(9), time(13))))
    check(
        "replace: 12:59 open, 13:00 closed, 16:00 closed on the replaced day",
        replaced.contains(_ny(2026, 7, 3, 12, 59))
        and not replaced.contains(_ny(2026, 7, 3, 13))
        and not replaced.contains(_ny(2026, 7, 3, 16)),
    )
    check(
        "replace: it closes at 13:00, then opens Monday 09:00",
        replaced.next_change(_ny(2026, 7, 3, 10)) == _ny(2026, 7, 3, 13)
        and replaced.next_change(_ny(2026, 7, 3, 13)) == _ny(2026, 7, 6, 9),
    )
    split = _peak(
        WindowException.replace(
            friday, DaySpan(time(8), time(10)), DaySpan(time(15), time(0))
        )
    )
    check(
        "replace: two spans, the second to the midnight that ends the date",
        split.ranges_on(friday) == ((480, 600), (900, 1440))
        and split.contains(_ny(2026, 7, 3, 23, 59))
        and split.next_change(_ny(2026, 7, 3, 16)) == _ny(2026, 7, 4)
        and not split.contains(_ny(2026, 7, 4)),
    )
    check(
        "replace: identical repeats are one exception",
        len(
            _peak(
                WindowException.closed(friday), WindowException.closed(friday)
            ).exceptions
        )
        == 1,
    )
    popup = WeeklyWindow(
        "pop-up",
        _NY,
        (),
        (WindowException.open_extra(friday, DaySpan(time(12), time(14))),),
    )
    check(
        "a window open only on an exception date: opens, closes, then never changes",
        popup.next_change(_ny(2026, 7, 1)) == _ny(2026, 7, 3, 12)
        and popup.next_change(_ny(2026, 7, 3, 12)) == _ny(2026, 7, 3, 14)
        and popup.next_change(_ny(2026, 7, 3, 14)) is None,
    )


def test_choice_overlap() -> None:
    saturday = date(2026, 5, 30)
    extra = WindowException.open_extra(saturday, DaySpan(time(10), time(14)))
    _raises(
        "choice: disjoint weekly, overlapping on an exception date, is refused",
        lambda: _cards(_peak(extra), _off_peak()),
        "windows 'off-peak' and 'peak' overlap on 2026-05-30, an exception date",
    )
    handed_over = _cards(
        _peak(extra),
        _off_peak(
            WindowException.replace(
                saturday, DaySpan(time(0), time(10)), DaySpan(time(14), time(0))
            )
        ),
    )
    check(
        "choice: accepted when off-peak hands the Saturday hours over",
        handed_over.covers_week
        and _value(handed_over.pick(_ny(2026, 5, 30, 11))) == "card-peak"
        and _value(handed_over.pick(_ny(2026, 5, 30, 14))) == "card-off-peak",
    )
    check(
        "choice: next change is the hand-over at 10:00",
        handed_over.next_change(_ny(2026, 5, 30, 9)) == _ny(2026, 5, 30, 10),
    )
    _raises(
        "choice: REPLACE on one window colliding with the other's weekly hours",
        lambda: _cards(
            _peak(),
            _off_peak(WindowException.replace(_MEMORIAL_DAY, _WHOLE_DAY)),
        ),
        "overlap on 2026-05-25",
    )


def test_dst_days() -> None:
    spring = date(2026, 3, 8)  # 02:00 EST -> 03:00 EDT at 07:00Z
    night = _peak(WindowException.replace(spring, DaySpan(time(1), time(4))))
    check(
        "spring forward: 01:59:59 EST and 03:00 EDT are both open",
        night.contains(_utc(2026, 3, 8, 6, 59, 59))
        and night.contains(_utc(2026, 3, 8, 7)),
    )
    check(
        "spring forward: opens at 01:00 EST (06:00Z), closes at 04:00 EDT (08:00Z)",
        night.next_change(_utc(2026, 3, 8, 5)) == _utc(2026, 3, 8, 6)
        and night.next_change(_utc(2026, 3, 8, 6, 30)) == _utc(2026, 3, 8, 8),
    )
    gap = _peak(WindowException.replace(spring, DaySpan(time(2, 15), time(2, 45))))
    check(
        "spring forward: a replaced span inside the skipped hour never opens",
        not any(
            gap.contains(_utc(2026, 3, 8, 5) + timedelta(minutes=k)) for k in range(300)
        )
        and gap.next_change(_utc(2026, 3, 8, 5)) == _ny(2026, 3, 9, 9),
    )
    straddle = _peak(WindowException.open_extra(spring, DaySpan(time(2, 30), time(5))))
    check(
        "spring forward: an extra span starting in the gap opens at the transition",
        straddle.next_change(_utc(2026, 3, 8, 6, 30)) == _utc(2026, 3, 8, 7)
        and not straddle.contains(_utc(2026, 3, 8, 6, 59, 59)),
    )

    fall = date(2026, 11, 1)  # 01:00-01:59 occurs at 05:00Z (EDT) and 06:00Z (EST)
    twice = _peak(WindowException.open_extra(fall, DaySpan(time(1, 30), time(1, 45))))
    check(
        "fall back: an extra span over the repeated hour is open in both",
        twice.contains(_utc(2026, 11, 1, 5, 35))
        and twice.contains(_utc(2026, 11, 1, 6, 35)),
    )
    check(
        "fall back: closes 01:45 EDT, reopens 01:30 EST, closes 01:45 EST",
        twice.next_change(_utc(2026, 11, 1, 5, 35)) == _utc(2026, 11, 1, 5, 45)
        and twice.next_change(_utc(2026, 11, 1, 5, 45)) == _utc(2026, 11, 1, 6, 30)
        and twice.next_change(_utc(2026, 11, 1, 6, 35)) == _utc(2026, 11, 1, 6, 45),
    )
    long_weekend = WeeklyWindow(
        "long-weekend",
        _NY,
        (WeeklySpan(Weekday.SATURDAY, time(0), Weekday.TUESDAY, time(0)),),
        (WindowException.closed(fall),),
    )
    check(
        "fall back: a closed 25-hour date closes at 00:00 EDT and reopens at 00:00 EST",
        long_weekend.next_change(_ny(2026, 10, 31, 12)) == _utc(2026, 11, 1, 4)
        and long_weekend.next_change(_utc(2026, 11, 1, 4)) == _utc(2026, 11, 2, 5),
    )
    popup = WeeklyWindow(
        "pop-up",
        _NY,
        (),
        (WindowException.open_extra(fall, DaySpan(time(1, 15), time(1, 45))),),
    )
    check(
        "fall back: an exception-only window reopens in the second 01:15, then never",
        popup.next_change(_utc(2026, 11, 1, 5, 50)) == _utc(2026, 11, 1, 6, 15)
        and popup.next_change(_utc(2026, 11, 1, 6, 45)) is None,
    )

    # Santiago changes offset at local midnight.
    santiago = ZoneInfo(_SANTIAGO)
    evenings = WeeklyWindow(
        "evenings",
        _SANTIAGO,
        (WeeklySpan(Weekday.SATURDAY, time(20), Weekday.SUNDAY, time(6)),),
        (WindowException.closed(date(2026, 9, 6)),),
    )
    check(
        "midnight DST (spring, 00:00 -> 01:00): a closed Sunday closes at the jump",
        evenings.next_change(datetime(2026, 9, 5, 23, 30, tzinfo=santiago))
        == _utc(2026, 9, 6, 4)
        and not evenings.contains(_utc(2026, 9, 6, 4)),
    )
    carried = WeeklyWindow(
        "carried",
        _SANTIAGO,
        (WeeklySpan(Weekday.SATURDAY, time(20), Weekday.SUNDAY, time(0)),),
        (WindowException.replace(date(2026, 9, 6), DaySpan(time(0), time(6))),),
    )
    check(
        "midnight DST (spring): a replaced Sunday continues the Saturday span to 06:00",
        carried.next_change(datetime(2026, 9, 5, 23, 30, tzinfo=santiago))
        == datetime(2026, 9, 6, 6, tzinfo=santiago),
    )
    autumn = WeeklyWindow(
        "autumn",
        _SANTIAGO,
        (WeeklySpan(Weekday.SATURDAY, time(22), Weekday.SUNDAY, time(6)),),
        (WindowException.closed(date(2026, 4, 5)),),
    )
    check(
        "midnight DST (fall, Sat 23:00 twice): closes at the one Sunday 00:00 (04:00Z)",
        autumn.next_change(_utc(2026, 4, 5, 2, 30)) == _utc(2026, 4, 5, 4)
        and autumn.contains(_utc(2026, 4, 5, 3, 59)),
    )


def test_refusals() -> None:
    day = date(2026, 5, 25)
    _raises(
        "two different exceptions on one date name both",
        lambda: _peak(
            WindowException.closed(day),
            WindowException.replace(day, DaySpan(time(9), time(12))),
        ),
        "two exceptions on 2026-05-25: 2026-05-25 closed and 2026-05-25 replace 09:00 -> 12:00",
    )
    _raises("empty exception span", lambda: DaySpan(time(9), time(9)), "is empty")
    _raises(
        "exception span crossing midnight",
        lambda: DaySpan(time(22), time(2)),
        "crosses midnight",
    )
    _raises(
        "zoned exception span time",
        lambda: DaySpan(time(9, tzinfo=UTC), time(10)),
        "window owns the zone",
    )
    _raises(
        "sub-minute exception span time",
        lambda: DaySpan(time(9), time(10, 0, 1)),
        "finer than a minute",
    )
    _raises(
        "a datetime as the exception date",
        lambda: WindowException.closed(datetime(2026, 5, 25)),
        "is a datetime",
    )
    _raises(
        "CLOSED with spans",
        lambda: WindowException(
            day, ExceptionKind.CLOSED, (DaySpan(time(9), time(10)),)
        ),
        "closed all day",
    )
    _raises(
        "REPLACE with no spans",
        lambda: WindowException.replace(day),
        "has no spans",
    )
    _raises(
        "OPEN_EXTRA with no spans",
        lambda: WindowException.open_extra(day),
        "has no spans",
    )
    _raises(
        "overlapping exception spans",
        lambda: WindowException.replace(
            day, DaySpan(time(9), time(12)), DaySpan(time(11), time(13))
        ),
        "spans 09:00 -> 12:00 and 11:00 -> 13:00 overlap",
    )
    _raises(
        "kind as a string",
        lambda: WindowException(day, "closed"),  # type: ignore[arg-type]
        "must be an ExceptionKind",
    )
    _raises(
        "no spans and only a closing exception",
        lambda: WeeklyWindow("w", _NY, (), (WindowException.closed(day),)),
        "never open",
    )
    _raises(
        "naive instant still refused",
        lambda: _peak(WindowException.closed(day)).contains(datetime(2026, 5, 25, 9)),
        "timezone-aware",
    )
    check(
        "the whole-date span reads 00:00 -> 24:00",
        str(_WHOLE_DAY) == "00:00 -> 24:00"
        and _WHOLE_DAY.end_minute == MINUTES_PER_DAY,
    )


# ── Properties ────────────────────────────────────────────────────────────

_ZONES = [
    "America/New_York",
    "America/Santiago",
    "Asia/Kolkata",
    "Europe/London",
    "Australia/Lord_Howe",
    "UTC",
]


@cache
def _transitions(zone: str) -> tuple[datetime, ...]:
    """Instants in 2026 at which ``zone``'s offset changes (to the minute)."""
    tz = ZoneInfo(zone)
    found: list[datetime] = []
    probe = _utc(2026, 1, 1)
    offset = probe.astimezone(tz).utcoffset()
    while probe < _utc(2027, 1, 1):
        step = probe + timedelta(minutes=30)
        now = step.astimezone(tz).utcoffset()
        if now != offset:
            found.append(step)
        offset, probe = now, step
    return tuple(found)


def _time_of(minute: int) -> time:
    return time(minute % MINUTES_PER_DAY // 60, minute % 60)


def _span_week(a: int, b: int) -> WeeklySpan:
    return WeeklySpan(
        Weekday(a // MINUTES_PER_DAY),
        _time_of(a),
        Weekday(b % MINUTES_PER_WEEK // MINUTES_PER_DAY),
        _time_of(b),
    )


def _day_spans(draw, low: int, high: int) -> tuple[DaySpan, ...]:
    """1-3 disjoint spans inside minute-of-day ``[low, high]`` — no more than
    the range has room for: each span takes two distinct minutes."""
    count = draw(st.integers(min_value=1, max_value=min(3, (high - low + 1) // 2)))
    points = sorted(
        draw(
            st.sets(
                st.integers(min_value=low, max_value=high),
                min_size=2 * count,
                max_size=2 * count,
            )
        )
    )
    return tuple(
        DaySpan(_time_of(points[2 * i]), _time_of(points[2 * i + 1]))
        for i in range(count)
    )


def _draw_exception(
    draw, weekly: tuple[tuple[int, int], ...], day: date
) -> WindowException:
    """A random exception on ``day``; an OPEN_EXTRA is drawn from the gaps of
    ``weekly`` (the window's weekly ranges that day) so it is never refused."""
    kind = draw(st.sampled_from(list(ExceptionKind)))
    if kind is ExceptionKind.CLOSED:
        return WindowException.closed(day)
    if kind is ExceptionKind.OPEN_EXTRA:
        gaps: list[tuple[int, int]] = []
        cursor = 0
        for a, b in weekly:
            if a > cursor:
                gaps.append((cursor, a))
            cursor = b
        if cursor < MINUTES_PER_DAY:
            gaps.append((cursor, MINUTES_PER_DAY))
        wide = [g for g in gaps if g[1] - g[0] >= 2]
        if wide:
            low, high = draw(st.sampled_from(wide))
            return WindowException(day, kind, _day_spans(draw, low, high))
    return WindowException(
        day, ExceptionKind.REPLACE, _day_spans(draw, 0, MINUTES_PER_DAY)
    )


@st.composite
def _case(draw) -> tuple[WeeklyWindow, datetime]:
    zone = draw(st.sampled_from(_ZONES))
    count = draw(st.integers(min_value=0, max_value=3))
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
        _span_week(
            (points[2 * i] + rotation) % MINUTES_PER_WEEK,
            (points[2 * i + 1] + rotation) % MINUTES_PER_WEEK,
        )
        for i in range(count)
    )
    anchors = _transitions(zone) or (_utc(2026, 6, 1),)
    t = draw(st.sampled_from(anchors)) + timedelta(
        seconds=draw(st.integers(min_value=-4 * 86400, max_value=4 * 86400))
    )
    local_day = t.astimezone(ZoneInfo(zone)).date()
    offsets = draw(
        st.sets(st.integers(min_value=-1, max_value=6), min_size=1, max_size=4)
    )
    weekly = WeeklyWindow("weekly", zone, spans).ranges_on if spans else lambda _day: ()
    exceptions = tuple(
        _draw_exception(draw, weekly(day), day)
        for day in (local_day + timedelta(days=k) for k in sorted(offsets))
    )
    if not spans and all(e.kind is ExceptionKind.CLOSED for e in exceptions):
        # A window with no weekly spans exists only through an opening.
        exceptions += (
            WindowException.replace(local_day + timedelta(days=7), _WHOLE_DAY),
        )
    return WeeklyWindow("random", zone, spans, exceptions), t


def _oracle_contains(window: WeeklyWindow, at: datetime) -> bool:
    local = at.astimezone(ZoneInfo(window.zone))
    minute = local.hour * 60 + local.minute
    for exception in window.exceptions:
        if exception.local_date != local.date():
            continue
        inside = any(s.start_minute <= minute < s.end_minute for s in exception.spans)
        if exception.kind is ExceptionKind.CLOSED:
            return False
        if exception.kind is ExceptionKind.REPLACE:
            return inside
        return inside or window.contains_minute(
            local.weekday() * MINUTES_PER_DAY + minute
        )
    return window.contains_minute(local.weekday() * MINUTES_PER_DAY + minute)


@given(
    case=_case(), fractions=st.lists(st.integers(0, 999_999), min_size=1, max_size=8)
)
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_exceptions_next_change_is_the_next_flip(case, fractions):
    window, t = case
    assert window.contains(t) == _oracle_contains(window, t)
    change = window.next_change(t)
    state = window.contains(t)
    if change is None:
        # Never changes again: sample the next two weeks.
        for k in fractions:
            point = t + timedelta(microseconds=k * 1_209_600)
            assert window.contains(point) == state, point
        return
    assert change > t
    assert window.contains(change) != state
    assert window.contains(change) == _oracle_contains(window, change)
    width = (change - t) // timedelta(microseconds=1)
    samples = [t + timedelta(microseconds=width * k // 1_000_000) for k in fractions]
    samples.append(change - timedelta(microseconds=1))
    for point in samples:
        assert window.contains(point) == state, (point, change)
        assert _oracle_contains(window, point) == state, (point, change)


_CHOICE_DATES = (
    date(2026, 3, 8),
    date(2026, 5, 25),
    date(2026, 5, 30),
    date(2026, 11, 1),
)


@st.composite
def _choice_case(draw) -> tuple[WeeklyWindow, WeeklyWindow]:
    peak_days = draw(st.sets(st.sampled_from(_CHOICE_DATES), max_size=2))
    off_days = draw(st.sets(st.sampled_from(_CHOICE_DATES), max_size=2))
    base_peak, base_off = _peak(), _off_peak()
    peak = _peak(
        *(_draw_exception(draw, base_peak.ranges_on(d), d) for d in sorted(peak_days))
    )
    off = _off_peak(
        *(_draw_exception(draw, base_off.ranges_on(d), d) for d in sorted(off_days))
    )
    return peak, off


@given(case=_choice_case())
@settings(max_examples=_CHOICE_EXAMPLES, deadline=None)
def prop_choice_refuses_exactly_the_exception_overlaps(case):
    peak, off = case
    dates = sorted(set(peak.exception_dates) | set(off.exception_dates))
    doubled = False
    uncovered = False
    for day in dates:
        for minute in range(MINUTES_PER_DAY):
            wall = datetime.combine(day, _time_of(minute))
            hits = peak.contains_local(wall) + off.contains_local(wall)
            doubled = doubled or hits > 1
            uncovered = uncovered or hits == 0
    try:
        cards = _cards(peak, off)
    except ValueError as exc:
        assert doubled, str(exc)
        assert "an exception date" in str(exc)
        return
    assert not doubled
    assert cards.covers_week == (not uncovered)


def run_tests() -> bool:
    print("\n-- Weekly window exceptions --\n")
    test_holiday()
    test_extra_and_replace()
    test_choice_overlap()
    test_dst_days()
    test_refusals()
    run_property(prop_exceptions_next_change_is_the_next_flip)
    run_property(prop_choice_refuses_exactly_the_exception_overlaps)
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
