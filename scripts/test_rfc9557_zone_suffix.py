"""A ZoneInfo datetime is written with its RFC 9557 zone name and read back as that zone.

# hyper-test: unit

Run: uv run hyper-test rfc9557_zone_suffix

What was wrong
--------------
Every platform datetime writer wrote ``isoformat()``: for a datetime whose
``tzinfo`` is a ``zoneinfo.ZoneInfo`` that is the wall time and the UTC offset
(``2024-11-03T01:30:00-05:00``). The instant survived, the zone did not — every
reader handed back a fixed-offset datetime, so arithmetic across a DST change,
``astimezone`` display and the ``fold`` of a repeated hour all silently
changed meaning after one trip through JSON, a REST field or a fixture.

What the platform does now
--------------------------
``coercion.format_datetime`` — and, byte for byte, the native writer in every
mode that writes a datetime — appends the RFC 9557 suffix naming the zone:
``2024-11-03T01:30:00-05:00[America/New_York]``. ``coercion.parse_datetime``
(behind model validation, REST ``DateTimeField``, fixtures, forms and the
admin) reads the suffix back to that ``ZoneInfo`` and uses the written offset
to choose the ``fold``. An offset the zone never has at that wall time, an
unknown zone, and a suffix with no offset in front of it (naive or date-only
text) are refused by name. Naive and fixed-offset datetimes are unchanged.

What this proves
----------------
Both folds of a repeated hour and both folds of a skipped hour come back as
the same wall time, fold, offset and zone through every writer/reader pair;
the parser's refusals each name what is wrong; the writers agree on the
bytes; a keyless ZoneInfo is refused by the Python and native writers alike.

Peak RSS: under 60 MB — every value is a few bytes.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import pathlib
import zoneinfo
from collections.abc import Callable

from hyperdjango.admin.utils import _coerce_value
from hyperdjango.fixtures import _deserialize_value, _serialize_value
from hyperdjango.forms import DateTimeField as FormDateTimeField
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.rest import DateTimeField
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.roundtrip import difference
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.coercion import (
    ZoneSuffixError,
    format_datetime,
    parse_datetime,
)
from hyperdjango.validation.core.validator import ValidationErrors

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
FIXED = dt.timezone(dt.timedelta(hours=-5))

# The repeated hour (01:00-02:00 on 2024-11-03 happens twice in New York) and
# the skipped one (02:00-03:00 on 2024-03-10 never happens): each fold names a
# different offset, so each must come back as itself.
ZONED: tuple[tuple[str, dt.datetime, str], ...] = (
    (
        "repeated hour, first (fold=0)",
        dt.datetime(2024, 11, 3, 1, 30, tzinfo=NEW_YORK),
        "2024-11-03T01:30:00-04:00[America/New_York]",
    ),
    (
        "repeated hour, second (fold=1)",
        dt.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=NEW_YORK),
        "2024-11-03T01:30:00-05:00[America/New_York]",
    ),
    (
        "skipped hour, fold=0",
        dt.datetime(2024, 3, 10, 2, 30, tzinfo=NEW_YORK),
        "2024-03-10T02:30:00-05:00[America/New_York]",
    ),
    (
        "skipped hour, fold=1",
        dt.datetime(2024, 3, 10, 2, 30, fold=1, tzinfo=NEW_YORK),
        "2024-03-10T02:30:00-04:00[America/New_York]",
    ),
    (
        "an ordinary summer time with microseconds",
        dt.datetime(2024, 7, 4, 12, 0, 0, 5, tzinfo=NEW_YORK),
        "2024-07-04T12:00:00.000005-04:00[America/New_York]",
    ),
    (
        "UTC as a ZoneInfo",
        dt.datetime(2024, 1, 1, tzinfo=zoneinfo.ZoneInfo("UTC")),
        "2024-01-01T00:00:00+00:00[UTC]",
    ),
)


class DatetimeBox(BaseModel):
    value: dt.datetime


def _same(want: dt.datetime, got: dt.datetime | None) -> str | None:
    """None when ``got`` is ``want``: wall time, offset, zone key and fold."""
    if not isinstance(got, dt.datetime):
        return f"got {type(got).__name__}: {got!r}"
    return difference(want, got)


def test_the_writer_names_the_zone() -> None:
    for name, value, text in ZONED:
        got = format_datetime(value)
        check(f"format_datetime, {name}: {text}", got == text, got)
    naive = dt.datetime(2024, 11, 3, 1, 30)
    fixed = dt.datetime(2024, 11, 3, 1, 30, tzinfo=FIXED)
    check(
        "a naive datetime is its isoformat unchanged",
        format_datetime(naive) == naive.isoformat(),
    )
    check(
        "a fixed-offset datetime is its isoformat unchanged",
        format_datetime(fixed) == fixed.isoformat(),
    )


def test_every_reader_gives_back_the_zone_and_the_fold() -> None:
    rest = DateTimeField()
    form = FormDateTimeField()
    readers: tuple[tuple[str, Callable[[str], dt.datetime | None]], ...] = (
        ("parse_datetime", parse_datetime),
        ("model validation", lambda t: DatetimeBox(value=t).value),
        ("REST DateTimeField", rest.to_internal_value),
        ("fixtures", lambda t: _deserialize_value(t, "datetime")),
        ("forms DateTimeField", form.clean),
        ("admin form coercion", lambda t: _coerce_value(t, dt.datetime)),
    )
    for name, value, text in ZONED:
        for reader_name, reader in readers:
            got = reader(text)
            diff = _same(value, got)
            check(f"{reader_name} reads back {name}", diff is None, diff or "")


def test_every_writer_round_trips_through_its_own_reader() -> None:
    rest = DateTimeField()
    for name, value, text in ZONED:
        wire = fast_json_loads(fast_json_dumps({"v": value}))["v"]
        check(f"fast_json_dumps writes {name} as {text}", wire == text, repr(wire))
        box = DatetimeBox(value=value)
        native = box.model_dump_json()
        indented = box.model_dump_json(indent=1)
        check(
            f"model_dump_json (native) writes {name} with its zone",
            json.loads(native)["value"] == text,
            native,
        )
        check(
            f"model_dump_json(indent) writes {name} with its zone",
            json.loads(indented)["value"] == text,
            indented,
        )
        for label, document in (("native", native), ("indent", indented)):
            diff = _same(value, DatetimeBox.model_validate_json(document).value)
            check(
                f"model_validate_json ({label}) restores {name}",
                diff is None,
                diff or "",
            )
        served = rest.to_representation(value)
        check(
            f"REST DateTimeField serves {name} as {text}", served == text, repr(served)
        )
        dumped = _serialize_value(value)
        check(f"fixtures dump {name} as {text}", dumped == text, repr(dumped))


def _refusal(text: str) -> str | None:
    try:
        got = parse_datetime(text)
    except ZoneSuffixError as exc:
        return str(exc)
    except ValueError as exc:
        return f"ValueError: {exc}"
    return f"UNREFUSED {got!r}"


def test_the_parser_refuses_by_name() -> None:
    cases: tuple[tuple[str, str, str], ...] = (
        (
            "an offset New York never has at that wall time",
            "2024-11-03T01:30:00-06:00[America/New_York]",
            "is never at UTC offset -06:00",
        ),
        (
            "a summer offset in winter",
            "2024-01-15T12:00:00-04:00[America/New_York]",
            "is never at UTC offset -04:00",
        ),
        (
            "an unknown zone key",
            "2024-01-01T00:00:00+00:00[Mars/Olympus_Mons]",
            "Unknown time zone 'Mars/Olympus_Mons'",
        ),
        (
            "a zone key that climbs out of the zone database",
            "2024-01-01T00:00:00+00:00[../../etc/passwd]",
            "Unknown time zone",
        ),
        (
            "an empty zone key",
            "2024-01-01T00:00:00+00:00[]",
            "Unknown time zone",
        ),
        (
            "a suffix on a naive datetime",
            "2024-11-03T01:30:00[America/New_York]",
            "needs the UTC offset",
        ),
        (
            "a suffix on a date",
            "2024-11-03[America/New_York]",
            "needs the UTC offset",
        ),
    )
    for name, text, reason in cases:
        got = _refusal(text)
        check(
            f"parse_datetime refuses {name}, saying why",
            got is not None and not got.startswith("UNREFUSED") and reason in got,
            got or "no refusal",
        )
    got = _refusal("2024-01-01T00:00:00+00:00America/New_York]")
    check(
        "a bracket with no opening bracket is invalid ISO text",
        got is not None and got.startswith("ValueError: Invalid ISO 8601"),
        got or "no refusal",
    )
    rest = DateTimeField()
    try:
        rest.to_internal_value("2024-11-03T01:30:00-06:00[America/New_York]")
    except ValueError as exc:
        check("REST DateTimeField refuses a mismatched offset", "-06:00" in str(exc))
    else:
        check("REST DateTimeField refuses a mismatched offset", False)
    try:
        DatetimeBox(value="2024-11-03T01:30:00-06:00[America/New_York]")
    except ValidationErrors as exc:
        check(
            "model validation refuses a mismatched offset, naming the zone",
            "America/New_York is never at UTC offset -06:00" in str(exc),
            str(exc),
        )
    else:
        check("model validation refuses a mismatched offset", False)


def _keyless_zone() -> zoneinfo.ZoneInfo | None:
    for root in zoneinfo.TZPATH:
        path = pathlib.Path(root) / "America" / "New_York"
        if path.is_file():
            return zoneinfo.ZoneInfo.from_file(io.BytesIO(path.read_bytes()))
    return None


def test_a_zone_with_no_key_is_refused_by_every_writer() -> None:
    zone = _keyless_zone()
    check("the host zone database has America/New_York", zone is not None)
    if zone is None:
        return
    value = dt.datetime(2024, 11, 3, 1, 30, tzinfo=zone)
    writers: tuple[tuple[str, Callable[[dt.datetime], str | bytes]], ...] = (
        ("format_datetime", format_datetime),
        ("fast_json_dumps", fast_json_dumps),
        ("model_dump_json (native)", lambda v: DatetimeBox(value=v).model_dump_json()),
        (
            "model_dump_json(indent)",
            lambda v: DatetimeBox(value=v).model_dump_json(indent=1),
        ),
    )
    for name, writer in writers:
        try:
            got = writer(value)
        except ValueError as exc:
            check(
                f"{name} refuses a keyless ZoneInfo by name",
                "has no zone name to write" in str(exc),
                str(exc),
            )
            continue
        check(f"{name} refuses a keyless ZoneInfo", False, f"wrote {got!r}")


def main() -> bool:
    test_the_writer_names_the_zone()
    test_every_reader_gives_back_the_zone_and_the_fold()
    test_every_writer_round_trips_through_its_own_reader()
    test_the_parser_refuses_by_name()
    test_a_zone_with_no_key_is_refused_by_every_writer()
    return finish()


if __name__ == "__main__":
    run_main(main)
