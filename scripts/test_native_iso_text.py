"""The Python writers format datetimes natively, byte for byte.

# hyper-test: unit

Run: uv run hyper-test native_iso_text

What was wrong
--------------
``coercion.format_datetime`` / ``format_time`` — the writers behind every
``model_dump(mode="json")``, every REST datetime field, every fixture and the
organizations API — and the date branch of the model and serializer writers
called ``value.isoformat()``. CPython's ``isoformat`` formats each number
through libc ``sprintf``, which takes the process-wide locale lock, and asks an
aware value's tzinfo for its offset by a name it builds per call: formatting
aware UTC datetimes ran at 10 % of the machine's no-shared-state control across
twenty-four threads (0.66x of ONE thread), a model with two timestamps and a
date written as its JSON form at 27 %. The native JSON writer had already
stopped calling ``isoformat`` for the same reason (``time_ops.isoformatNative``).

The fix: ``_iso_text`` (``zig/src/json_writer.zig``) writes an exact
``datetime``, ``date`` or ``time`` itself and applies the zone rules the Python
functions applied — a ``ZoneInfo`` datetime gets its RFC 9557 ``[key]``
suffix, a keyless ``ZoneInfo``, a foreign tzinfo and a time in a ``ZoneInfo``
zone are refused with the same text — asking a subclass, or a tzinfo that
raises, through the value's own ``isoformat()``. ``format_datetime``,
``format_time`` and the new ``format_date`` are that call.

What this proves
----------------
Every answer against the Python implementation it replaced, kept below as the
oracle: naive and aware datetimes, UTC, fixed offsets east and west with
seconds and microseconds, zero and non-zero microseconds, years 1, 999 and
9999, ``fold=1``, ``ZoneInfo`` datetimes on both sides of spring-forward and
fall-back in New York, a repeated wall time with each fold, a half-hour DST
zone (Lord Howe) and a non-hour standard offset (Kolkata, Kathmandu); times
naive and fixed-offset; dates. Every ``ZoneInfo`` text reads back through
``parse_datetime`` to an equal datetime with the same zone and fold. The
refusals keep their exception type and text: a keyless zone, a foreign tzinfo
on a datetime and on a time, a ``ZoneInfo`` time. A subclass is written by its
own ``isoformat``; a tzinfo whose ``utcoffset`` raises raises the same
exception; a non-datetime is a ``TypeError``. The model writer's date field and
the native JSON writer agree with ``format_*`` for every value.

Measured peak RSS: a few hundred small values, one thread; well under 100 MB.
"""

import datetime
import json
import zoneinfo
from pathlib import Path

from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.coercion import (
    format_date,
    format_datetime,
    format_time,
    parse_datetime,
)

UTC = datetime.UTC
NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
LORD_HOWE = zoneinfo.ZoneInfo("Australia/Lord_Howe")
KOLKATA = zoneinfo.ZoneInfo("Asia/Kolkata")
KATHMANDU = zoneinfo.ZoneInfo("Asia/Kathmandu")

ZONED_TIME = (
    "a time in a ZoneInfo zone has no UTC offset without a date, so its zone "
    "cannot be written; use a datetime, or a fixed-offset datetime.timezone"
)


def _foreign(what: str, tz: datetime.tzinfo) -> str:
    remedy = (
        "convert it to a zoneinfo.ZoneInfo (or a fixed-offset datetime.timezone)"
        if what == "datetime"
        else "give it a fixed-offset datetime.timezone"
    )
    return (
        f"a {what} whose tzinfo is {type(tz).__name__} has no zone name the "
        f"platform reads back; {remedy}"
    )


def oracle_datetime(value: datetime.datetime) -> str:
    """``format_datetime`` as it was written in Python."""
    text = value.isoformat()
    tz = value.tzinfo
    if tz is None or type(tz) is datetime.timezone:
        return text
    if isinstance(tz, zoneinfo.ZoneInfo):
        if tz.key is None:
            raise ValueError(
                "a datetime whose ZoneInfo has no key (it was built from a file) "
                "has no zone name to write"
            )
        return f"{text}[{tz.key}]"
    raise ValueError(_foreign("datetime", tz))


def oracle_time(value: datetime.time) -> str:
    """``format_time`` as it was written in Python."""
    tz = value.tzinfo
    if tz is None or type(tz) is datetime.timezone:
        return value.isoformat()
    if isinstance(tz, zoneinfo.ZoneInfo):
        raise ValueError(ZONED_TIME)
    raise ValueError(_foreign("time", tz))


def _outcome(fn, value) -> tuple[str, str]:
    try:
        return ("ok", fn(value))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the outcome under test IS the exception's type and text.
        return (type(exc).__name__, str(exc))


def _fixed_offsets() -> list[datetime.timezone]:
    return [
        UTC,
        datetime.timezone(datetime.timedelta(hours=5, minutes=30)),
        datetime.timezone(-datetime.timedelta(hours=9, minutes=45)),
        datetime.timezone(datetime.timedelta(hours=1, seconds=7)),
        datetime.timezone(-datetime.timedelta(seconds=1, microseconds=250)),
        datetime.timezone(
            datetime.timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)
        ),
    ]


def _datetimes() -> list[datetime.datetime]:
    out: list[datetime.datetime] = []
    for year in (1, 999, 2026, 9999):
        for micro in (0, 7, 999999):
            base = datetime.datetime(year, 12 if year == 9999 else 3, 9, 1, 2, 3, micro)
            out.append(base)
            out.append(base.replace(fold=1))
            for tz in _fixed_offsets():
                out.append(base.replace(tzinfo=tz))
    # Spring forward (02:00 → 03:00) and fall back (02:00 → 01:00) in New York,
    # each side of the transition, and the repeated hour with both folds.
    for moment in (
        datetime.datetime(2024, 3, 10, 1, 59, 59, 999999),
        datetime.datetime(2024, 3, 10, 2, 30),
        datetime.datetime(2024, 3, 10, 3, 0),
        datetime.datetime(2024, 11, 3, 0, 59, 59),
        datetime.datetime(2024, 11, 3, 1, 30),
        datetime.datetime(2024, 11, 3, 1, 30, fold=1),
        datetime.datetime(2024, 11, 3, 2, 0),
        datetime.datetime(1883, 11, 18, 12, 3, 58),
        datetime.datetime(2300, 7, 1, 12, 0),
    ):
        out.append(moment.replace(tzinfo=NEW_YORK))
    # Lord Howe moves half an hour; Kolkata and Kathmandu sit off the hour.
    for moment in (
        datetime.datetime(2024, 4, 7, 1, 45),
        datetime.datetime(2024, 4, 7, 1, 45, fold=1),
        datetime.datetime(2024, 10, 6, 2, 15),
    ):
        out.append(moment.replace(tzinfo=LORD_HOWE))
    out.append(datetime.datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=KOLKATA))
    out.append(datetime.datetime(1985, 12, 31, 23, 59, tzinfo=KATHMANDU))
    return out


def _in_gap(value: datetime.datetime) -> bool:
    """Is this wall time one the zone skips (its instant maps to another wall)?"""
    tz = value.tzinfo
    wall = value.replace(tzinfo=None)
    return value.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != wall


def check_datetimes() -> None:
    mismatched: list[str] = []
    unreadable: list[str] = []
    for value in _datetimes():
        want = _outcome(oracle_datetime, value)
        got = _outcome(format_datetime, value)
        if got != want:
            mismatched.append(f"{value!r}: {got} != {want}")
            continue
        # A wall time the spring-forward gap skips never occurs, so it has no
        # instant to read back to; every other zoned text must read back.
        if isinstance(value.tzinfo, zoneinfo.ZoneInfo) and not _in_gap(value):
            try:
                back = parse_datetime(got[1])
            except ValueError as exc:
                unreadable.append(f"{got[1]} -> {exc}")
                continue
            if not (
                back == value
                and back.tzinfo is value.tzinfo
                and back.fold == value.fold
                and back.utcoffset() == value.utcoffset()
            ):
                unreadable.append(f"{got[1]} -> {back!r}")
        # The native JSON writer and this writer agree on every value.
        if fast_json_dumps(value) != json.dumps(got[1]).encode():
            mismatched.append(f"{value!r}: json writer {fast_json_dumps(value)!r}")
    check(
        "format_datetime: every value is its Python text",
        not mismatched,
        "\n".join(mismatched[:10]),
    )
    check(
        "format_datetime: every zoned text reads back to the same datetime",
        not unreadable,
        "\n".join(unreadable[:10]),
    )


def check_times_and_dates() -> None:
    mismatched: list[str] = []
    for micro in (0, 5, 999999):
        base = datetime.time(23, 59, 58, micro)
        for value in [
            base,
            base.replace(fold=1),
            *(base.replace(tzinfo=tz) for tz in _fixed_offsets()),
        ]:
            want = _outcome(oracle_time, value)
            got = _outcome(format_time, value)
            if got != want:
                mismatched.append(f"{value!r}: {got} != {want}")
    check(
        "format_time: every value is its Python text",
        not mismatched,
        "\n".join(mismatched),
    )
    dates = [
        datetime.date(1, 1, 1),
        datetime.date(999, 2, 3),
        datetime.date(9999, 12, 31),
    ]
    check(
        "format_date: a date is its isoformat()",
        [format_date(d) for d in dates] == [d.isoformat() for d in dates],
        repr([format_date(d) for d in dates]),
    )


class _Foreign(datetime.tzinfo):
    def utcoffset(self, dt):
        return datetime.timedelta(hours=2)

    def dst(self, dt):
        return datetime.timedelta(0)

    def tzname(self, dt):
        return "FOREIGN"


class _Raising(datetime.tzinfo):
    def utcoffset(self, dt):
        raise LookupError("offset unavailable")

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return None


class _Stamp(datetime.datetime):
    def isoformat(self, sep="T", timespec="auto"):
        return "custom-" + super().isoformat(sep, timespec)


def _keyless_zone() -> zoneinfo.ZoneInfo:
    """A ``ZoneInfo`` built from a file, which has no key."""
    for root in zoneinfo.TZPATH:
        path = Path(root) / "Europe" / "Paris"
        if path.is_file():
            with path.open("rb") as fh:
                return zoneinfo.ZoneInfo.from_file(fh)
    raise RuntimeError(f"no Europe/Paris under TZPATH {zoneinfo.TZPATH}")


def check_refusals_and_subclasses() -> None:
    keyless = _keyless_zone()
    cases: list[tuple[str, object, tuple[str, str]]] = [
        (
            "a keyless ZoneInfo is refused",
            datetime.datetime(2026, 1, 1, tzinfo=keyless),
            _outcome(oracle_datetime, datetime.datetime(2026, 1, 1, tzinfo=keyless)),
        ),
        (
            "a foreign tzinfo on a datetime is refused",
            datetime.datetime(2026, 1, 1, tzinfo=_Foreign()),
            ("ValueError", _foreign("datetime", _Foreign())),
        ),
        (
            "a raising tzinfo raises its own exception",
            datetime.datetime(2026, 1, 1, tzinfo=_Raising()),
            ("LookupError", "offset unavailable"),
        ),
        (
            "a subclass is written by its own isoformat",
            _Stamp(2026, 1, 2, 3, 4, 5, tzinfo=NEW_YORK),
            ("ok", "custom-2026-01-02T03:04:05-05:00[America/New_York]"),
        ),
    ]
    for name, value, want in cases:
        got = _outcome(format_datetime, value)
        check(f"format_datetime: {name}", got == want, f"{got} != {want}")
    check(
        "format_time: a ZoneInfo time is refused",
        _outcome(format_time, datetime.time(1, 2, tzinfo=NEW_YORK))
        == ("ValueError", ZONED_TIME),
    )
    check(
        "format_time: a foreign tzinfo on a time is refused",
        _outcome(format_time, datetime.time(1, 2, tzinfo=_Foreign()))
        == ("ValueError", _foreign("time", _Foreign())),
    )
    check(
        "format_datetime: a value that is not a datetime is a TypeError",
        _outcome(format_datetime, "2026-01-01")[0] == "TypeError",
    )


class _Row(BaseModel):
    at: datetime.datetime
    zoned: datetime.datetime
    day: datetime.date
    clock: datetime.time


def check_model_dump() -> None:
    row = _Row(
        at=datetime.datetime(2026, 9, 25, 12, 0, 0, 123456, tzinfo=UTC),
        zoned=datetime.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=NEW_YORK),
        day=datetime.date(2026, 9, 25),
        clock=datetime.time(8, 30, 0, 5),
    )
    dumped = row.model_dump(mode="json")
    check(
        "model_dump(mode='json'): each datetime value is its Python text",
        dumped
        == {
            "at": "2026-09-25T12:00:00.123456+00:00",
            "zoned": "2024-11-03T01:30:00-05:00[America/New_York]",
            "day": "2026-09-25",
            "clock": "08:30:00.000005",
        },
        repr(dumped),
    )
    check(
        "model_dump(mode='json'): the dump reads back to the same model",
        _Row.model_validate(dumped) == row,
        repr(dumped),
    )


def main() -> bool:
    check_datetimes()
    check_times_and_dates()
    check_refusals_and_subclasses()
    check_model_dump()
    return finish()


if __name__ == "__main__":
    run_main(main)
