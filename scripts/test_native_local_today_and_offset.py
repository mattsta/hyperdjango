# hyper-test: unit
# hyper-test-concurrency: exclusive
"""The native local date and UTC offset answer what date.today() and utcoffset() do.

What was wrong, and why it mattered: two readings a rendered date needs did
not scale across threads. ``humanize.naturalday`` asked ``date.today()``,
which runs libc's ``localtime_r`` per call under a process-wide zone lock (9 %
of the machine's control at 24 threads, capping the row at 10-11 %). And the
``r`` and ``Z`` date-filter characters asked ``dt.utcoffset()``: for a
fixed-offset ``datetime.timezone`` — the zones the database driver decodes
into, one pinned per offset and shared by every thread — the method hands
every caller a new reference to the zone's one timedelta, found through a
method looked up by a name built per call (``formats_rfc2822`` 26 %).

``timeformat.local_today()`` reads the once-a-second native local time the
template engine's ``strftime_now`` already used (each thread keeps the
broken-down time of its current second and recomputes when the second
rolls); ``timeformat.utc_offset_micros(dt)`` reads a fixed zone's offset from
the zone itself, and asks any other tzinfo through its method.

What this proves:

- the native date equals ``date.today()``; across a LOCAL MIDNIGHT (a POSIX
  zone chosen so this machine's clock reaches 23:59:59 local two seconds from
  now) it is the old day at 23:59:59 and the next day at 00:00:00, equal to
  ``date.today()`` both times; after a zone change (``TZ`` + ``time.tzset()``)
  it follows within one second, and ``naturalday`` with it;
- ``utc_offset_micros`` equals ``utcoffset()`` in microseconds for naive
  values, UTC, fixed offsets with minutes, seconds and microseconds of either
  sign up to the 24-hour bound, New York across both DST transitions (fold
  included), a tzinfo that states no offset, and a datetime subclass that
  overrides ``utcoffset``; a tzinfo that raises raises the same; a ``time``
  or ``date`` is refused by TypeError;
- the ``r``, ``Z`` and ``O`` characters render what the ``utcoffset()``
  expressions they replaced rendered over the same values.

Exclusive lane: it sets the process's ``TZ`` for a few seconds.

Run: uv run hyper-test native_local_today_and_offset
"""

import os
import time
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from hyperdjango.formats import format_datetime
from hyperdjango.humanize import naturalday
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.timeformat import local_today, utc_offset_micros


def _set_tz(spec: str | None) -> None:
    if spec is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = spec
    time.tzset()


def _wait_for_second(target: int) -> None:
    """Return once the wall clock's whole second is at least ``target``."""
    while int(time.time()) < target:
        time.sleep(0.01)


def _posix_zone(east_seconds: int) -> str:
    """A POSIX TZ string ``east_seconds`` east of UTC (POSIX signs are west)."""
    west = -east_seconds
    sign = "-" if west < 0 else "+"
    west = abs(west)
    return f"XXX{sign}{west // 3600}:{(west % 3600) // 60:02d}:{west % 60:02d}"


def check_today_matches() -> None:
    print("\n== local_today() is date.today() ==")
    same = all(local_today() == date.today() for _ in range(1000))
    check("1000 reads agree", same)
    check("it is a date", type(local_today()) is date)


def check_midnight() -> None:
    print("\n== across a local midnight ==")
    previous = os.environ.get("TZ")
    try:
        # The next second at :59 at least two seconds away, and a zone in
        # which it is 23:59:59 local: east of UTC by the whole minutes from
        # target's UTC time of day to 23:59:59, kept inside ±12h.
        now = int(time.time()) + 2
        target = now + (59 - now % 60) % 60
        east = (86_399 - target % 86_400) % 86_400
        if east > 43_200:
            east -= 86_400
        _set_tz(_posix_zone(east))
        _wait_for_second(target)
        before = local_today()
        expected_before = date.fromtimestamp(target)
        check(
            "at 23:59:59 local it is that day",
            before == expected_before and time.localtime().tm_hour in (23, 0),
            f"{before} vs {expected_before}",
        )
        _wait_for_second(target + 1)
        after = local_today()
        check(
            "at 00:00:00 it is the next day",
            after == expected_before + timedelta(days=1),
            f"{after}",
        )
        # libc's local date for that exact instant: no clock is read, so the
        # comparison cannot straddle the boundary.
        check(
            "and libc's local date for that instant agrees",
            after == date.fromtimestamp(target + 1),
            f"{date.fromtimestamp(target + 1)}",
        )
        # date.today() reads a clock of its own. Compared microseconds after
        # the boundary (as it was), any lag between that clock and the native
        # one -- a Linux VM's, on CI, every run -- put date.today() in the
        # previous day while the native read was already in the next. Half a
        # second past the boundary the two answer the same instant's day.
        while time.time() < target + 1.5:
            time.sleep(0.01)
        check(
            "and date.today() agrees, clear of the boundary",
            local_today() == date.today(),
            f"{local_today()} vs {date.today()}",
        )
    finally:
        _set_tz(previous)


def check_zone_change() -> None:
    print("\n== a zone change reaches it within a second ==")
    previous = os.environ.get("TZ")
    try:
        answers: list[date] = []
        for east in (14 * 3600, -11 * 3600):
            _set_tz(_posix_zone(east))
            _wait_for_second(int(time.time()) + 1)
            native = local_today()
            answers.append(native)
            check(
                f"UTC{east // 3600:+d}: the native date is date.today()",
                native == date.today(),
                f"{native} vs {date.today()}",
            )
            check(
                f"UTC{east // 3600:+d}: naturalday(today) is 'today'",
                naturalday(date.today()) == "today",
            )
        check("the two zones name different days", answers[0] != answers[1])
    finally:
        _set_tz(previous)


class _NoOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None


class _Raises(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        raise RuntimeError("zone database unavailable")


class _Shifted(datetime):
    def utcoffset(self) -> timedelta | None:
        return timedelta(minutes=7)


def _micros(delta: timedelta | None) -> int | None:
    if delta is None:
        return None
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _corpus() -> list[datetime]:
    base = datetime(2026, 9, 25, 14, 30, 5, 123_456)
    values: list[datetime] = [base, base.replace(tzinfo=UTC)]
    for seconds in (
        60,
        -60,
        5 * 3600 + 30 * 60,
        -(9 * 3600 + 30 * 60),
        3600 + 1,
        -(3600 + 59),
        86_399,
        -86_399,
    ):
        for micro in (0, 1, 999_999):
            offset = timedelta(
                seconds=seconds, microseconds=micro if seconds > 0 else -micro
            )
            if abs(offset) >= timedelta(hours=24):
                continue
            values.append(base.replace(tzinfo=timezone(offset)))
    values.append(base.replace(tzinfo=timezone(timedelta(hours=-5), "EST")))
    new_york = ZoneInfo("America/New_York")
    for when in (
        datetime(2026, 3, 8, 1, 59, 59),
        datetime(2026, 3, 8, 3, 0),
        datetime(2026, 11, 1, 1, 30),
        datetime(2026, 11, 1, 1, 30, fold=1),
        datetime(2026, 11, 1, 2, 0),
    ):
        values.append(when.replace(tzinfo=new_york))
    values.append(base.replace(tzinfo=_NoOffset()))
    return values


def check_offsets() -> None:
    print("\n== utc_offset_micros is utcoffset() in microseconds ==")
    wrong = [
        f"{dt!r}: {utc_offset_micros(dt)} != {_micros(dt.utcoffset())}"
        for dt in _corpus()
        if utc_offset_micros(dt) != _micros(dt.utcoffset())
    ]
    check(f"{len(_corpus())} values agree", not wrong, "; ".join(wrong))
    shifted = _Shifted(2026, 1, 1, 12, tzinfo=UTC)
    check(
        "a subclass is asked through its own method",
        utc_offset_micros(shifted) == 7 * 60 * 1_000_000,
        str(utc_offset_micros(shifted)),
    )
    raising = datetime(2026, 1, 1, tzinfo=_Raises())
    try:
        utc_offset_micros(raising)
    except RuntimeError as exc:
        check("a raising tzinfo raises the same", "unavailable" in str(exc))
    else:
        check("a raising tzinfo raises the same", False)
    for other in (date(2026, 1, 1), datetime(2026, 1, 1).timetz()):
        try:
            utc_offset_micros(other)
        except TypeError:
            check(f"{type(other).__name__} is refused", True)
        else:
            check(f"{type(other).__name__} is refused", False)


def _old_rfc2822_zone(dt: datetime) -> str:
    """The zone text the ``r`` character wrote from ``dt.utcoffset()``."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return "+0000"
    total = int(dt.utcoffset().total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}{(total % 3600) // 60:02d}"


def _old_z(dt: datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return ""
    return str(int(dt.utcoffset().total_seconds()))


def _old_o(dt: datetime) -> str:
    return format(dt, "%z") if dt.tzinfo is not None else ""


def check_filter_characters() -> None:
    print("\n== r, Z and O render what they rendered ==")
    wrong: list[str] = []
    for dt in _corpus():
        r_text = format_datetime(dt, "r")
        if not r_text.endswith(" " + _old_rfc2822_zone(dt)):
            wrong.append(f"r {dt!r}: {r_text}")
        if format_datetime(dt, "Z") != _old_z(dt):
            wrong.append(f"Z {dt!r}: {format_datetime(dt, 'Z')}")
        if format_datetime(dt, "O") != _old_o(dt):
            wrong.append(f"O {dt!r}: {format_datetime(dt, 'O')}")
    check("every value, every character", not wrong, "; ".join(wrong[:5]))


def main() -> bool:
    check_today_matches()
    check_midnight()
    check_zone_change()
    check_offsets()
    check_filter_characters()
    return finish()


if __name__ == "__main__":
    run_main(main)
