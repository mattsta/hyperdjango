"""The native JSON writer on the values it names by attribute.

A response body is mostly strings, numbers, dicts and lists, which the writer
recognises by C type check. Everything else it recognises by asking the value
for an attribute: ``isoformat`` for a datetime, a date or a time, ``_value_``
for an enum member, ``model_dump`` for a model or a ``SessionUser``, and
``key`` for the zone of a ``ZoneInfo`` datetime. Those questions run once per
VALUE, so an API returning a page of rows with a status enum and two
timestamps asks them a hundred and fifty times per response.

The name the question is asked with decides whether it scales. A name built
from a C string per call is a new, non-interned object: the type attribute
cache is keyed on interned names, so every such lookup misses it and walks
the class's MRO the slow way, which on the free-threaded build serialises the
threads doing it. A class attribute read by a fresh name measured 9 % of the
machine's control across twenty-four threads, by an interned name 103 %. These
rows hold the writer's per-value lookups at width.

Two rows found more than the name. A datetime was written by CALLING
``isoformat()``, which formats through libc ``sprintf`` (a process-wide locale
lock) and asks the tzinfo for its offset by a fresh name inside CPython; the
writer now formats an exact datetime, date or time itself. And a class's
``model_dump`` found by any lookup takes a reference on the one function every
thread shares, so the writer calls it by ``PyObject_VectorcallMethod`` and
remembers per thread, keyed on the class's version tag, whether the class
defines it. What ``json_dumps_zoned_datetime`` and ``format_datetime_zoned``
still share is the ``ZoneInfo`` itself: its ``utcoffset`` hands back a new
reference to a timedelta the zone owns, so every thread writing that zone
counts on the same object. That is their measured ceiling, not a queue item:
a sample at twenty-four threads puts the zone's ``Py_NewRef`` and the shared
release on top, the zone's ``key`` read under a tenth of them, and no correct
design avoids the call (``time_ops.tzinfoOffset`` says why).

The ``format_datetime_*`` and ``model_dump_json_datetimes`` rows hold the
Python writers (``coercion.format_datetime``, ``model_dump(mode="json")``),
which called ``isoformat()`` — libc ``sprintf`` and its locale lock — until
they were routed through the same native formatter.

Every thread builds its own values, as a request does. The one exception is
where production shares: an enum member is a class attribute every request
serialises the same object of, so ``json_dumps_enum_heavy`` hands every thread
the same members, and ``json_dumps_enum_heavy_pinned`` pins them so the pair
separates the member's own reference count from the writer's lookup. A
``ZoneInfo`` is cached per key by the standard library, so the zoned row shares
its zone the same way production does.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.fields import DurationField
from hyperdjango.immortal import pin_class
from hyperdjango.native import fast_json_dumps
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.coercion import format_datetime, format_duration

_COVERS = ("hyperdjango/native/__init__.py", "zig/src/json_writer.zig")
_COERCION_COVERS = ("hyperdjango/validation/core/coercion.py",)

#: Values per payload. Twenty-four is a page of rows' worth of one column: large
#: enough that the per-value lookups are the call, small enough to stay in the
#: per-request regime rather than a bulk export.
_VALUES = 24


class _Status(Enum):
    """A plain (non-str, non-int) enum, the shape that reaches ``_value_``.

    A ``StrEnum`` or ``IntEnum`` member is written by the str/int check
    before any attribute is asked, so it would not measure the lookup.
    """

    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class _PinnedStatus(Enum):
    """The same enum with its class — and through ``_member_map_`` its members
    and their values — pinned, so the member reference count is off the loop."""

    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


pin_class(_PinnedStatus)

_STATUS_MEMBERS = tuple(_Status)
_PINNED_MEMBERS = tuple(_PinnedStatus)

_NEW_YORK = ZoneInfo("America/New_York")


@dataclass(slots=True)
class _Principal:
    """An object that answers ``model_dump()`` without being a platform model —
    the shape of ``SessionUser`` and of any application dataclass that opts in
    to the protocol."""

    id: int
    username: str
    is_staff: bool

    def model_dump(self) -> dict[str, int | str | bool]:
        return {"id": self.id, "username": self.username, "is_staff": self.is_staff}


pin_class(_Principal)


class _Article(BaseModel):
    """A platform model, written as its own JSON form (``model_dump(mode="json")``)."""

    id: int
    title: str
    rating: float


class _Stamped(BaseModel):
    """A platform model carrying the two timestamps every ORM row has and a
    date, written as its own JSON form (``model_dump(mode="json")``) — the
    Python writer, which formats each through ``coercion.format_datetime``."""

    id: int
    created_at: datetime
    updated_at: datetime
    day: date


def make_enum_heavy(_index: int) -> Callable[[int], None]:
    document = {own_str(f"row_{i}"): _STATUS_MEMBERS[i % 3] for i in range(_VALUES)}
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(document)

    return work


def make_enum_heavy_pinned(_index: int) -> Callable[[int], None]:
    document = {own_str(f"row_{i}"): _PINNED_MEMBERS[i % 3] for i in range(_VALUES)}
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(document)

    return work


def make_datetime_heavy(index: int) -> Callable[[int], None]:
    """Aware UTC datetimes and dates, each this thread's own object."""
    base = datetime(2026, 9, 25, 12, 0, 0, 123456, tzinfo=UTC) + timedelta(
        seconds=index
    )
    values: list[datetime | date] = []
    for i in range(_VALUES):
        moment = base + timedelta(minutes=i)
        values.append(moment if i % 3 else moment.date())
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(values)

    return work


def make_zoned_datetime(index: int) -> Callable[[int], None]:
    """Datetimes in a ``ZoneInfo`` zone: each carries its RFC 9557 suffix,
    which the writer reads from the zone's ``key``."""
    base = datetime(2026, 9, 25, 12, 0, 0, tzinfo=_NEW_YORK) + timedelta(seconds=index)
    values = [base + timedelta(minutes=i) for i in range(_VALUES)]
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(values)

    return work


def make_model_dump_protocol(index: int) -> Callable[[int], None]:
    values = [
        _Principal(
            id=index * 100 + i, username=own_str(f"user{i}"), is_staff=bool(i % 2)
        )
        for i in range(8)
    ]
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(values)

    return work


def make_platform_model(index: int) -> Callable[[int], None]:
    values = [
        _Article(id=index * 100 + i, title=own_str(f"title {i}"), rating=4.5)
        for i in range(4)
    ]
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(values)

    return work


def make_format_datetime_utc(index: int) -> Callable[[int], None]:
    """``coercion.format_datetime`` on aware UTC datetimes, this thread's own."""
    base = datetime(2026, 9, 25, 12, 0, 0, 123456, tzinfo=UTC) + timedelta(
        seconds=index
    )
    values = [base + timedelta(minutes=i) for i in range(_VALUES)]
    fmt = format_datetime

    def work(_i: int) -> None:
        for value in values:
            fmt(value)

    return work


def make_format_datetime_zoned(index: int) -> Callable[[int], None]:
    """``coercion.format_datetime`` on ``ZoneInfo`` datetimes: the offset and
    the RFC 9557 zone suffix, the zone shared as the stdlib cache shares it."""
    base = datetime(2026, 9, 25, 12, 0, 0, tzinfo=_NEW_YORK) + timedelta(seconds=index)
    values = [base + timedelta(minutes=i) for i in range(_VALUES)]
    fmt = format_datetime

    def work(_i: int) -> None:
        for value in values:
            fmt(value)

    return work


def make_model_dump_datetimes(index: int) -> Callable[[int], None]:
    base = datetime(2026, 9, 25, 12, 0, 0, 123456, tzinfo=UTC) + timedelta(
        seconds=index
    )
    models = [
        _Stamped(
            id=index * 100 + i,
            created_at=base + timedelta(minutes=i),
            updated_at=base + timedelta(minutes=i, seconds=30),
            day=(base + timedelta(days=i)).date(),
        )
        for i in range(4)
    ]

    def work(_i: int) -> None:
        for model in models:
            model.model_dump(mode="json")

    return work


@register
def _format_datetime_utc() -> ScalingWorkload:
    return ScalingWorkload(
        name="format_datetime_utc",
        area="serialization",
        make_work=make_format_datetime_utc,
        ops_per_call=_VALUES,
        description="coercion.format_datetime on aware UTC datetimes",
        covers=_COERCION_COVERS,
    )


@register
def _format_datetime_zoned() -> ScalingWorkload:
    return ScalingWorkload(
        name="format_datetime_zoned",
        area="serialization",
        make_work=make_format_datetime_zoned,
        ops_per_call=_VALUES,
        description="coercion.format_datetime on ZoneInfo datetimes (RFC 9557 suffix)",
        covers=_COERCION_COVERS,
    )


@register
def _model_dump_datetimes() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_dump_json_datetimes",
        area="serialization",
        make_work=make_model_dump_datetimes,
        ops_per_call=4,
        description="model_dump(mode='json') of 4 models with two datetimes and a date",
        covers=(*_COERCION_COVERS, "hyperdjango/validation/core/model.py"),
    )


@register
def _enum_heavy() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_enum_heavy",
        area="serialization",
        make_work=make_enum_heavy,
        description="native JSON dump of 24 plain-enum values (shared members)",
        covers=_COVERS,
    )


@register
def _enum_heavy_pinned() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_enum_heavy_pinned",
        area="serialization",
        make_work=make_enum_heavy_pinned,
        description="the same dump with the enum class and its members pinned",
        covers=_COVERS,
    )


@register
def _datetime_heavy() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_datetime_heavy",
        area="serialization",
        make_work=make_datetime_heavy,
        description="native JSON dump of 16 aware UTC datetimes and 8 dates",
        covers=_COVERS,
    )


@register
def _zoned_datetime() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_zoned_datetime",
        area="serialization",
        make_work=make_zoned_datetime,
        description="native JSON dump of 24 ZoneInfo datetimes with zone suffix",
        covers=_COVERS,
    )


@register
def _model_dump_protocol() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_model_dump_protocol",
        area="serialization",
        make_work=make_model_dump_protocol,
        description="native JSON dump of 8 non-platform objects via model_dump()",
        covers=_COVERS,
    )


@register
def _platform_model() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps_platform_model",
        area="serialization",
        make_work=make_platform_model,
        description="native JSON dump of 4 platform models via model_dump(mode='json')",
        covers=_COVERS,
    )


# ── Durations ────────────────────────────────────────────────────────────────
#
# A timedelta is written as an ISO 8601 duration by the Python writer
# (``coercion.format_duration``) and bound as a PostgreSQL interval literal by
# ``DurationField.to_db_value``. Both pad a field with zeros per value — the
# microseconds to six digits, the interval's hours, minutes and seconds to two
# — and a zero-padded int written by a format spec (``f"{n:06d}"``) looks
# ``__format__`` up on int per call, a lookup every thread shares.


def _own_durations(index: int) -> list[timedelta]:
    return [
        timedelta(
            hours=i % 24, minutes=7 + i, seconds=index % 60, microseconds=1_230 + i
        )
        for i in range(_VALUES)
    ]


def make_format_duration(index: int) -> Callable[[int], None]:
    """``coercion.format_duration`` on durations with microseconds."""
    values = _own_durations(index)
    fmt = format_duration

    def work(_i: int) -> None:
        for value in values:
            fmt(value)

    return work


def make_duration_field_db_value(index: int) -> Callable[[int], None]:
    """``DurationField.to_db_value``: the interval literal a write binds."""
    values = _own_durations(index)
    to_db = DurationField().to_db_value

    def work(_i: int) -> None:
        for value in values:
            to_db(value)

    return work


@register
def _format_duration() -> ScalingWorkload:
    return ScalingWorkload(
        name="format_duration_iso",
        area="serialization",
        make_work=make_format_duration,
        ops_per_call=_VALUES,
        description="coercion.format_duration of timedeltas with microseconds",
        covers=_COERCION_COVERS,
    )


@register
def _duration_field_db_value() -> ScalingWorkload:
    return ScalingWorkload(
        name="duration_field_db_value",
        area="serialization",
        make_work=make_duration_field_db_value,
        ops_per_call=_VALUES,
        description="DurationField.to_db_value: the interval literal of a timedelta",
        covers=("hyperdjango/fields.py",),
    )
