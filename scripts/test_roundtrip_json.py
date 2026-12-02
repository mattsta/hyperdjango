"""Round-trip audit, JSON family: every JSON writer's output reads back as the value that went in.

# hyper-test: unit

Run: uv run hyper-test roundtrip_json

What this holds
---------------
Each platform JSON codec is run over the whole ``hyperdjango.testkit.roundtrip``
corpus — non-finite floats, the float edges, big integers, every awkward string
(NUL, controls, U+2028, non-BMP, a lone surrogate, the TEXT "NaN"), bytes that
are not UTF-8, Decimals with scale and specials, datetimes with offsets and
``fold``, timedeltas, UUIDs, addresses, enums, containers, non-str keys — and
for every value the codec must either give back that exact value (type and
all) or refuse it loudly with a named exception. A value that comes back
changed fails, whichever codec and whichever kind.

The untyped writers (``fast_json_dumps`` behind ``Response.json`` and the
template ``tojson`` filter) have no type channel for a Decimal or a datetime;
they write the value's documented text, and the audit reads that text back
with the typed reader the documentation names (``Decimal(text)``,
``coercion.parse_datetime(text)``, which reads the RFC 9557 zone name a
ZoneInfo datetime is written with). That read is the proof the text holds the
whole value.

A non-str dict key has a JSON form only where a typed reader turns its text
back into the key: a top-level key of a model field annotated ``dict[K, V]``
with K int, float, bool, Decimal, UUID or an enum. Every other non-str key — a
None key, any key under a bare ``dict`` — is refused by both model writers, so
the typed JSON codecs do not carry that kind.

An enum member is written by the untyped writers as its ``.value`` (its
documented value space; ``TYPE_SUPPORT.md``), so a StrEnum key is its value's
text and an IntEnum key, being no str, is refused. Under a typed field the
member comes back: ``x: MyEnum`` (the ENUM kind) and ``dict[MyEnum, V]``
(``ENUM_KEY_SAMPLES``, this family's own samples: a StrEnum key, one valued
``"NaN"``, and an IntEnum key past 2**32) through every typed codec.

The typed codecs (``model_dump_json`` → ``model_validate_json`` on the native
writer and on the indent path, ``model_dump`` → ``model_validate``) are run
with a model whose one field is annotated with the sample's own type, so the
model is the reader.

Every finding is one check; the file prints each failing value with what came
back. Peak RSS: under 100 MB — the largest single value is 64 KiB.
"""

from __future__ import annotations

import datetime as dt
import decimal
import ipaddress
import json
import uuid
from collections.abc import Callable

from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.response import Response
from hyperdjango.testkit import finish, run_main
from hyperdjango.testkit.roundtrip import (
    CORPUS,
    Codec,
    Colour,
    Kind,
    Level,
    Sample,
    Value,
    run_audit,
)
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.coercion import parse_datetime
from hyperdjango.validation.core.validator import ValidationErrors

# ── The typed reading of each documented textual form ────────────────────────


def _lift_text(sample: Sample, decoded: Value) -> Value:
    """Read an untyped JSON value back as the sample's type, by the reader the
    platform documents for that type's text. A value already of the sample's
    JSON-native type is returned as is."""
    want = sample.value
    match sample.kind:
        case Kind.TUPLE:
            assert isinstance(decoded, list)
            return tuple(decoded)
        case Kind.FROZENDICT:
            assert isinstance(decoded, dict)
            return frozendict(decoded)
        case Kind.DECIMAL | Kind.DECIMAL_SPECIAL if isinstance(decoded, str):
            return decimal.Decimal(decoded)
        case Kind.DATETIME | Kind.DATETIME_AWARE | Kind.DATETIME_ZONED if isinstance(
            decoded, str
        ):
            return parse_datetime(decoded)
        case Kind.DATE if isinstance(decoded, str):
            return dt.date.fromisoformat(decoded)
        case Kind.TIME | Kind.TIME_AWARE if isinstance(decoded, str):
            return dt.time.fromisoformat(decoded)
        case Kind.UUID if isinstance(decoded, str):
            return uuid.UUID(decoded)
        case Kind.IP if isinstance(decoded, str):
            return ipaddress.ip_address(decoded)
        case Kind.NETWORK if isinstance(decoded, str):
            return ipaddress.ip_network(decoded)
        case Kind.INTERFACE if isinstance(decoded, str):
            return ipaddress.ip_interface(decoded)
        case Kind.ENUM if isinstance(want, (Colour, Level)):
            return type(want)(decoded)
        case Kind.DICT_ENUM_KEY if isinstance(want, dict) and isinstance(decoded, dict):
            # The documented text of a member key is its value; the enum's own
            # constructor is the typed read of that text.
            enum_cls = type(next(iter(want)))
            return {enum_cls(k): v for k, v in decoded.items()}
        case Kind.BYTES if isinstance(decoded, str):
            return decoded.encode("utf-8")
    return decoded


def _untyped(
    name: str,
    dumps: Callable[[Value], bytes | str],
    loads: Callable[[bytes | str], Value],
    covers: tuple[str, ...],
) -> Codec:
    def trip(sample: Sample) -> Value:
        # A refusal has to come from the WRITER. Once it has produced a
        # document, a reader that cannot parse it is a writer defect — the
        # document went out — so the parse runs outside the refusal channel.
        encoded = dumps(sample.value)
        try:
            decoded = loads(encoded)
        except ValueError as exc:
            raise AssertionError(
                f"the writer produced a document its reader refuses: {exc}"
            ) from exc
        return _lift_text(sample, decoded)

    return Codec(
        name=name,
        trip=trip,
        # What JSON itself can hold: these must never be refused.
        carries=frozenset(
            {
                Kind.NONE,
                Kind.BOOL,
                Kind.INT,
                Kind.BIGINT,
                Kind.FLOAT,
                Kind.NONFINITE,
                Kind.STR,
                Kind.STR_CONTROL,
                Kind.LIST,
                Kind.TUPLE,
                Kind.FROZENDICT,
                Kind.DICT,
                Kind.DECIMAL,
                Kind.DECIMAL_SPECIAL,
                Kind.DATETIME,
                Kind.DATETIME_AWARE,
                Kind.DATETIME_ZONED,
                Kind.DATE,
                Kind.TIME,
                Kind.TIME_AWARE,
                Kind.UUID,
                # An address, network or interface is its str, which the
                # class reads back (an interface's prefix kept).
                Kind.IP,
                Kind.NETWORK,
                Kind.INTERFACE,
                Kind.ENUM,
            }
        ),
        covers=covers,
        refusals=(TypeError, ValueError, OverflowError, UnicodeError, RecursionError),
    )


def _response_body(value: Value) -> bytes:
    return Response.json(value).body


# ── Typed codecs: a model whose one field is the sample's type ──────────────


class BoolBox(BaseModel):
    value: bool


class IntBox(BaseModel):
    value: int


class FloatBox(BaseModel):
    value: float


class StrBox(BaseModel):
    # A str field refuses C0 controls by default; this box opts out so the
    # writers are still audited over every control a str may be made to hold.
    value: str = Field(allow_control_chars=True)


class BytesBox(BaseModel):
    value: bytes


class DecimalBox(BaseModel):
    value: decimal.Decimal


class DatetimeBox(BaseModel):
    value: dt.datetime


class DateBox(BaseModel):
    value: dt.date


class TimeBox(BaseModel):
    value: dt.time


class TimedeltaBox(BaseModel):
    value: dt.timedelta


class UuidBox(BaseModel):
    value: uuid.UUID


class IPv4Box(BaseModel):
    value: ipaddress.IPv4Address


class IPv6Box(BaseModel):
    value: ipaddress.IPv6Address


class IPv4NetBox(BaseModel):
    value: ipaddress.IPv4Network


class IPv6NetBox(BaseModel):
    value: ipaddress.IPv6Network


class IPv4IfaceBox(BaseModel):
    value: ipaddress.IPv4Interface


class IPv6IfaceBox(BaseModel):
    value: ipaddress.IPv6Interface


class ColourBox(BaseModel):
    value: Colour


class LevelBox(BaseModel):
    value: Level


class NoneBox(BaseModel):
    value: int | None


class ListBox(BaseModel):
    value: list


class TupleBox(BaseModel):
    value: tuple


class FrozenDictBox(BaseModel):
    value: frozendict


class DictBox(BaseModel):
    value: dict


class IntKeyBox(BaseModel):
    value: dict[int, str]


class FloatKeyBox(BaseModel):
    value: dict[float, str]


class BoolKeyBox(BaseModel):
    value: dict[bool, str]


class ColourKeyBox(BaseModel):
    value: dict[Colour, int]


class LevelKeyBox(BaseModel):
    value: dict[Level, str]


_BOX_BY_TYPE: dict[type, type[BaseModel]] = {
    bool: BoolBox,
    int: IntBox,
    float: FloatBox,
    str: StrBox,
    bytes: BytesBox,
    decimal.Decimal: DecimalBox,
    dt.datetime: DatetimeBox,
    dt.date: DateBox,
    dt.time: TimeBox,
    dt.timedelta: TimedeltaBox,
    uuid.UUID: UuidBox,
    ipaddress.IPv4Address: IPv4Box,
    ipaddress.IPv6Address: IPv6Box,
    ipaddress.IPv4Network: IPv4NetBox,
    ipaddress.IPv6Network: IPv6NetBox,
    ipaddress.IPv4Interface: IPv4IfaceBox,
    ipaddress.IPv6Interface: IPv6IfaceBox,
    Colour: ColourBox,
    Level: LevelBox,
    type(None): NoneBox,
    list: ListBox,
    tuple: TupleBox,
    frozendict: FrozenDictBox,
    dict: DictBox,
}


_KEY_BOX_BY_TYPE: dict[type, type[BaseModel]] = {
    int: IntKeyBox,
    float: FloatKeyBox,
    bool: BoolKeyBox,
    Colour: ColourKeyBox,
    Level: LevelKeyBox,
}


def _box(sample: Sample) -> type[BaseModel]:
    """The model whose one field is annotated with the sample's own type; a
    dict with non-str keys gets a field that states its key type, which is
    what lets a typed reader restore the key."""
    if sample.kind in (Kind.DICT_NONSTR_KEY, Kind.DICT_ENUM_KEY):
        assert isinstance(sample.value, dict)
        key = next(iter(sample.value))
        return _KEY_BOX_BY_TYPE.get(type(key), DictBox)
    return _BOX_BY_TYPE[type(sample.value)]


def _model_json(indent: int | None) -> Callable[[Sample], Value]:
    def trip(sample: Sample) -> Value:
        box = _box(sample)
        text = box(value=sample.value).model_dump_json(indent=indent)
        return box.model_validate_json(text).value

    return trip


def _model_python(sample: Sample) -> Value:
    box = _box(sample)
    return box.model_validate(box(value=sample.value).model_dump()).value


def _model_json_mode(sample: Sample) -> Value:
    box = _box(sample)
    return box.model_validate(box(value=sample.value).model_dump(mode="json")).value


# No str field holds NUL or a lone surrogate, whatever it declares: neither
# can be stored in a text column, so the model refuses both by name
# (ValidationErrors) at construction instead of carrying them.
_TYPED_CARRIES = frozenset(Kind) - {Kind.SURROGATE, Kind.STR_NUL}
# A model's JSON form holds bytes as their UTF-8 text, so bytes that are not
# UTF-8 have none: both writers refuse them by name rather than replace or
# write them raw. A non-str dict key has a JSON form only under a field whose
# reader coerces the key's text back (`dict[int, V]` and kin); a None key or a
# key under a bare `dict` is refused. Every other kind a typed JSON codec
# carries.
_TYPED_JSON_CARRIES = _TYPED_CARRIES - {Kind.BYTES, Kind.DICT_NONSTR_KEY}
_MODEL_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
    ValidationErrors,
)

CODECS: tuple[Codec, ...] = (
    _untyped(
        "fast_json_dumps → fast_json_loads",
        fast_json_dumps,
        fast_json_loads,
        (
            "zig/src/json_writer.zig:serializeMode",
            "zig/src/json_parser.zig:json_loads_native",
        ),
    ),
    _untyped(
        "fast_json_dumps → json.loads",
        fast_json_dumps,
        json.loads,
        ("zig/src/json_writer.zig:serializeMode",),
    ),
    _untyped(
        "Response.json → fast_json_loads",
        _response_body,
        fast_json_loads,
        ("hyperdjango/response.py:Response.json",),
    ),
    Codec(
        name="model_dump_json → model_validate_json (native writer)",
        trip=_model_json(None),
        carries=_TYPED_JSON_CARRIES,
        covers=(
            "hyperdjango/validation/core/model.py:BaseModel.model_dump_json",
            "hyperdjango/validation/core/model.py:BaseModel.model_validate_json",
            "zig/src/main.zig:py_dump_model_to_json",
        ),
        refusals=_MODEL_REFUSALS,
    ),
    Codec(
        name="model_dump_json(indent) → model_validate_json",
        trip=_model_json(1),
        carries=_TYPED_JSON_CARRIES,
        covers=("hyperdjango/validation/core/model.py:BaseModel._serialize_for_json",),
        refusals=_MODEL_REFUSALS,
    ),
    Codec(
        name="model_dump → model_validate",
        trip=_model_python,
        carries=_TYPED_CARRIES,
        covers=(
            "hyperdjango/validation/core/model.py:BaseModel.model_dump",
            "hyperdjango/validation/core/model.py:BaseModel.model_validate",
        ),
        refusals=_MODEL_REFUSALS,
    ),
    Codec(
        name="model_dump(mode=json) → model_validate",
        trip=_model_json_mode,
        carries=_TYPED_JSON_CARRIES,
        covers=("hyperdjango/validation/core/model.py:BaseModel.model_dump",),
        refusals=_MODEL_REFUSALS,
    ),
)


_UNTYPED = (
    "fast_json_dumps → fast_json_loads",
    "fast_json_dumps → json.loads",
    "Response.json → fast_json_loads",
)
_JSON_TYPED = (
    "model_dump_json → model_validate_json (native writer)",
    "model_dump_json(indent) → model_validate_json",
    "model_dump(mode=json) → model_validate",
)

# Failures owned by an open plan row (docs/internal/scale/ScaleOutPlan.md §0).
# Removing an entry is how a fix proves itself: the file fails while an entry
# names a codec and kind that pass.
KNOWN_OPEN: dict[tuple[str, Kind], str] = {}

# Enum-member dict keys: only a typed `dict[SomeEnum, V]` reader restores
# them, so they are this family's samples rather than the shared corpus's.
ENUM_KEY_SAMPLES: tuple[Sample, ...] = (
    Sample(
        Kind.DICT_ENUM_KEY, "StrEnum keys", {Colour.RED: 1, Colour.NAN_LOOKALIKE: 2}
    ),
    Sample(
        Kind.DICT_ENUM_KEY, "IntEnum keys past 2**32", {Level.HIGH: "a", Level.LOW: "b"}
    ),
)


def main() -> bool:
    run_audit(CODECS, KNOWN_OPEN, (*CORPUS, *ENUM_KEY_SAMPLES))
    return finish()


if __name__ == "__main__":
    run_main(main)
