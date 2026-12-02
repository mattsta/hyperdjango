"""Civil time (``hyperdjango.civil``) and the bounds of weekly windows.

Proves:
1. One owner: ``utc_instant``, zone lookup, ``Weekday`` and the minute-of-week
   formula live in ``hyperdjango.civil``; metering, accrual, windows, formats
   and the TIME_ZONE validator use them (the same objects), and no calendar
   module imports another's private names.
2. ``zone_info`` returns one pinned object per name and refuses an unknown
   name (ValueError) and a non-str (TypeError); ``utc_instant`` refuses a naive
   datetime (ValueError), a ``date`` (TypeError) and an instant outside the
   calendar (CalendarRangeError).
3. ``next_offset_change`` equals an hourly offset probe, bisected, on random
   spans in zones with DST, half-hour DST, a midnight transition, a 24-hour
   jump, Ramadan suspensions and no transitions at all; a span over
   ``OFFSET_SEARCH_MAX`` is refused. ``ZoneClock.wall`` and
   ``ZoneClock.instant`` equal ``astimezone`` — ``instant`` in both folds
   (PEP 495), at random walls and at every transition of sampled years —
   except where ``astimezone``'s own reading names another instant: a rule
   footer whose year opens before the UTC year (Casablanca and El Aaiun from
   2087), where the clock, ``local_reading`` and ``formats.localtime`` read
   the wall whose offset names the instant. ``ZoneClock.at_or_after`` names
   the boundary a wall time is: the first reading at or past it — a skipped
   time is the jump, a repeated one its first reading — and it is exactly
   where a weekly window span starting at that wall time opens. Instants are drawn at random and
   within two days of month and year edges up to 2400.
4. ``WeeklyWindow.next_change`` for a pop-up opening decades ahead is the
   instant its wall clock first reads the opening, and reaching it reads a
   handful of monthly transition tables — not one per month in between (the
   hourly probe walked all of them). Hypothesis over zones and distances.
5. Hostile sizes are refused by name at construction, one past each bound, and
   accepted at the bound: spans, exceptions, spans per exception, windows and
   exception dates per choice. Instants whose wall clock leaves years 1..9999
   are CalendarRangeError, never OverflowError.

Measured peak RSS: ~110 MB.

# hyper-test: unit
"""

import ast
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango import accrual, civil, conf, formats, metering, windows
from hyperdjango.civil import (
    MINUTES_PER_DAY,
    OFFSET_SEARCH_MAX,
    ONE_MICROSECOND,
    CalendarRangeError,
    Weekday,
    next_offset_change,
    transition_table_count,
    utc_instant,
    wall_minute_of_week,
    zone_clock,
    zone_info,
)
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main, run_property
from hyperdjango.testkit.zonedata import pin_zone_directory
from hyperdjango.windows import (
    CHOICE_MAX_WINDOWS,
    EXCEPTION_MAX_SPANS,
    WINDOW_MAX_EXCEPTIONS,
    WINDOW_MAX_SPANS,
    DaySpan,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowException,
)

#: The edition whose Moroccan rule footer this file exercises -- permanent DST
#: whose year opens before the UTC year -- which IANA dropped in 2026c. Read
#: from fixture files, not the host's zone directory, so the answer is the same
#: on every host (testkit.zonedata).
pin_zone_directory(Path(__file__).resolve().parent / "fixtures" / "tzdata-2026b")

_EXAMPLES = 60
_ROOT = Path(__file__).resolve().parent.parent
_WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
# DST, half-hour DST, a transition at local midnight, a 24-hour jump (2011),
# a DST suspended for Ramadan, and zones that do not change.
_ZONES = (
    "America/New_York",
    "Europe/London",
    "Australia/Lord_Howe",
    "America/Santiago",
    "Pacific/Apia",
    "Africa/Casablanca",
    "Asia/Tokyo",
    "UTC",
)
# The clock's readings in both folds, over the zones above and the shapes of
# backward/forward change they lack: a negative DST (Dublin), a two-hour DST
# (Troll), a half-hour offset with a double DST in 1988 (St John's), and a
# permanent-DST footer whose year opens before the UTC year (El Aaiun, as
# Casablanca from 2088).
_CLOCK_ZONES = (
    *_ZONES,
    "Europe/Dublin",
    "Antarctica/Troll",
    "America/St_Johns",
    "Africa/El_Aaiun",
)


def _refusal(
    fn: Callable[[], object], needle: str, kind: type[Exception]
) -> tuple[bool, str]:
    try:
        fn()
    except (TypeError, ValueError, OverflowError) as exc:
        return type(exc) is kind and needle in str(exc), repr(exc)
    return False, "not refused"


def _probe_reference(
    zone: ZoneInfo, start: datetime, stop: datetime
) -> datetime | None:
    """The first offset change in (start, stop] by an hourly probe, bisected —
    the search next_offset_change replaced, kept here as its reference."""

    def offset(at: datetime) -> timedelta | None:
        return at.astimezone(zone).utcoffset()

    held = offset(start)
    probe = start
    while probe < stop:
        step = min(probe + timedelta(hours=1), stop)
        if offset(step) != held:
            low, high = probe, step
            while high - low > ONE_MICROSECOND:
                middle = low + (high - low) // 2
                if offset(middle) == held:
                    low = middle
                else:
                    high = middle
            return high
        probe = step
    return None


# ---------------------------------------------------------------------------
# 1. One owner
# ---------------------------------------------------------------------------


def test_one_owner() -> None:
    check(
        "owner.metering's utc_instant is civil's",
        metering.utc_instant is civil.utc_instant,
    )
    check(
        "owner.Weekday is civil's everywhere",
        accrual.Weekday is civil.Weekday and windows.Weekday is civil.Weekday,
    )
    check(
        "owner.windows' minute constants are civil's",
        windows.MINUTES_PER_DAY is civil.MINUTES_PER_DAY
        and windows.MINUTES_PER_WEEK is civil.MINUTES_PER_WEEK,
    )
    check(
        "owner.formats reads the pinned zone",
        formats.localtime(datetime(2026, 7, 1, tzinfo=UTC), "Europe/Paris").tzinfo
        is zone_info("Europe/Paris"),
    )
    conf._validate_time_zone("Australia/Perth")
    check(
        "owner.the TIME_ZONE validator resolves through civil",
        is_immortal(zone_info("Australia/Perth")),
    )
    ok, message = _refusal(
        lambda: conf._validate_time_zone("Mars/Base"), "Mars/Base", ValueError
    )
    check("owner.the TIME_ZONE validator refuses an unknown zone", ok, message)
    calendar_modules = ("accrual", "windows", "civil", "metering")
    for name in ("accrual", "windows", "formats", "conf", "metering", "billing"):
        tree = ast.parse((_ROOT / "hyperdjango" / f"{name}.py").read_text())
        private = [
            f"{node.module}.{alias.name}"
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module in {f"hyperdjango.{m}" for m in calendar_modules}
            for alias in node.names
            if alias.name.startswith("_")
        ]
        check(
            f"owner.{name}.py imports no calendar module's private names",
            not private,
            repr(private),
        )
    for name in ("accrual", "windows", "formats"):
        source = (_ROOT / "hyperdjango" / f"{name}.py").read_text()
        check(
            f"owner.{name}.py never builds a ZoneInfo itself",
            "ZoneInfo(" not in source,
        )


@given(
    at=st.datetimes(
        min_value=datetime(1900, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.sampled_from([ZoneInfo(z) for z in _ZONES]),
    )
)
@settings(max_examples=200)
def prop_minute_of_week_is_the_isodow_formula(at: datetime) -> None:
    # The SQL form stated in the docs: (ISODOW - 1) * 1440 + HOUR * 60 + MINUTE.
    isodow = at.isoweekday()
    assert wall_minute_of_week(at) == (isodow - 1) * 1440 + at.hour * 60 + at.minute
    assert 0 <= wall_minute_of_week(at) < 7 * MINUTES_PER_DAY


# ---------------------------------------------------------------------------
# 2. Zones and instants
# ---------------------------------------------------------------------------


def test_zones_and_instants() -> None:
    first = zone_info("America/Denver")
    check("zones.one object per name", zone_info("America/Denver") is first)
    check("zones.the object is pinned", is_immortal(first))
    cases = [
        (
            "unknown zone",
            lambda: zone_info("Mars/Olympus_Mons"),
            "unknown time zone",
            ValueError,
        ),
        ("empty name", lambda: zone_info(""), "unknown time zone", ValueError),
        ("a directory", lambda: zone_info("America"), "unknown time zone", ValueError),
        (
            "a relative path",
            lambda: zone_info("../etc/passwd"),
            "unknown time zone",
            ValueError,
        ),
        ("a non-str name", lambda: zone_info(5), "named by a str", TypeError),  # type: ignore[arg-type]
        (
            "a naive instant",
            lambda: utc_instant(datetime(2026, 1, 1), "at"),
            "timezone-aware",
            ValueError,
        ),
        (
            "a date",
            lambda: utc_instant(date(2026, 1, 1), "at"),  # type: ignore[arg-type]
            "timezone-aware datetime",
            TypeError,
        ),
        (
            "year 1 east of UTC",
            lambda: utc_instant(
                datetime(1, 1, 1, 3, tzinfo=ZoneInfo("Asia/Tokyo")), "at"
            ),
            "representable calendar",
            CalendarRangeError,
        ),
        (
            "an offset search longer than a year",
            lambda: next_offset_change(
                zone_info("UTC"),
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 1, tzinfo=UTC) + OFFSET_SEARCH_MAX + ONE_MICROSECOND,
            ),
            "OFFSET_SEARCH_MAX",
            ValueError,
        ),
    ]
    for name, fn, needle, kind in cases:
        ok, message = _refusal(fn, needle, kind)
        check(f"zones.refuses {name}", ok, message)


# ---------------------------------------------------------------------------
# 3. Offset transitions
# ---------------------------------------------------------------------------


@given(
    zone=st.sampled_from(_ZONES),
    start=st.datetimes(
        min_value=datetime(1900, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.just(UTC),
    ),
    days=st.integers(min_value=0, max_value=60),
)
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_transitions_match_the_hourly_probe(
    zone: str, start: datetime, days: int
) -> None:
    tz = zone_info(zone)
    stop = start + timedelta(days=days, hours=7)
    assert next_offset_change(tz, start, stop) == _probe_reference(tz, start, stop)


def _reading_naming(t: datetime, zone: ZoneInfo) -> tuple[datetime, timedelta]:
    """The zone's wall clock at UTC instant ``t`` and its offset, from the
    zone's wall-to-offset map alone (``utcoffset`` of a wall, which reads the
    wall's own year) and never from ``fromutc``: the one wall ``t + o`` whose
    offset, in either fold, is ``o``. The offsets tried are every offset the
    zone states for a wall within 26 hours of ``t``.

    A wall inside a gap — the hour a forward jump skips, where ``fold=0``
    states the offset before the jump and ``fold=1`` the larger one after
    (PEP 495) — is the reading of no instant, yet each of its folds states an
    offset that names one: New York's skipped 02:30 at ``fold=1`` (-04:00)
    names 06:30Z, whose reading is 01:30-05:00. So when two walls name ``t``
    the one in a gap is dropped. The same rule settles the footer year edge:
    zoneinfo reads Casablanca's ``XXX-2<+01>-1,0/0,J365/23`` for each wall's
    own year, so it sees each Dec 31 23:00-24:00 as a gap (+01 ends at 22:00Z
    and the next year's +01, opening at that same instant, is not
    consulted); 21:59Z is then named by 22:59+01:00 — the footer's +01 still
    in force until 22:00Z — and by the gap wall 23:59 at fold=1, +02:00. A
    gap wall is kept only when nothing else names ``t``: from 22:00Z that
    fictitious gap's ``fold=0`` walls are the +01 readings the footer
    defines, and the only walls naming those instants."""
    naive = t.replace(tzinfo=None)
    tried: set[timedelta] = set()
    for hours in range(-26, 27):
        for fold in (0, 1):
            stated = (
                (naive + timedelta(hours=hours))
                .replace(tzinfo=zone, fold=fold)
                .utcoffset()
            )
            if stated is not None:
                tried.add(stated)
    found: set[tuple[datetime, timedelta]] = set()
    in_gap: set[tuple[datetime, timedelta]] = set()
    for offset in tried:
        wall = naive + offset
        stated = [wall.replace(tzinfo=zone, fold=fold).utcoffset() for fold in (0, 1)]
        if offset in stated:
            found.add((wall, offset))
            before, after = stated
            if before is not None and after is not None and after > before:
                in_gap.add((wall, offset))
    if len(found) > 1:
        found -= in_gap
    assert len(found) == 1, (zone.key, t, sorted(found))
    return found.pop()


def _month_edge(year: int, month: int, minutes: int) -> datetime:
    return datetime(year, month, 1, tzinfo=UTC) + timedelta(minutes=minutes)


# Instants within two days of a month's first instant — where one month
# table ends and the next begins, and at a year's edge where a zone's rule
# footer takes over from its listed transitions (Casablanca's last listed
# transition is 2087; most zones' footers govern from 2037). Years past 2100
# reach the footers alone.
_MONTH_EDGES = st.builds(
    _month_edge,
    st.integers(min_value=1900, max_value=2400),
    st.integers(min_value=1, max_value=12),
    st.integers(min_value=-2 * MINUTES_PER_DAY, max_value=2 * MINUTES_PER_DAY),
)


@given(
    zone=st.sampled_from(_CLOCK_ZONES),
    t=st.one_of(
        st.datetimes(
            min_value=datetime(1900, 1, 1),
            max_value=datetime(2100, 1, 1),
            timezones=st.just(UTC),
        ),
        _MONTH_EDGES,
    ),
)
@settings(max_examples=300, deadline=None)
def prop_clock_wall_is_astimezone(zone: str, t: datetime) -> None:
    """The clock reads the wall whose offset names ``t`` — ``astimezone``'s
    reading wherever that reading names ``t`` (everywhere but the rule-footer
    year edge ``test_clock_footer_year_edge`` pins), and ``local_reading``
    reads the same."""
    tz = ZoneInfo(zone)
    wall, offset = _reading_naming(t, tz)
    clock = zone_clock(zone)
    assert clock.wall(t) == wall, (clock.wall(t), wall)
    assert clock.offset_at(t) == offset
    assert civil.local_reading(t, tz).replace(tzinfo=None) == wall
    assert civil.local_reading(t, tz).utcoffset() == offset
    read = t.astimezone(tz)
    if read.replace(tzinfo=None) - read.utcoffset() == t.replace(tzinfo=None):
        assert clock.wall(t) == read.replace(tzinfo=None)


def test_clock_footer_year_edge() -> None:
    """Casablanca and El Aaiun keep +01 all year after 2087 (their footer
    ``XXX-2<+01>-1,0/0,J365/23`` is tzdata's permanent DST). zoneinfo's
    ``fromutc`` reads the footer for the UTC year only, and each year's +01
    opens at Dec 31 22:00Z, so ``astimezone`` read 22:00Z as Jan 1 00:00+01:00
    — a wall naming 23:00Z. The clock and ``local_reading`` read 23:00 on the
    31st, and the minute of the week is that Wednesday's."""
    for key in ("Africa/Casablanca", "Africa/El_Aaiun"):
        tz = ZoneInfo(key)
        clock = zone_clock(key)
        for year in (2087, 2088, 2399):
            t = datetime(year, 12, 31, 22, 0, tzinfo=UTC)
            wall = datetime(year, 12, 31, 23, 0)
            local = civil.local_reading(t, tz)
            check(
                f"footer.{key} {year}-12-31 22:00Z reads 23:00 on the 31st",
                clock.wall(t) == wall
                and local.replace(tzinfo=None) == wall
                and local.utcoffset() == timedelta(hours=1)
                and clock.instant(wall) == t,
                f"clock {clock.wall(t)!r} local {local!r}",
            )
            check(
                f"footer.{key} {year}-12-31 23:00 at fold=1 is the same instant "
                "(zoneinfo reads it at +02:00, an offset the zone never has)",
                clock.instant(wall.replace(fold=1)) == t,
                repr(clock.instant(wall.replace(fold=1))),
            )
            check(
                f"footer.{key} {year}: the minute of the week is the 31st's 23:00",
                civil.minute_of_week(t, key)
                == wall.weekday() * MINUTES_PER_DAY + 23 * 60,
                repr(civil.minute_of_week(t, key)),
            )
            check(
                f"footer.{key} {year}: formats.localtime reads the same",
                formats.localtime(t, key) == local
                and formats.make_naive(t, key) == wall,
                repr(formats.localtime(t, key)),
            )
        check(
            f"footer.{key}: no offset change across the year edge",
            clock.next_change(
                datetime(2087, 12, 1, tzinfo=UTC), datetime(2088, 2, 1, tzinfo=UTC)
            )
            is None,
        )


def test_clock_before_footer_year_edge() -> None:
    """The minute before that edge. Casablanca's footer puts +01 in force
    until Dec 31 23:00 on the +01 clock (``J365/23``), which is 22:00Z, so
    21:59Z reads 22:59+01:00 — the reading the property first failed on
    (2087-12-31T21:59Z), where zoneinfo's wall map also lets the gap wall
    23:59 at ``fold=1`` (+02:00) name the instant. The clock,
    ``local_reading`` and the oracle all read 22:59. And the oracle's rule on a
    true gap: New York skipped 02:00-03:00 on 2015-03-08 (07:00Z), and 06:30Z
    reads 01:30-05:00, not the skipped 02:30 at -04:00 that also names it."""
    for key in ("Africa/Casablanca", "Africa/El_Aaiun"):
        tz = ZoneInfo(key)
        clock = zone_clock(key)
        for year in (2087, 2088, 2399):
            t = datetime(year, 12, 31, 21, 59, tzinfo=UTC)
            wall = datetime(year, 12, 31, 22, 59)
            local = civil.local_reading(t, tz)
            check(
                f"footer.{key} {year}-12-31 21:59Z reads 22:59+01:00",
                clock.wall(t) == wall
                and clock.offset_at(t) == timedelta(hours=1)
                and local.replace(tzinfo=None) == wall
                and local.utcoffset() == timedelta(hours=1)
                and clock.instant(wall) == t,
                f"clock {clock.wall(t)!r} local {local!r}",
            )
            check(
                f"footer.{key} {year}-12-31 21:59Z: the oracle names 22:59+01:00, "
                "not the gap wall 23:59+02:00",
                _reading_naming(t, tz) == (wall, timedelta(hours=1)),
                repr(_reading_naming(t, tz)),
            )
    new_york = ZoneInfo("America/New_York")
    t = datetime(2015, 3, 8, 6, 30, tzinfo=UTC)
    check(
        "gap.New_York 2015-03-08 06:30Z: the oracle names 01:30-05:00, "
        "not the skipped 02:30-04:00",
        _reading_naming(t, new_york)
        == (datetime(2015, 3, 8, 1, 30), timedelta(hours=-5)),
        repr(_reading_naming(t, new_york)),
    )


@given(
    zone=st.sampled_from(_CLOCK_ZONES),
    wall=st.datetimes(min_value=datetime(1900, 1, 3), max_value=datetime(2100, 1, 1)),
    fold=st.sampled_from((0, 1)),
)
@settings(max_examples=300, deadline=None)
def prop_clock_instant_is_astimezone(zone: str, wall: datetime, fold: int) -> None:
    """``instant`` reads the wall clock's fold as PEP 495 does: of the instants
    whose reading IS this wall (``_reading_naming``), the first at ``fold=0``
    and the last at ``fold=1``; a wall no instant reads (a gap) is
    ``astimezone``'s answer -- before the jump at ``fold=0``, after it at
    ``fold=1``. That is ``astimezone`` everywhere but the rule-footer year
    edge, where zoneinfo invents a gap (``test_clock_footer_year_edge``):
    Casablanca's 2087-12-31 23:00 at ``fold=1`` came back at +02:00, an
    offset the zone never has, though 22:00Z reads that wall."""
    tz = ZoneInfo(zone)
    wall = wall.replace(fold=fold)
    readings = _readings_of(wall.replace(fold=0), tz)
    if readings:
        expected = readings[0] if fold == 0 else readings[-1]
    else:
        expected = wall.replace(tzinfo=tz).astimezone(UTC)
    assert zone_clock(zone).instant(wall) == expected, (zone, wall, expected)


def _readings_of(wall: datetime, zone: ZoneInfo) -> list[datetime]:
    """Every UTC instant whose reading (``_reading_naming``) is ``wall``,
    earliest first; the offsets tried are every offset the zone states for a
    wall within 26 hours of it."""
    tried: set[timedelta] = set()
    for hours in range(-26, 27):
        for fold in (0, 1):
            stated = (
                (wall + timedelta(hours=hours))
                .replace(tzinfo=zone, fold=fold)
                .utcoffset()
            )
            if stated is not None:
                tried.add(stated)
    found: list[datetime] = []
    for offset in tried:
        t = (wall - offset).replace(tzinfo=UTC)
        if _reading_naming(t, zone) == (wall, offset):
            found.append(t)
    return sorted(found)


def test_clock_instant_reads_the_fold() -> None:
    """Santiago fell back at 1986-03-09 03:00Z: 23:00 on the 8th read twice.
    ``fold=1`` names the second reading, and a clock that dropped the fold
    answered the first (the case the property first found). The same rule in
    a gap: New York's skipped 02:30 reads at the offset after the jump."""
    santiago = zone_clock("America/Santiago")
    first = datetime(1986, 3, 8, 23, 0)
    check(
        "fold.Santiago 1986-03-08 23:00 fold=0 is the first reading",
        santiago.instant(first) == datetime(1986, 3, 9, 2, tzinfo=UTC),
        repr(santiago.instant(first)),
    )
    second = first.replace(fold=1)
    check(
        "fold.Santiago 1986-03-08 23:00 fold=1 is the second reading",
        santiago.instant(second) == datetime(1986, 3, 9, 3, tzinfo=UTC)
        and santiago.instant(second)
        == second.replace(tzinfo=ZoneInfo("America/Santiago")).astimezone(UTC),
        repr(santiago.instant(second)),
    )
    new_york = zone_clock("America/New_York")
    skipped = datetime(2026, 3, 8, 2, 30)
    check(
        "fold.a skipped wall reads before the jump at fold=0, after at fold=1",
        new_york.instant(skipped) == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)
        and new_york.instant(skipped.replace(fold=1))
        == datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
    )


@given(
    zone=st.sampled_from(_CLOCK_ZONES),
    wall=st.datetimes(min_value=datetime(1900, 1, 3), max_value=datetime(2100, 1, 1)),
    fold=st.sampled_from((0, 1)),
)
@settings(max_examples=300, deadline=None)
def prop_at_or_after_is_the_first_reading_at_or_past(
    zone: str, wall: datetime, fold: int
) -> None:
    """``at_or_after(wall)`` reads ``wall`` or later, and the instant one
    microsecond before it reads earlier — whatever the fold says."""
    clock = zone_clock(zone)
    t = clock.at_or_after(wall.replace(fold=fold))
    assert clock.wall(t) >= wall > clock.wall(t - ONE_MICROSECOND), (zone, wall, t)


@given(
    zone=st.sampled_from(_ZONES),
    day=st.dates(min_value=date(2015, 1, 1), max_value=date(2040, 12, 31)),
    minute=st.integers(min_value=0, max_value=MINUTES_PER_DAY - 1),
)
@settings(max_examples=300, deadline=None)
def prop_at_or_after_is_a_window_edge(zone: str, day: date, minute: int) -> None:
    """A weekly window span starting at a wall time opens exactly at the
    boundary ``at_or_after`` names for it — on ordinary days, on the day a
    jump forward skips it, and on the day a fall back repeats it."""
    start = time(minute // 60, minute % 60)
    end_minute = (minute + 180) % MINUTES_PER_DAY
    window = WeeklyWindow(
        "edge",
        zone,
        WeeklySpan.every(
            (Weekday(day.weekday()),), start, time(end_minute // 60, end_minute % 60)
        ),
    )
    t = zone_clock(zone).at_or_after(datetime.combine(day, start))
    assert window.contains(t) and not window.contains(t - ONE_MICROSECOND), (
        zone,
        day,
        start,
        t,
    )


def test_at_or_after_examples() -> None:
    """The cases R1 decides, as instants: New York's 2027 spring-forward
    02:30 is the jump (07:00Z, which reads 03:00 EDT) where ``instant`` reads
    it at the offset before (07:30Z, 03:30 EDT); its fall-back 01:30 is the
    first reading (05:30Z, EDT) in either fold; an ordinary 09:00 is the
    one instant reading it."""
    ny = zone_clock("America/New_York")
    skipped = datetime(2027, 3, 14, 2, 30)
    check(
        "at_or_after.a skipped wall time is the jump that skips it",
        ny.at_or_after(skipped) == datetime(2027, 3, 14, 7, tzinfo=UTC)
        and ny.instant(skipped) == datetime(2027, 3, 14, 7, 30, tzinfo=UTC),
        repr(ny.at_or_after(skipped)),
    )
    repeated = datetime(2027, 11, 7, 1, 30)
    first = datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
    check(
        "at_or_after.a repeated wall time is its first reading, in either fold",
        ny.at_or_after(repeated) == first
        and ny.at_or_after(repeated.replace(fold=1)) == first,
        repr(ny.at_or_after(repeated.replace(fold=1))),
    )
    check(
        "at_or_after.an ordinary wall time is the instant reading it",
        ny.at_or_after(datetime(2027, 7, 5, 9, 0))
        == datetime(2027, 7, 5, 13, tzinfo=UTC),
    )


def test_at_or_after_at_every_transition() -> None:
    """At every offset change of 1986, 1988, 2011-2012 and 2026 in each zone:
    every minute a jump forward skips (up to the first 60) is that jump, and
    every minute a fall back repeats is its first reading — including Apia's
    skipped day, Lord Howe's half hour and Santiago's midnight."""
    mismatches: list[str] = []
    for zone in _CLOCK_ZONES:
        clock = zone_clock(zone)
        for year in (1986, 1988, 2011, 2012, 2026):
            cursor = datetime(year, 1, 1, tzinfo=UTC)
            stop = datetime(year + 1, 1, 1, tzinfo=UTC)
            while (change := clock.next_change(cursor, stop)) is not None:
                before = clock.offset_at(change - ONE_MICROSECOND)
                after = clock.offset_at(change)
                lower = (change + min(before, after)).replace(tzinfo=None)
                minutes = min(abs(after - before) // timedelta(minutes=1), 60)
                for k in range(minutes):
                    wall = lower + timedelta(minutes=k)
                    expected = (
                        change
                        if after > before
                        else clock.instant(wall.replace(fold=0))
                    )
                    if clock.at_or_after(wall) != expected:
                        mismatches.append(f"{zone} {wall} -> {clock.at_or_after(wall)}")
                cursor = change
    check(
        "at_or_after.every skipped minute is the jump, every repeated minute its "
        "first reading",
        not mismatches,
        repr(mismatches[:5]),
    )


def test_clock_at_every_transition() -> None:
    """Both directions, exactly at and one microsecond either side of every
    offset change of 1986, 1988, 2011-2012 and 2026 in each zone, each wall
    reading in both folds — the instants a random draw almost never lands on,
    including Apia's skipped day, Santiago's midnight changes and St John's
    double DST."""
    mismatches: list[str] = []
    for zone in _CLOCK_ZONES:
        tz = ZoneInfo(zone)
        clock = zone_clock(zone)
        for year in (1986, 1988, 2011, 2012, 2026):
            cursor = datetime(year, 1, 1, tzinfo=UTC)
            stop = datetime(year + 1, 1, 1, tzinfo=UTC)
            while (change := clock.next_change(cursor, stop)) is not None:
                for t in (change - ONE_MICROSECOND, change, change + ONE_MICROSECOND):
                    if clock.wall(t) != t.astimezone(tz).replace(tzinfo=None):
                        mismatches.append(f"wall {zone} {t}")
                    for reading in (
                        t.astimezone(tz).replace(tzinfo=None),
                        (t + clock.offset_at(change - ONE_MICROSECOND)).replace(
                            tzinfo=None
                        ),
                    ):
                        for fold in (0, 1):
                            wall = reading.replace(fold=fold)
                            if clock.instant(wall) != wall.replace(
                                tzinfo=tz
                            ).astimezone(UTC):
                                mismatches.append(f"instant {zone} {wall} fold={fold}")
                cursor = change
    check(
        "clock.wall and clock.instant agree with astimezone at every transition",
        not mismatches,
        repr(mismatches[:5]),
    )
    apia = zone_clock("Pacific/Apia")
    skipped = datetime(2011, 12, 30, 12)
    check(
        "clock.a wall clock inside Apia's skipped day reads at the offset before",
        apia.instant(skipped)
        == skipped.replace(tzinfo=ZoneInfo("Pacific/Apia")).astimezone(UTC),
    )


def test_transition_examples() -> None:
    ny = zone_info("America/New_York")
    check(
        "transitions.New York springs forward at 2026-03-08 07:00Z",
        next_offset_change(
            ny, datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
        )
        == datetime(2026, 3, 8, 7, tzinfo=UTC),
    )
    check(
        "transitions.a transition exactly at the start is not after it",
        next_offset_change(
            ny, datetime(2026, 3, 8, 7, tzinfo=UTC), datetime(2026, 3, 9, tzinfo=UTC)
        )
        is None,
    )
    check(
        "transitions.a transition exactly at the stop is inside (start, stop]",
        next_offset_change(
            ny, datetime(2026, 3, 8, tzinfo=UTC), datetime(2026, 3, 8, 7, tzinfo=UTC)
        )
        == datetime(2026, 3, 8, 7, tzinfo=UTC),
    )
    check(
        "transitions.UTC never changes",
        next_offset_change(
            zone_info("UTC"),
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2027, 1, 1, tzinfo=UTC),
        )
        is None,
    )
    check(
        "transitions.the last month of the calendar is searchable",
        next_offset_change(
            ny, datetime(9999, 12, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC)
        )
        is None,
    )


# ---------------------------------------------------------------------------
# 4. next_change far ahead
# ---------------------------------------------------------------------------


def _popup(zone: str, day: date) -> WeeklyWindow:
    return WeeklyWindow(
        "popup",
        zone,
        (),
        exceptions=(WindowException.replace(day, DaySpan(time(12), time(13))),),
    )


def test_next_change_far_ahead() -> None:
    # A zone no other check in this file reads, so the tables it builds are
    # this search's alone.
    zone = "America/Boise"
    day = date(2076, 7, 4)
    window = _popup(zone, day)
    before = transition_table_count()
    change = window.next_change(datetime(2026, 1, 1, tzinfo=UTC))
    built = transition_table_count() - before
    check(
        "far.the pop-up opens when its wall clock first reads 12:00 on the date",
        change == datetime(2076, 7, 4, 18, tzinfo=UTC),
        repr(change),
    )
    check(
        "far.fifty years ahead reads a handful of monthly tables, not six hundred",
        0 < built <= 6,
        f"built {built}",
    )
    check(
        "far.and it closes an hour later",
        window.next_change(change) == datetime(2076, 7, 4, 19, tzinfo=UTC),
    )
    check(
        "far.after it, nothing changes again",
        window.next_change(datetime(2076, 7, 4, 19, tzinfo=UTC)) is None,
    )
    utc_popup = _popup("UTC", day)
    check(
        "far.in UTC too",
        utc_popup.next_change(datetime(2026, 1, 1, tzinfo=UTC))
        == datetime(2076, 7, 4, 12, tzinfo=UTC),
    )


@given(
    zone=st.sampled_from(_ZONES),
    # Apia skipped 2011-12-30 whole: that date has no noon to open at.
    day=st.dates(min_value=date(1950, 1, 1), max_value=date(2150, 12, 31)).filter(
        lambda d: d != date(2011, 12, 30)
    ),
    lead_days=st.integers(min_value=0, max_value=80 * 366),
    lead_seconds=st.integers(min_value=0, max_value=86_399),
)
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_popup_next_change_is_its_opening(
    zone: str, day: date, lead_days: int, lead_seconds: int
) -> None:
    tz = ZoneInfo(zone)
    opening = datetime.combine(day, time(12), tzinfo=tz).astimezone(UTC)
    # Start at least three days before, so the start reads no wall clock on
    # the exception date itself.
    at = opening - timedelta(days=3 + lead_days, seconds=lead_seconds)
    assert _popup(zone, day).next_change(at) == opening


# ---------------------------------------------------------------------------
# 5. Hostile sizes and the calendar's ends
# ---------------------------------------------------------------------------


def _minute_spans(count: int) -> tuple[WeeklySpan, ...]:
    """``count`` disjoint one-minute spans, one every ten minutes."""
    spans: list[WeeklySpan] = []
    for index in range(count):
        minute = index * 10
        day, rest = divmod(minute, MINUTES_PER_DAY)
        start = time(rest // 60, rest % 60)
        end = time(rest // 60, rest % 60 + 1)
        spans.append(WeeklySpan(Weekday(day), start, Weekday(day), end))
    return tuple(spans)


def _closed_dates(count: int, first: date) -> tuple[WindowException, ...]:
    return tuple(
        WindowException.closed(first + timedelta(days=i)) for i in range(count)
    )


def test_hostile_sizes() -> None:
    weekly = WeeklySpan.every(_WEEKDAYS, time(9), time(17))
    check(
        "bounds.WINDOW_MAX_SPANS spans are accepted",
        len(WeeklyWindow("w", "UTC", _minute_spans(WINDOW_MAX_SPANS)).spans)
        == WINDOW_MAX_SPANS,
    )
    check(
        "bounds.WINDOW_MAX_EXCEPTIONS exceptions are accepted",
        len(
            WeeklyWindow(
                "w",
                "UTC",
                weekly,
                _closed_dates(WINDOW_MAX_EXCEPTIONS, date(2026, 1, 1)),
            ).exceptions
        )
        == WINDOW_MAX_EXCEPTIONS,
    )
    every_quarter = tuple(
        DaySpan(time(m // 60, m % 60), time(m // 60, m % 60 + 1))
        for m in range(0, MINUTES_PER_DAY, 15)
    )
    check(
        "bounds.EXCEPTION_MAX_SPANS spans on a date are accepted",
        len(WindowException.replace(date(2026, 1, 1), *every_quarter).spans)
        == EXCEPTION_MAX_SPANS,
    )
    cases = [
        (
            "one weekly span past WINDOW_MAX_SPANS",
            lambda: WeeklyWindow("w", "UTC", _minute_spans(WINDOW_MAX_SPANS + 1)),
            "WINDOW_MAX_SPANS",
        ),
        (
            "one exception past WINDOW_MAX_EXCEPTIONS",
            lambda: WeeklyWindow(
                "w",
                "UTC",
                weekly,
                _closed_dates(WINDOW_MAX_EXCEPTIONS + 1, date(2026, 1, 1)),
            ),
            "WINDOW_MAX_EXCEPTIONS",
        ),
        (
            "twenty thousand closed dates",
            lambda: WeeklyWindow(
                "w", "UTC", weekly, _closed_dates(20_000, date(2026, 1, 1))
            ),
            "WINDOW_MAX_EXCEPTIONS",
        ),
        (
            "one span past EXCEPTION_MAX_SPANS",
            lambda: WindowException.replace(
                date(2026, 1, 1), *every_quarter, DaySpan(time(23, 50), time(0))
            ),
            "EXCEPTION_MAX_SPANS",
        ),
        (
            "one window past CHOICE_MAX_WINDOWS",
            lambda: WindowedChoice(
                tuple(
                    WindowChoice(WeeklyWindow(f"w{i}", "UTC", (span,)), i)
                    for i, span in enumerate(_minute_spans(CHOICE_MAX_WINDOWS + 1))
                )
            ),
            "CHOICE_MAX_WINDOWS",
        ),
        (
            "exception dates past CHOICE_MAX_EXCEPTION_DATES",
            lambda: WindowedChoice(
                (
                    WindowChoice(
                        WeeklyWindow(
                            "a",
                            "UTC",
                            weekly,
                            _closed_dates(WINDOW_MAX_EXCEPTIONS, date(2026, 1, 1)),
                        ),
                        "a",
                    ),
                    WindowChoice(
                        WeeklyWindow(
                            "b",
                            "UTC",
                            WeeklySpan.every(_WEEKDAYS, time(17), time(18)),
                            _closed_dates(WINDOW_MAX_EXCEPTIONS, date(2030, 1, 1)),
                        ),
                        "b",
                    ),
                )
            ),
            "CHOICE_MAX_EXCEPTION_DATES",
        ),
        (
            "two windows with one name",
            lambda: WindowedChoice(
                (
                    WindowChoice(WeeklyWindow("same", "UTC", weekly), 1),
                    WindowChoice(
                        WeeklyWindow(
                            "same",
                            "UTC",
                            WeeklySpan.every(_WEEKDAYS, time(18), time(19)),
                        ),
                        2,
                    ),
                )
            ),
            "two windows are named 'same'",
        ),
    ]
    for name, fn, needle in cases:
        ok, message = _refusal(fn, needle, ValueError)
        check(f"bounds.refuses {name}", ok, message)
    choice_type = _refusal(
        lambda: WindowedChoice(("not a choice",)),  # type: ignore[arg-type]
        "must be WindowChoice",
        TypeError,
    )
    check("bounds.refuses a choice that is not a WindowChoice", *choice_type)


def test_calendar_ends() -> None:
    ny = WeeklyWindow(
        "ny", "America/New_York", WeeklySpan.every(_WEEKDAYS, time(9), time(17))
    )
    tokyo = WeeklyWindow(
        "tokyo", "Asia/Tokyo", WeeklySpan.every(_WEEKDAYS, time(9), time(17))
    )
    cases = [
        (
            "contains at year 1 west of UTC",
            lambda: ny.contains(datetime(1, 1, 1, tzinfo=UTC)),
        ),
        (
            "pick at year 1 west of UTC",
            lambda: WindowedChoice((WindowChoice(ny, "x"),)).pick(
                datetime(1, 1, 1, tzinfo=UTC)
            ),
        ),
        (
            "next_change past year 9999 east of UTC",
            lambda: tokyo.next_change(datetime(9999, 12, 31, 14, 59, tzinfo=UTC)),
        ),
        (
            "minute_of_week past year 9999 east of UTC",
            lambda: civil.minute_of_week(
                datetime(9999, 12, 31, 20, tzinfo=UTC), "Asia/Tokyo"
            ),
        ),
    ]
    for name, fn in cases:
        ok, message = _refusal(fn, "representable", CalendarRangeError)
        check(f"ends.refuses {name}", ok, message)
    check(
        "ends.the last representable change is still found",
        ny.next_change(datetime(9999, 12, 31, 12, tzinfo=UTC))
        == datetime(9999, 12, 31, 14, tzinfo=UTC),
    )
    # A wall time names an instant up to the calendar's last microsecond and
    # from its first: the offsets searched around it stop at the ends, they
    # do not make a representable instant unreadable.
    first = datetime.min.replace(tzinfo=UTC)
    last = datetime.max.replace(tzinfo=UTC)
    utc = civil.zone_clock("UTC")
    new_york = civil.zone_clock("America/New_York")
    tokyo_clock = civil.zone_clock("Asia/Tokyo")
    # The oracle for year 1 is the stdlib's own conversion, independent of the
    # clock: both zones read local mean time there (New York west of UTC,
    # Tokyo east), offsets no one writes down from memory.
    ny_midnight = datetime(1, 1, 1, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    tokyo_first_wall = first.astimezone(ZoneInfo("Asia/Tokyo")).replace(tzinfo=None)
    named = [
        (
            "UTC 9999-12-31 09:00",
            utc.at_or_after(datetime(9999, 12, 31, 9)),
            datetime(9999, 12, 31, 9, tzinfo=UTC),
        ),
        ("UTC's last wall time", utc.at_or_after(datetime.max), last),
        ("UTC's first wall time", utc.at_or_after(datetime.min), first),
        (
            "New York 9999-12-31 18:59",
            new_york.at_or_after(datetime(9999, 12, 31, 18, 59)),
            datetime(9999, 12, 31, 23, 59, tzinfo=UTC),
        ),
        (
            "New York 9999-12-31 18:00 by instant()",
            new_york.instant(datetime(9999, 12, 31, 18)),
            datetime(9999, 12, 31, 23, tzinfo=UTC),
        ),
        (
            "Tokyo's first wall time (the calendar's first instant)",
            tokyo_clock.at_or_after(tokyo_first_wall),
            first,
        ),
        (
            "New York's first midnight",
            new_york.at_or_after(datetime(1, 1, 1)),
            ny_midnight,
        ),
    ]
    for what, got, want in named:
        check(
            f"ends.{what} is the instant it names", got == want, f"{got!r} != {want!r}"
        )
    before_tokyo = tokyo_first_wall - timedelta(seconds=1)
    for name, fn in (
        (
            "New York 9999-12-31 19:00 (year 10000 in UTC)",
            lambda: new_york.at_or_after(datetime(9999, 12, 31, 19)),
        ),
        (
            "Tokyo one second before its first wall time (year 0 in UTC)",
            lambda: tokyo_clock.at_or_after(before_tokyo),
        ),
        (
            "instant() of that Tokyo wall time",
            lambda: tokyo_clock.instant(before_tokyo),
        ),
    ):
        ok, message = _refusal(fn, "representable", CalendarRangeError)
        check(f"ends.refuses {name}", ok, message)


def run_tests() -> bool:
    print("\n-- Civil time and window bounds --\n")
    test_one_owner()
    run_property(prop_minute_of_week_is_the_isodow_formula)
    test_zones_and_instants()
    test_transition_examples()
    run_property(prop_clock_wall_is_astimezone)
    test_clock_footer_year_edge()
    test_clock_before_footer_year_edge()
    run_property(prop_clock_instant_is_astimezone)
    test_clock_instant_reads_the_fold()
    run_property(prop_at_or_after_is_the_first_reading_at_or_past)
    run_property(prop_at_or_after_is_a_window_edge)
    test_at_or_after_examples()
    test_at_or_after_at_every_transition()
    test_clock_at_every_transition()
    run_property(prop_transitions_match_the_hourly_probe)
    test_next_change_far_ahead()
    run_property(prop_popup_next_change_is_its_opening)
    test_hostile_sizes()
    test_calendar_ends()
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
