"""Request-path date text is written natively, byte for byte what strftime writes.

What was wrong: the presentation helpers a template calls once per rendered
value reached ``strftime`` — ``humanize.naturalday``'s ``"%b %d, %Y"``,
``formats``' ``O`` (``%z``) and ``T`` (``%Z``) characters, the ``/version``
endpoint's ``released_at`` stamp, the chat-template ``strftime_now``
fallback. ``strftime`` builds a time tuple, finds ``time.strftime`` through
the import system and runs libc ``strftime``, per call, on objects every
thread shares: ~3 % of the machine's control at width, and the naturalday
row measured 12 %.

What the fix is: ``time_ops.strftimeNative`` (``_time_strftime``, the
formatter the logging package's time fields already used) now writes an exact
``date`` as well as a ``datetime``, and the names ``%a %A %b %B %p``, ``%I``,
``%w`` and the offset ``%z`` beside the numeric directives. The names are the
C locale's, which is what ``strftime`` writes in a process that never sets
``LC_TIME``. ``hyperdjango.timeformat.strftime_text`` calls it and is the one
place that falls back to ``format(value, spec)`` for anything it declines.
``T`` asks the datetime its ``tzname()`` directly, which is what ``%Z``
substitutes.

What this proves: for thousands of dates and datetimes — naive, UTC, fixed
offsets with minutes, seconds and microseconds, negative offsets, ZoneInfo
zones across DST — every directive, alone and combined with literals, gives
exactly ``format(value, spec)``, and none of them is declined; the rendered
text parses back through ``strptime`` to the same fields (and the same UTC
offset for ``%z``); what it declines (``%Z``, ``%c``, a subclass, a year
outside 1000..9999, a time, a tzinfo whose ``utcoffset`` raises, a spec past
the length ceiling, a trailing ``%``) falls back so ``strftime_text`` still
answers — or raises — exactly what ``format`` does; and the paths that moved
(``naturalday``, ``format_date`` ``O``/``T``, ``release_stamp_display``,
``format_release_stamp``) render what the ``strftime`` expressions they
replaced render.

Measured peak RSS: 68 MB (run JSON peak_rss_mb); a few thousand short strings.
"""

# hyper-test: unit

import random
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from hyperdjango.formats import format_date
from hyperdjango.humanize import naturalday
from hyperdjango.logging._native_compat import log_format_time
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.timeformat import strftime_text
from hyperdjango.versioning import format_release_stamp, release_stamp_display

#: Values drawn per kind.
_SAMPLES = 1500

#: Every directive the native formatter writes.
_DIRECTIVES = (
    "%Y", "%m", "%d", "%H", "%I", "%M", "%S", "%f", "%y", "%j", "%w",
    "%a", "%A", "%b", "%B", "%p", "%z", "%%",
)  # fmt: skip

_SPEC_MAX = 64

_ZONES: tuple[tzinfo | None, ...] = (
    None,
    UTC,
    timezone(timedelta(hours=-5)),
    timezone(timedelta(hours=5, minutes=30)),
    timezone(timedelta(hours=-3, minutes=-25, seconds=-7)),
    timezone(timedelta(seconds=30)),
    timezone(timedelta(microseconds=-1)),
    timezone(timedelta(hours=23, minutes=59, seconds=59, microseconds=999_999)),
    ZoneInfo("America/New_York"),
    ZoneInfo("Asia/Kathmandu"),
)


class _LaterDatetime(datetime):
    """A datetime subclass: its ``__format__`` could be its own."""


class _RaisingZone(tzinfo):
    """A tzinfo whose offset cannot be asked."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        raise RuntimeError("no offset here")

    def tzname(self, dt: datetime | None) -> str:
        return "RZ"

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)


class _Unstated(tzinfo):
    """A tzinfo that declines to state an offset (``utcoffset`` is None)."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None

    def tzname(self, dt: datetime | None) -> None:
        return None

    def dst(self, dt: datetime | None) -> None:
        return None


def _values(rng: random.Random) -> list[date]:
    out: list[date] = [
        datetime(1000, 1, 1, 0, 0, 0, 0),
        datetime(9999, 12, 31, 23, 59, 59, 999_999, tzinfo=UTC),
        datetime(2024, 2, 29, 12, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 9, 25, 0, 30, tzinfo=timezone(timedelta(hours=-5))),
        datetime(2026, 3, 8, 2, 30, tzinfo=ZoneInfo("America/New_York")),
        datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ZoneInfo("America/New_York")),
        datetime(2026, 1, 1, tzinfo=_Unstated()),
        date(1000, 1, 1),
        date(9999, 12, 31),
        date(2024, 2, 29),
    ]
    for _ in range(_SAMPLES):
        out.append(
            datetime(
                rng.randint(1000, 9999),
                rng.randint(1, 12),
                rng.randint(1, 28),
                rng.randint(0, 23),
                rng.randint(0, 59),
                rng.randint(0, 59),
                rng.choice((0, rng.randint(0, 999_999))),
                tzinfo=rng.choice(_ZONES),
            )
        )
        out.append(
            date(rng.randint(1000, 9999), rng.randint(1, 12), rng.randint(1, 28))
        )
    return out


def check_every_directive_matches_format() -> None:
    rng = random.Random(0xDA7E)
    values = _values(rng)
    specs = [
        "%a, %d %b %Y %H:%M:%S %z",
        "%A %B %d, %Y %I:%M %p",
        "%b %d, %Y",
        "[%j/%w] %%done ü %z",
        *_DIRECTIVES,
    ]
    for _ in range(60):
        pieces = [
            rng.choice(_DIRECTIVES + ("-", ":", " ", "T", "é", "x"))
            for _ in range(rng.randint(1, 12))
        ]
        specs.append("".join(pieces))
    mismatches: list[str] = []
    declined: list[str] = []
    for spec in specs:
        for value in values:
            native = log_format_time(value, spec)
            want = format(value, spec)
            if native is None:
                declined.append(f"{spec!r} {value!r}")
            elif native != want:
                mismatches.append(f"{spec!r} {value!r}: {native!r} != {want!r}")
            if strftime_text(value, spec) != want:
                mismatches.append(f"strftime_text {spec!r} {value!r}")
    check(
        f"native text equals format(value, spec) over {len(specs)} specs x "
        f"{len(values)} dates and datetimes",
        mismatches == [],
        "; ".join(mismatches[:3]),
    )
    check("and none was declined", declined == [], "; ".join(declined[:3]))


def check_the_longest_output_fits() -> None:
    """Every spec byte at its widest: thirty-two ``%z`` with a microsecond offset."""
    value = datetime(2026, 9, 25, tzinfo=timezone(timedelta(hours=-3, microseconds=-7)))
    spec = "%z" * (_SPEC_MAX // 2)
    native = log_format_time(value, spec)
    check(
        "a spec of only the widest directive, at the ceiling, is written in full",
        native == format(value, spec) and native is not None and len(native) == 14 * 32,
        f"{native!r}",
    )
    names = "%B%A" * (_SPEC_MAX // 4)
    september_wednesday = datetime(2026, 9, 23)
    check(
        "and so is one of only the longest names",
        log_format_time(september_wednesday, names)
        == format(september_wednesday, names),
    )


def check_the_text_round_trips() -> None:
    rng = random.Random(0x5EED)
    spec = "%A, %d %B %Y %I:%M:%S.%f %p %z"
    wrong: list[str] = []
    for _ in range(_SAMPLES):
        zone = timezone(
            timedelta(minutes=rng.randint(-23 * 60 - 59, 23 * 60 + 59)),
        )
        value = datetime(
            rng.randint(1000, 9999),
            rng.randint(1, 12),
            rng.randint(1, 28),
            rng.randint(0, 23),
            rng.randint(0, 59),
            rng.randint(0, 59),
            rng.randint(0, 999_999),
            tzinfo=zone,
        )
        text = strftime_text(value, spec)
        back = datetime.strptime(text, spec)
        if back != value or back.utcoffset() != value.utcoffset():
            wrong.append(f"{value!r} -> {text!r} -> {back!r}")
        day = value.date()
        day_text = strftime_text(day, "%b %d, %Y")
        if datetime.strptime(day_text, "%b %d, %Y").date() != day:
            wrong.append(f"{day!r} -> {day_text!r}")
    check(
        f"{_SAMPLES} datetimes and dates parse back from their text to themselves",
        wrong == [],
        "; ".join(wrong[:3]),
    )


def check_what_it_declines_still_answers_as_format() -> None:
    when = datetime(2026, 9, 25, 7, 8, 9, 123_456, tzinfo=ZoneInfo("Europe/Paris"))
    cases: dict[str, tuple[date, str]] = {
        "a zone name": (when, "%Z"),
        "the locale's date and time": (when, "%c"),
        "a trailing percent": (when, "%Y-%"),
        "a spec past the ceiling": (when, "%Y" * (_SPEC_MAX // 2 + 1)),
        "a datetime subclass": (_LaterDatetime(2026, 1, 2), "%Y %b"),
        "a year outside 1000..9999": (datetime(999, 1, 1), "%Y"),
        "a date before year 1000": (date(999, 1, 1), "%b %d"),
    }
    for label, (value, spec) in cases.items():
        check(f"declines {label}", log_format_time(value, spec) is None)
        check(
            f"and strftime_text answers it as format does ({label})",
            strftime_text(value, spec) == format(value, spec),
        )
    raising = datetime(2026, 1, 1, tzinfo=_RaisingZone())
    check(
        "declines %z when the tzinfo's utcoffset raises, with nothing pending",
        log_format_time(raising, "%z") is None,
    )
    try:
        strftime_text(raising, "%z")
    except RuntimeError as exc:
        check("and strftime_text raises what format raises", "no offset" in str(exc))
    else:
        check("and strftime_text raises what format raises", False, "it answered")
    check(
        "a raising tzinfo is never asked for a spec with no %z",
        log_format_time(raising, "%Y-%m-%d") == "2026-01-01",
    )


def check_the_moved_paths_render_what_strftime_rendered() -> None:
    rng = random.Random(0x0DA7)
    wrong: list[str] = []
    today = date.today()
    for offset in range(-400, 400, 7):
        day = today + timedelta(days=offset)
        if abs(offset) <= 1:
            continue
        if naturalday(day) != day.strftime("%b %d, %Y"):
            wrong.append(f"naturalday {day!r}")
    for _ in range(300):
        zone = rng.choice(_ZONES[1:])
        value = datetime(
            rng.randint(1000, 9999), rng.randint(1, 12), rng.randint(1, 28),
            rng.randint(0, 23), rng.randint(0, 59), tzinfo=zone,
        )  # fmt: skip
        if format_date(value, "O") != value.strftime("%z"):
            wrong.append(f"O {value!r}")
        if format_date(value, "T") != value.strftime("%Z"):
            wrong.append(f"T {value!r}")
        stamp = format_release_stamp(value)
        utc = value.astimezone(UTC)
        if stamp != f"{utc.strftime('%Y%m%d%H%M%S')}{utc.microsecond // 1000:03d}":
            wrong.append(f"stamp {value!r}")
        display = release_stamp_display(stamp)
        parsed = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S")
        if display != f"{parsed.strftime('%Y-%m-%d %H:%M:%S')}.{stamp[14:]}Z":
            wrong.append(f"display {stamp!r}")
    check(
        "naturalday, the O and T characters and the release stamp render what "
        "their strftime expressions rendered",
        wrong == [],
        "; ".join(wrong[:3]),
    )
    check(
        "a naive datetime's O and T are empty",
        format_date(datetime(2026, 1, 1), "OT") == "",
    )


def main() -> bool:
    check_every_directive_matches_format()
    check_the_longest_output_fits()
    check_the_text_round_trips()
    check_what_it_declines_still_answers_as_format()
    check_the_moved_paths_render_what_strftime_rendered()
    return finish()


if __name__ == "__main__":
    run_main(main)
