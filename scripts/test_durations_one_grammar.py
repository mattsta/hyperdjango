"""One duration grammar, one duration formatter, one "X ago".

What was wrong:

* Two unit tables in the log sink: ``rotation="10 mins"`` was refused while
  ``retention="10 mins"`` was accepted. REST's ``_parse_rate("100/fortnight")``
  silently meant an hour.
* Seven seconds-to-text formatters: the job CLI printed a week as ``168.0h``,
  the job admin API ``7.0d``; the doctor, marketplace checks, DAG run views and
  profiles each had their own thresholds.
* hypernews and hyperticket each had a ``time_ago`` that read the real clock
  (a moved test clock did not move it), called a naive value UTC where
  ``humanize.naturaltime`` calls it local, and printed "just now" for any
  future instant.

What the fix is: ``timedeltas.parse_duration`` (one table, unknown units
refused by name), ``timedeltas.naturaldelta`` (COMPACT / EXACT / PRECISE),
``humanize.naturaltime`` / ``naturaltime_compact`` (platform clock, one naive
rule, a future branch).

This proves: the grammar, its refusals, rotation == retention, the REST rate
refusal; the formatter's three styles at their thresholds (a week is ``7.0d``);
the relative times moving with the platform clock, compact and long, past and
future, aware and naive.

Measured peak RSS: ~150 MB.

# hyper-test: unit
"""

from datetime import timedelta

from hyperdjango.clock import local_now, utc_now
from hyperdjango.humanize import HUMANIZE_FILTERS, naturaltime, naturaltime_compact
from hyperdjango.logging._sinks import parse_retention, parse_rotation
from hyperdjango.rest import _parse_rate
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.timedeltas import DeltaStyle, naturaldelta, parse_duration


def check_grammar() -> None:
    print("\n── parse_duration: one grammar ──")
    for text, seconds in (
        ("30 days", 30 * 86400),
        ("10mins", 600),
        ("hour", 3600),
        ("  2 Weeks ", 14 * 86400),
        ("daily", 86400),
        ("1 month", 30 * 86400),
        ("1 year", 365 * 86400),
    ):
        got = parse_duration(text)
        check(f"{text!r} is {seconds}s", got == timedelta(seconds=seconds), str(got))
    for text, named in (("10 fortnights", "fortnights"), ("3 parsecs", "parsecs")):
        try:
            parse_duration(text)
            check(f"{text!r} refused", False, "accepted")
        except ValueError as exc:
            check(f"{text!r} refused naming {named!r}", named in str(exc), str(exc))
    for text in ("", "days 3", "3 days\nrm", "9999999999999 days"):
        try:
            parse_duration(text)
            check(f"{text!r} refused", False, "accepted")
        except ValueError:
            check(f"{text!r} refused", True)
    for spec in ("10 mins", "hourly", "7 days"):
        check(
            f"rotation and retention read {spec!r} the same",
            parse_rotation(spec).interval_seconds
            == parse_retention(spec).max_age_seconds,
        )
    check("REST rate 100/h is an hour", _parse_rate("100/h") == (100, 3600))
    check("REST rate 5/10m is ten minutes", _parse_rate("5/10m") == (5, 600))
    try:
        _parse_rate("100/fortnight")
        check("REST rate 100/fortnight refused", False, "it became an hour")
    except ValueError as exc:
        check(
            "REST rate 100/fortnight refused by name", "fortnight" in str(exc), str(exc)
        )


def check_formatter() -> None:
    print("\n── naturaldelta: one formatter ──")
    for seconds, text in (
        (3.25, "3.2s"),
        (45, "45s"),
        (750, "12.5m"),
        (10800, "3.0h"),
        (604800, "7.0d"),
        (-604800, "7.0d"),
    ):
        got = naturaldelta(seconds)
        check(f"COMPACT {seconds} -> {text}", got == text, got)
    for seconds, text in (
        (86400, "1 day"),
        (21600, "6 hours"),
        (600, "10 minutes"),
        (90, "90 seconds"),
        (1, "1 second"),
        (1.5, "1.5 seconds"),
    ):
        got = naturaldelta(seconds, style=DeltaStyle.EXACT)
        check(f"EXACT {seconds} -> {text}", got == text, got)
    for seconds, text in (
        (500e-9, "500ns"),
        (1.5e-6, "1.5μs"),
        (1.5e-3, "1.5ms"),
        (1.5, "1.50s"),
    ):
        got = naturaldelta(seconds, style=DeltaStyle.PRECISE)
        check(f"PRECISE {seconds} -> {text}", got == text, got)
    check(
        "naturaldelta is a humanize filter",
        HUMANIZE_FILTERS["naturaldelta"] is naturaldelta,
    )
    check(
        "naturaltime_compact is a humanize filter",
        HUMANIZE_FILTERS["naturaltime_compact"] is naturaltime_compact,
    )


def check_relative() -> None:
    print("\n── naturaltime / naturaltime_compact: the platform clock ──")
    naturaltime.cache_clear()
    naturaltime_compact.cache_clear()
    with shifted_wall_clock() as clock:
        posted = utc_now()
        local_posted = local_now().replace(tzinfo=None)
        clock.advance(timedelta(minutes=5, seconds=3))
        check(
            "5 minutes ago, long",
            naturaltime(posted) == "5 minutes ago",
            naturaltime(posted),
        )
        check(
            "5m ago, compact",
            naturaltime_compact(posted) == "5m ago",
            naturaltime_compact(posted),
        )
        check(
            "a naive value is the local wall clock",
            naturaltime_compact(local_posted) == "5m ago",
            naturaltime_compact(local_posted),
        )
        due = utc_now() + timedelta(hours=2, minutes=1)
        check(
            "a future instant is 'in 2h'",
            naturaltime_compact(due) == "in 2h",
            naturaltime_compact(due),
        )
        check(
            "and 'in 2 hours' long", naturaltime(due) == "in 2 hours", naturaltime(due)
        )
        clock.advance(timedelta(days=9))
        # The 30-second cache buckets on the monotonic clock, which a moved
        # wall clock does not move: start the bucket over.
        naturaltime_compact.cache_clear()
        check(
            "a week bucket",
            naturaltime_compact(posted) == "1w ago",
            naturaltime_compact(posted),
        )
    naturaltime.cache_clear()
    naturaltime_compact.cache_clear()


def main() -> bool:
    check_grammar()
    check_formatter()
    check_relative()
    return finish()


if __name__ == "__main__":
    run_main(main)
