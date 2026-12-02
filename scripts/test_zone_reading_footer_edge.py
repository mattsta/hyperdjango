#!/usr/bin/env python3
"""A relative time and a time-window rule read Casablanca's year edge right.

What was wrong: ``humanize.naturaltime`` took ``datetime.now(value.tzinfo)`` and
the RBAC ``time_window`` rule took ``datetime.now(tz)``. Both read the instant
through zoneinfo's ``fromutc``, which evaluates the rule footer for the UTC
year only; Casablanca's footer from 2087 on is tzdata's permanent DST
(``XXX-2<+01>-1,0/0,J365/23``), whose every year opens at Dec 31 22:00Z, so at
2087-12-31T22:30Z ``fromutc`` reads Jan 1 00:30 "+01:00" — a wall naming
23:30Z. The time window read the wrong day and hour; naturaltime subtracted
that wall from a Casablanca value wall-to-wall (same tzinfo) and was off by an
hour. Both also read the stdlib clock, which a test cannot move.

What the fix is: the time window reads ``civil.local_reading(utc_now(), zone)``
— the reading whose own offset names the instant — off the platform clock;
naturaltime compares an aware value with UTC now (a difference of instants
needs no wall clock) and a naive one with the local wall libc reads for the
platform clock.

This proves, with the platform clock moved to 2087-12-31T22:30Z: the stdlib
reading there is the misread one (the case is live); civil reads Dec 31 23:30;
naturaltime says "in 2 hours" for Jan 1 01:59 Casablanca and "3 hours ago"
for Dec 31 20:00; a 23:00-23:59 window holds and a 00:00-01:00 window does
not; El Aaiun reads the same.

Measured peak RSS: ~140 MB.

# hyper-test: unit
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from hyperdjango.auth.permissions import _eval_time_window
from hyperdjango.auth.user import TimeWindowConfig
from hyperdjango.civil import local_reading, zone_info
from hyperdjango.clock import utc_now
from hyperdjango.humanize import naturaltime
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.testkit.zonedata import pin_zone_directory

#: The edition whose Moroccan rule footer this file exercises -- permanent DST
#: whose year opens before the UTC year -- which IANA dropped in 2026c. Read
#: from fixture files, not the host's zone directory, so the answer is the same
#: on every host (testkit.zonedata).
pin_zone_directory(Path(__file__).resolve().parent / "fixtures" / "tzdata-2026b")

#: Inside the last two UTC hours of 2087, after the zones' last listed
#: transition: +01 is in force, so the wall is Dec 31 23:30.
EDGE = datetime(2087, 12, 31, 22, 30, tzinfo=UTC)
ZONES: tuple[str, ...] = ("Africa/Casablanca", "Africa/El_Aaiun")


def check_zone(key: str) -> None:
    zone = zone_info(key)
    print(f"\n── {key} at {EDGE.isoformat()} ──")
    now = utc_now()
    stdlib = now.astimezone(zone)
    check(
        "precondition: zoneinfo's fromutc misreads the edge (Jan 1)",
        stdlib.date() == date(2088, 1, 1),
        stdlib.isoformat(),
    )
    reading = local_reading(now, zone)
    check(
        "civil reads Dec 31 23:xx at +01:00",
        reading.date() == date(2087, 12, 31)
        and reading.hour == 23
        and reading.utcoffset() == timedelta(hours=1),
        reading.isoformat(),
    )

    naturaltime.cache_clear()
    # Each answer holds for the half hour the clock has left before 23:00Z;
    # the misread wall (an hour later) would say "in 1 hour" / "4 hours ago".
    ahead = datetime(2088, 1, 1, 1, 59, tzinfo=zone)
    said = naturaltime(ahead)
    check("naturaltime: Jan 1 01:59 local is in 2 hours", said == "in 2 hours", said)
    behind = datetime(2087, 12, 31, 20, 0, tzinfo=zone)
    said = naturaltime(behind)
    check(
        "naturaltime: Dec 31 20:00 local was 3 hours ago", said == "3 hours ago", said
    )

    late = TimeWindowConfig(start="23:00", end="23:59", timezone=key)
    check("a 23:00-23:59 window holds on Dec 31 23:30", _eval_time_window(late) is True)
    early = TimeWindowConfig(start="00:00", end="01:00", timezone=key)
    check(
        "a 00:00-01:00 window (the misread hour) does not hold",
        _eval_time_window(early) is False,
    )


def check_naive() -> None:
    print("\n── naturaltime of a naive local wall reads the platform clock ──")
    naturaltime.cache_clear()
    wall = utc_now().astimezone().replace(tzinfo=None)
    said = naturaltime(wall - timedelta(minutes=5))
    check(
        "five minutes before the moved clock is 5 minutes ago",
        said == "5 minutes ago",
        said,
    )


def check_any_zone_instant() -> None:
    """An instant handed over in another zone (a schedule's own "after") reads
    the same wall as the same instant in UTC, across a fall-back night and at
    the footer edge; a naive datetime names no instant and is refused."""
    new_york = zone_info("America/New_York")
    for utc in (
        datetime(2027, 11, 7, 5, 30, tzinfo=UTC),  # 01:30 EDT, first pass
        datetime(2027, 11, 7, 6, 30, tzinfo=UTC),  # 01:30 EST, second pass
        datetime(2027, 11, 6, 12, 0, tzinfo=UTC),
    ):
        in_zone = utc.astimezone(new_york)
        check(
            f"local_reading of {in_zone.isoformat()} given in its own zone",
            local_reading(in_zone, new_york) == local_reading(utc, new_york)
            and local_reading(in_zone, new_york).utcoffset()
            == local_reading(utc, new_york).utcoffset(),
            (local_reading(in_zone, new_york), local_reading(utc, new_york)),
        )
    casablanca = zone_info("Africa/Casablanca")
    paris = EDGE.astimezone(zone_info("Europe/Paris"))
    check(
        "an instant given in a third zone reads the footer edge correctly",
        local_reading(paris, casablanca) == local_reading(EDGE, casablanca),
    )
    try:
        local_reading(datetime(2027, 11, 7, 1, 30), new_york)
        refused = False
    except ValueError:
        refused = True
    check("a naive datetime is refused (ValueError, as civil refuses it)", refused)


def main() -> bool:
    check_any_zone_instant()
    with shifted_wall_clock() as clock:
        clock.advance(EDGE - utc_now())
        check("the platform clock has reached the edge", utc_now() >= EDGE)
        for key in ZONES:
            check_zone(key)
        check_naive()
    naturaltime.cache_clear()
    return finish()


if __name__ == "__main__":
    run_main(main)
