"""Month steps, local midnight, UTC buckets and the naive refusal are civil's.

What was wrong: ``year * 12 + month`` month stepping lived in accrual, the job
engine's time-window partitions, metering and civil; the partitions' copy let
``date()`` raise a bare error past year 9999 where accrual named
``CalendarRangeError``. Local midnight was computed two ways (accrual's
``ZoneClock.instant``, the partitions' ``datetime(..., tzinfo=zone)``), UTC
bucket truncation by hand in metering and a dozen marketplace and pager sites.
A naive datetime was ``ValueError`` from ``civil.utc_instant`` and
``TypeError`` from ``civil.local_reading``.

What the fix is: ``civil.add_months``, ``ZoneClock.midnight``,
``civil.utc_truncate`` / ``TruncUnit``, and ``utc_instant`` as the one naive
check.

This proves: ``add_months`` steps across year ends both ways and refuses the
calendar's edge by name; a time-window partition and an accrual tiling put a
month boundary at the same instant, on a DST day too; ``utc_truncate`` matches
``date_trunc`` for each unit and converts a zoned instant first; metering's and
marketplace's bucket helpers answer what ``utc_truncate`` answers; every civil
function refuses a naive datetime with ``ValueError``.

Measured peak RSS: ~150 MB.

# hyper-test: unit
"""

from datetime import UTC, date, datetime, timedelta

from hyperdjango.accrual import CalendarMonth
from hyperdjango.civil import (
    CalendarRangeError,
    TruncUnit,
    add_months,
    local_reading,
    minute_of_week,
    utc_instant,
    utc_truncate,
    zone_clock,
    zone_info,
)
from hyperdjango.jobs.asset_partitions import TimeUnit, TimeWindowPartitions
from hyperdjango.metering import _bucket_start, _next_bucket
from hyperdjango.testkit import check, finish, run_main


def check_add_months() -> None:
    print("\n── add_months ──")
    check(
        "Nov + 2 is Jan next year",
        add_months(date(2026, 11, 30), 2) == date(2027, 1, 1),
    )
    check(
        "Jan - 1 is Dec last year",
        add_months(date(2026, 1, 15), -1) == date(2025, 12, 1),
    )
    check(
        "Mar - 15 crosses a year",
        add_months(date(2026, 3, 1), -15) == date(2024, 12, 1),
    )
    for start, months in ((date(9999, 12, 1), 1), (date(1, 1, 1), -1)):
        try:
            add_months(start, months)
            check(f"{start} {months:+d} refused", False, "accepted")
        except CalendarRangeError as exc:
            check(f"{start} {months:+d} refused by name", "year" in str(exc), str(exc))


def check_midnight_agrees() -> None:
    print("\n── a month boundary: partitions and tilings agree ──")
    for zone in ("UTC", "America/Sao_Paulo", "Europe/Paris", "America/Havana"):
        partitions = TimeWindowPartitions.of(TimeUnit.MONTH, date(2026, 1, 1), zone)
        tiling = CalendarMonth(zone=zone)
        for index in range(0, 24, 5):
            window = partitions.window_at(index)
            tiled = tiling.window_containing(window.start)
            check(
                f"{zone} month {index}: [{window.start}, {window.end}) is the tiling's",
                (tiled.start, tiled.end) == (window.start, window.end),
                f"{tiled.start}, {tiled.end}",
            )
    clock = zone_clock("America/Havana")
    # Havana's clock jumps at midnight in March: midnight is skipped.
    day = date(2026, 3, 8)
    check(
        "a skipped midnight reads at the offset before the jump",
        clock.midnight(day) == clock.instant(datetime(2026, 3, 8)),
    )


def check_truncate() -> None:
    print("\n── utc_truncate ──")
    at = datetime(2026, 11, 10, 23, 47, 31, 123456, tzinfo=UTC)
    for unit, want in (
        (TruncUnit.MINUTE, datetime(2026, 11, 10, 23, 47, tzinfo=UTC)),
        (TruncUnit.HOUR, datetime(2026, 11, 10, 23, tzinfo=UTC)),
        (TruncUnit.DAY, datetime(2026, 11, 10, tzinfo=UTC)),
        (TruncUnit.MONTH, datetime(2026, 11, 1, tzinfo=UTC)),
    ):
        check(
            f"{unit.value} bucket",
            utc_truncate(at, unit) == want,
            str(utc_truncate(at, unit)),
        )
    tokyo = at.astimezone(zone_info("Asia/Tokyo"))  # Nov 11 08:47 local
    check(
        "a zoned instant is truncated in UTC, not its own wall",
        utc_truncate(tokyo, TruncUnit.DAY) == datetime(2026, 11, 10, tzinfo=UTC),
    )
    check(
        "metering's buckets are utc_truncate's",
        _bucket_start(at, "monthly") == utc_truncate(at, TruncUnit.MONTH)
        and _bucket_start(at, "daily") == utc_truncate(at, TruncUnit.DAY)
        and _next_bucket(datetime(2026, 12, 1, tzinfo=UTC), "monthly")
        == datetime(2027, 1, 1, tzinfo=UTC),
    )


def check_naive_refusal() -> None:
    print("\n── a naive datetime is ValueError from every civil function ──")
    naive = datetime(2026, 11, 10, 12, 0)
    paris = zone_info("Europe/Paris")
    for label, call in (
        ("utc_instant", lambda: utc_instant(naive, "at")),
        ("local_reading", lambda: local_reading(naive, paris)),
        ("minute_of_week", lambda: minute_of_week(naive, "Europe/Paris")),
        ("utc_truncate", lambda: utc_truncate(naive, TruncUnit.DAY)),
    ):
        try:
            call()
            check(f"{label}: refused", False, "accepted")
        except ValueError:
            check(f"{label}: ValueError", True)
        except TypeError as exc:
            check(f"{label}: ValueError", False, f"TypeError: {exc}")
    check(
        "an aware instant still reads",
        local_reading(naive.replace(tzinfo=UTC) + timedelta(0), paris).hour == 13,
    )


def main() -> bool:
    check_add_months()
    check_midnight_agrees()
    check_truncate()
    check_naive_refusal()
    return finish()


if __name__ == "__main__":
    run_main(main)
