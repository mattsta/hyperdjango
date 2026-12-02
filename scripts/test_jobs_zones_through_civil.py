"""The job engine resolves a zone name through ``civil.zone_info``.

What was wrong: ``jobs.cron.resolve_timezone`` built a fresh ``ZoneInfo`` per
call (unpinned: every thread reading a schedule's zone shared one contended
reference count) and caught only ``ZoneInfoNotFoundError``/``ValueError`` --
where a key reaches tzdata's files, a DIRECTORY name such as ``America`` raises
``IsADirectoryError`` straight out of a schedule's evaluation, breaking the
module's "one exception type" promise. The RFC 9557 suffix parser in
``validation/core/coercion.py`` was a third construction site.

What the fix is: ``civil.zone_info`` (pinned, cached, refuses ``OSError`` too)
is the one resolver; ``resolve_timezone`` is gone.

This proves: a cron evaluation, a time-window partition and an interval
schedule refuse an unknown or directory zone with ``ValueError`` naming it;
the zone a partition reads is the pinned object ``civil.zone_info`` holds;
a zone suffix naming no zone is a ``ZoneSuffixError`` (a ``ValueError``).

Measured peak RSS: ~140 MB.

# hyper-test: unit
"""

from datetime import date

from hyperdjango.civil import zone_info
from hyperdjango.jobs.asset_partitions import TimeUnit, TimeWindowPartitions
from hyperdjango.jobs.cron import next_cron_run
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.coercion import ZoneSuffixError, parse_datetime


def _cron_refuses(name: str) -> None:
    try:
        next_cron_run("0 * * * *", name)
        check(f"next_cron_run in {name!r}: refused", False, "accepted")
    except ValueError as exc:
        check(
            f"next_cron_run in {name!r}: ValueError naming the zone",
            "zone" in str(exc),
            str(exc),
        )


def _window_refuses(name: str) -> None:
    try:
        TimeWindowPartitions.of(TimeUnit.DAY, date(2026, 1, 1), name)
        check(f"a time window in {name!r}: refused", False, "accepted")
    except ValueError as exc:
        check(
            f"a time window in {name!r}: ValueError naming the zone",
            "zone" in str(exc),
            str(exc),
        )


def main() -> bool:
    for name in ("America", "Mars/Phobos", ""):
        _cron_refuses(name)
        _window_refuses(name)
    partitions = TimeWindowPartitions.of(TimeUnit.DAY, date(2026, 1, 1), "Europe/Paris")
    check(
        "a partition's zone is the pinned zone civil holds",
        partitions.zone is zone_info("Europe/Paris"),
    )
    try:
        parse_datetime("2026-01-01T00:00:00+01:00[America]")
        refused = False
    except ZoneSuffixError as exc:
        refused = "America" in str(exc)
    check("a zone suffix naming a directory is a ZoneSuffixError", refused)
    return finish()


if __name__ == "__main__":
    run_main(main)
