"""Every table and helper a date filter's format character reads is pinned.

What was wrong: ``formats._apply_format`` renders a Django format string one
character at a time — a read of the ``_FORMAT_CHARS`` dispatch dict, a call of
the lambda it holds, a read of a name tuple (``_DAY_ABBREVS``,
``_MONTH_NAMES``...) or a helper (``_ordinal_suffix``, ``_rfc2822``...) — once
per rendered value of every ``{{ value|date }}``. Each is a module-level object
every rendering thread shares, and on the free-threaded interpreter every
read of an ordinary shared object touches its reference count: the filter
measured 6-8 % of the machine's control across 24 threads.

What the fix is: ``pin_constants`` at the bottom of ``formats.py`` makes each
of them immortal (a dict's values and a tuple's members with it), so a read
touches nothing shared. The same filter measured 87 % at 24 threads, the
default ``DATE_FORMAT`` one 96 %.

What this proves: each named table, each helper, and every lambda in the
dispatch table is immortal once ``formats`` imports — the property whose
absence was the cost — and the filter's output is unchanged
(``scripts/test_formats.py`` holds the rendering). The zero-padded fields read
the pinned ``_TWO_DIGITS`` table rather than ``f"{n:02d}"``, which looks
``__format__`` up on int per call (14 % of control at 24 threads alone); every
padded character, ``P`` and ``r`` render what their f-strings rendered over
four hundred weeks of values.

Measured peak RSS: below the runner's sampling interval (run JSON 0.0); import only.
"""

# hyper-test: unit

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from hyperdjango import formats
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main

_TABLES = (
    "_MONTH_NAMES",
    "_MONTH_ABBREVS",
    "_MONTH_AP",
    "_DAY_NAMES",
    "_DAY_ABBREVS",
    "_TWO_DIGITS",
    "_ORDINAL_SUFFIXES",
    "_FORMAT_CHARS",
    "_FORMAT_CHAR_SET",
)

_HELPERS = (
    "_ordinal_suffix",
    "_ap_time",
    "_iso8601",
    "_rfc2822",
    "_apply_format",
    "_ensure_datetime",
    "strftime_text",
    "utc_offset_micros",
    "_offset_seconds_text",
    "get_setting",
)


def main() -> bool:
    namespace = vars(formats)
    for name in _TABLES + _HELPERS:
        check(f"formats.{name} is pinned", is_immortal(namespace[name]))
    unpinned = [ch for ch, fn in formats._FORMAT_CHARS.items() if not is_immortal(fn)]
    check(
        f"all {len(formats._FORMAT_CHARS)} format-character callables are pinned",
        unpinned == [],
        f"{unpinned}",
    )
    names = [
        n
        for n in formats._MONTH_NAMES + formats._DAY_ABBREVS + formats._TWO_DIGITS
        if not is_immortal(n)
    ]
    check("and the names inside the tuples", names == [], f"{names}")
    check_two_digit_fields()
    return finish()


#: The characters that read `_TWO_DIGITS` (and `u`, which zero-fills to six),
#: with the f-string each one replaced.
_PADDED: dict[str, Callable[[datetime], str]] = {
    "d": lambda dt: f"{dt.day:02d}",
    "m": lambda dt: f"{dt.month:02d}",
    "y": lambda dt: f"{dt.year % 100:02d}",
    "H": lambda dt: f"{dt.hour:02d}",
    "h": lambda dt: f"{(dt.hour % 12 or 12):02d}",
    "i": lambda dt: f"{dt.minute:02d}",
    "s": lambda dt: f"{dt.second:02d}",
    "u": lambda dt: f"{dt.microsecond:06d}",
    "W": lambda dt: f"{dt.isocalendar()[1]:02d}",
}


def check_two_digit_fields() -> None:
    """The padded fields read a pinned table, because ``f"{n:02d}"`` looks
    ``__format__`` up on int per call — 14 % of the machine's control at 24
    threads. The table must spell what the f-strings spelled."""
    check(
        "_TWO_DIGITS[n] is f'{n:02d}' for 0..99",
        list(formats._TWO_DIGITS) == [f"{n:02d}" for n in range(100)],
    )
    wrong: list[str] = []
    start = datetime(1999, 12, 27, 0, 0, 0, 0)
    for step in range(0, 400 * 24 * 7, 7):
        dt = start + timedelta(hours=step, minutes=step % 60, seconds=step % 59)
        dt = dt.replace(microsecond=(step * 7919) % 1_000_000)
        for ch, old in _PADDED.items():
            if formats.format_datetime(dt, ch) != old(dt):
                wrong.append(f"{ch} {dt}: {formats.format_datetime(dt, ch)}")
    for minute in range(60):
        dt = datetime(2026, 1, 1, 13, minute)
        if formats.format_datetime(dt, "P") != (
            "1 p.m." if minute == 0 else f"1:{minute:02d} p.m."
        ):
            wrong.append(f"P {dt}")
    for seconds in (0, 60, 5 * 3600 + 30 * 60, -(9 * 3600 + 45 * 60), 86_399, -86_399):
        dt = datetime(2026, 9, 25, 7, 8, 9, tzinfo=timezone(timedelta(seconds=seconds)))
        total = abs(seconds)
        sign = "+" if seconds >= 0 else "-"
        want = (
            f"Fri, 25 Sep 2026 07:08:09 {sign}{total // 3600:02d}"
            f"{(total % 3600) // 60:02d}"
        )
        if formats.format_datetime(dt, "r") != want:
            wrong.append(f"r {dt}: {formats.format_datetime(dt, 'r')}")
    check(
        "every padded character renders what its f-string rendered",
        not wrong,
        "; ".join(wrong[:5]),
    )


if __name__ == "__main__":
    run_main(main)
