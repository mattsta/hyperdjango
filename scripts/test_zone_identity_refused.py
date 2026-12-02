"""A zone ISO text cannot carry is refused by name by every writer, never dropped.

# hyper-test: unit

Run: uv run hyper-test zone_identity_refused

What was wrong
--------------
Two ways a written datetime or time came back with a different tzinfo, with
nothing to say so:

* A ``datetime.time`` whose tzinfo is a ``zoneinfo.ZoneInfo``: a time has no
  date, so the zone has no UTC offset at it, and ``isoformat()`` writes none.
  Every writer (the native JSON writer, ``BaseModel._serialize_for_json``,
  REST ``TimeField``, fixtures) wrote the bare wall time, which reads back
  NAIVE — the zone silently gone.
* A datetime (or time) whose tzinfo is neither ``datetime.timezone`` nor
  ``ZoneInfo`` — pytz, dateutil, any hand-written ``tzinfo`` class: its
  ``isoformat()`` is the fixed offset it answers with, which reads back as a
  ``datetime.timezone`` — a different tzinfo, and its zone rules (DST) lost.

What the platform does now
--------------------------
``coercion.format_datetime`` and the new ``coercion.format_time`` — and, with
the same text, the native writer's isoformat branch in every mode — refuse
both with a ValueError that names the problem: a ZoneInfo time says to use a
datetime or a fixed offset; a foreign tzinfo names its class and says to
convert to ZoneInfo. Naive values, fixed-offset values and ZoneInfo datetimes
are written as before.

What this proves
----------------
Each refused value is refused with the exact text by fast_json_dumps (the
response writer), model_dump_json on the native writer and on the indent
path, model_dump(mode="json"), REST DateTimeField/TimeField, fixtures and the
Django serializer bridge; each value still written comes back equal, tzinfo
class included. The foreign tzinfo is a minimal ``tzinfo`` subclass defined
here (the platform takes no pytz or dateutil dependency).

Peak RSS: 139-156 MB measured (the Django serializer bridge imports Django).
"""

from __future__ import annotations

import datetime as dt
import json
import zoneinfo
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango.fixtures import _serialize_value
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.rest import DateTimeField, TimeField
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.coercion import format_datetime, format_time
from hyperdjango.validation.serializers import HyperSerializer

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
FIXED = dt.timezone(dt.timedelta(hours=5, minutes=30))


class Eastern(dt.tzinfo):
    """A hand-written zone: -05:00 in winter, as pytz or dateutil would be."""

    def utcoffset(self, when: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(hours=-5)

    def dst(self, when: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(0)

    def tzname(self, when: dt.datetime | None) -> str:
        return "EST"


ZONED_TIME = (
    "a time in a ZoneInfo zone has no UTC offset without a date, so its zone "
    "cannot be written; use a datetime, or a fixed-offset datetime.timezone"
)
FOREIGN_DATETIME = (
    "a datetime whose tzinfo is Eastern has no zone name the platform reads "
    "back; convert it to a zoneinfo.ZoneInfo (or a fixed-offset datetime.timezone)"
)
FOREIGN_TIME = (
    "a time whose tzinfo is Eastern has no zone name the platform reads back; "
    "give it a fixed-offset datetime.timezone"
)


class TimeBox(BaseModel):
    value: dt.time


class DatetimeBox(BaseModel):
    value: dt.datetime


class AnyBox(BaseModel):
    value: dict


class TimeBridge(HyperSerializer):
    """The Django serializer bridge's instance writer, over one attribute."""

    _field_names = ["value"]


@dataclass(slots=True)
class Holder:
    """An instance the bridge reads the attribute from."""

    value: dt.datetime | dt.time


type Moment = dt.datetime | dt.time
type Writer = Callable[[Moment], str | bytes | dict[str, str] | None]


def _box_for(value: Moment) -> type[BaseModel]:
    return DatetimeBox if isinstance(value, dt.datetime) else TimeBox


def _writers() -> tuple[tuple[str, Writer], ...]:
    rest_dt = DateTimeField()
    rest_time = TimeField()
    return (
        (
            "coercion",
            lambda v: (
                format_datetime(v) if isinstance(v, dt.datetime) else format_time(v)
            ),
        ),
        ("fast_json_dumps", lambda v: fast_json_dumps({"v": v})),
        ("model_dump_json (native)", lambda v: _box_for(v)(value=v).model_dump_json()),
        (
            "model_dump_json(indent)",
            lambda v: _box_for(v)(value=v).model_dump_json(indent=1),
        ),
        (
            "model_dump(mode=json)",
            lambda v: json.dumps(_box_for(v)(value=v).model_dump(mode="json")),
        ),
        (
            "model_dump_json, untyped container",
            lambda v: AnyBox(value={"v": v}).model_dump_json(),
        ),
        (
            "REST field",
            lambda v: (
                rest_dt.to_representation(v)
                if isinstance(v, dt.datetime)
                else rest_time.to_representation(v)
            ),
        ),
        ("fixtures", lambda v: str(_serialize_value(v))),
        (
            "Django serializer bridge",
            lambda v: TimeBridge()._serialize_instance(Holder(v)),
        ),
    )


def _refusal(write: Writer, value: Moment) -> str:
    try:
        got = write(value)
    except ValueError as exc:
        return str(exc)
    return f"WROTE {got!r}"


REFUSED: tuple[tuple[str, Moment, str], ...] = (
    ("a time in a ZoneInfo zone", dt.time(1, 30, tzinfo=NEW_YORK), ZONED_TIME),
    (
        "a time in UTC as a ZoneInfo",
        dt.time(0, 0, tzinfo=zoneinfo.ZoneInfo("UTC")),
        ZONED_TIME,
    ),
    (
        "a datetime in a hand-written zone",
        dt.datetime(2024, 1, 15, 12, 0, tzinfo=Eastern()),
        FOREIGN_DATETIME,
    ),
    ("a time in a hand-written zone", dt.time(12, 0, tzinfo=Eastern()), FOREIGN_TIME),
)


def test_every_writer_refuses_a_zone_it_cannot_carry() -> None:
    for name, value, message in REFUSED:
        for label, write in _writers():
            got = _refusal(write, value)
            # A model's writers name the field the value sits in.
            check(
                f"{label} refuses {name} by name",
                got == message or got.endswith(f": {message}"),
                got,
            )


KEPT: tuple[tuple[str, Moment, str], ...] = (
    ("a naive time", dt.time(12, 0, 0, 5), "12:00:00.000005"),
    ("a fixed-offset time", dt.time(12, 0, tzinfo=FIXED), "12:00:00+05:30"),
    ("a naive datetime", dt.datetime(2024, 1, 15, 12, 0), "2024-01-15T12:00:00"),
    (
        "a fixed-offset datetime",
        dt.datetime(2024, 1, 15, 12, 0, tzinfo=FIXED),
        "2024-01-15T12:00:00+05:30",
    ),
    (
        "a ZoneInfo datetime",
        dt.datetime(2024, 1, 15, 12, 0, tzinfo=NEW_YORK),
        "2024-01-15T12:00:00-05:00[America/New_York]",
    ),
)


def test_what_text_carries_is_written_and_comes_back() -> None:
    for name, value, text in KEPT:
        wire = fast_json_loads(fast_json_dumps({"v": value}))["v"]
        check(f"fast_json_dumps writes {name} as {text}", wire == text, repr(wire))
        box = _box_for(value)
        for label, document in (
            ("native", box(value=value).model_dump_json()),
            ("indent", box(value=value).model_dump_json(indent=1)),
        ):
            back = box.model_validate_json(document).value
            check(
                f"model_dump_json ({label}) → model_validate_json restores {name}",
                back == value
                and type(back.tzinfo) is type(value.tzinfo)
                and back.utcoffset() == value.utcoffset(),
                f"{back!r} from {document}",
            )


def main() -> bool:
    test_every_writer_refuses_a_zone_it_cannot_carry()
    test_what_text_carries_is_written_and_comes_back()
    return finish()


if __name__ == "__main__":
    run_main(main)
