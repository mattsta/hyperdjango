"""Round-trip audit, REST family: each typed serializer field serves a value its input reads back as itself.

# hyper-test: unit

Run: uv run hyper-test roundtrip_rest

What this holds
---------------
Every typed field in ``hyperdjango.rest`` is run over the shared corpus
(``hyperdjango.testkit.roundtrip``): ``to_representation`` → the platform JSON
writer and parser (what the client receives and sends back) →
``to_internal_value``. The value that comes back is the value that went in,
held at the field's declared scale where it has one, or the field refuses it
by name. A field that rounds, truncates or lets a malformed value through
fails here.

The keyset cursor codec (``encode_cursor`` / ``decode_cursor``) is a member
too: a sort value is carried inside a signed token and read back as the bind
parameter of the next page, so it must come back as the value — and the type —
that went in. It once had no tag for a ``datetime.time`` (tagged "str", read
back as the text), nor for bytes, a timedelta, an address, None or an enum
member, each of which came back as its ``str()``; a value of any other type
now is refused by name, and so is a value too long to carry: a token past
``CURSOR_MAX_LENGTH`` is refused when minted, since the reader refuses it.

Peak RSS: under 60 MB — the largest value is 64 KiB.
"""

from __future__ import annotations

import datetime
import decimal
import enum
import ipaddress
import zoneinfo
from collections.abc import Callable

from hyperdjango.keyset import (
    CURSOR_MAX_LENGTH,
    KeysetError,
    decode_cursor,
    encode_cursor,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.orgs.serializers import (
    EmailListField,
    PermissionListField,
    RoleListField,
    SettingsPatchField,
)
from hyperdjango.rest import (
    ChoiceField,
    DateField,
    DateTimeField,
    DecimalField,
    EmailField,
    IPAddressField,
    MultipleChoiceField,
    TimeField,
    TypedField,
    URLField,
    UUIDField,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.roundtrip import (
    Codec,
    Kind,
    Sample,
    Value,
    difference,
    run_audit,
)

_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
    decimal.InvalidOperation,
)


def _trip(
    field: TypedField, expect: Callable[[Value], Value]
) -> Callable[[Sample], Value]:
    """to_representation → wire → to_internal_value; the result is compared
    with ``expect(value)`` — the field's own scale, where it declares one."""

    def trip(sample: Sample) -> Value:
        wire = fast_json_loads(fast_json_dumps(field.to_representation(sample.value)))
        got = field.to_internal_value(wire)
        return sample.value if difference(expect(sample.value), got) is None else got

    return trip


def _same(value: Value) -> Value:
    return value


def _as_decimal(value: Value) -> Value:
    """DecimalField's declared coercion: an int, a float (through its shortest
    text) or numeric text is the Decimal it spells."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        try:
            return decimal.Decimal(str(value))
        except decimal.InvalidOperation:
            return value
    return value


def _as_inet_text(value: Value) -> Value:
    """IPAddressField's declared value: the canonical text of an address or an
    interface (its prefix kept). A network is not an address and is refused."""
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return str(value)
    return value


def _as_settings_dict(value: Value) -> Value:
    """SettingsPatchField's declared value: a ``dict[str, JSONValue]``. A
    frozendict is a mapping, read into the dict of its items — the field's
    own type, as a lax ``dict`` model field reads one."""
    if isinstance(value, frozendict):
        return dict(value)
    return value


def _at_places(places: int) -> Callable[[Value], Value]:
    def expect(value: Value) -> Value:
        value = _as_decimal(value)
        if not isinstance(value, decimal.Decimal) or not value.is_finite():
            return value
        at_scale = value.quantize(decimal.Decimal(1).scaleb(-places))
        return at_scale if at_scale == value else value

    return expect


def _codec(
    name: str,
    field: TypedField,
    carries: frozenset[Kind],
    expect: Callable[[Value], Value] = _same,
) -> Codec:
    return Codec(
        name=name,
        trip=_trip(field, expect),
        carries=carries,
        covers=(f"hyperdjango/rest.py:{type(field).__name__}",),
        refusals=_REFUSALS,
    )


CODECS: tuple[Codec, ...] = (
    _codec(
        "DateTimeField",
        DateTimeField(),
        frozenset({Kind.DATETIME, Kind.DATETIME_AWARE, Kind.DATETIME_ZONED}),
    ),
    _codec("DateField", DateField(), frozenset({Kind.DATE})),
    _codec("TimeField", TimeField(), frozenset({Kind.TIME, Kind.TIME_AWARE})),
    _codec("UUIDField", UUIDField(), frozenset({Kind.UUID})),
    _codec("DecimalField", DecimalField(), frozenset({Kind.DECIMAL}), _as_decimal),
    _codec("RoleListField", RoleListField(), frozenset()),
    _codec("SettingsPatchField", SettingsPatchField(), frozenset(), _as_settings_dict),
    _codec("EmailListField", EmailListField(), frozenset()),
    _codec("PermissionListField", PermissionListField(), frozenset()),
    # The validated value is the text an inet column binds; the address and
    # the interface (prefix kept) come back as their own text.
    _codec(
        "IPAddressField",
        IPAddressField(),
        frozenset({Kind.IP, Kind.INTERFACE}),
        _as_inet_text,
    ),
    _codec("EmailField", EmailField(), frozenset()),
    _codec("URLField", URLField(), frozenset()),
    Codec(
        name="ChoiceField(str)",
        trip=_trip(ChoiceField(choices=["red", "NaN", ""]), _same),
        carries=frozenset(),
        covers=("hyperdjango/rest.py:ChoiceField",),
        refusals=_REFUSALS,
        # Text choices: a value of another type reaches the field only as the
        # text the response writer widened it to, which is the API contract.
        kinds=frozenset({Kind.STR, Kind.NONE}),
    ),
    Codec(
        name="ChoiceField(int)",
        trip=_trip(ChoiceField(choices=[0, -1, 2**31 - 1]), _same),
        carries=frozenset(),
        covers=("hyperdjango/rest.py:ChoiceField",),
        refusals=_REFUSALS,
        # The kinds the wire keeps distinct from text: a Decimal, a date or a
        # UUID reaches the field as the text the response writer widened it
        # to, and text is a form body's int choice by contract.
        kinds=frozenset(
            {
                Kind.NONE,
                Kind.BOOL,
                Kind.INT,
                Kind.INT64,
                Kind.BIGINT,
                Kind.FLOAT,
                Kind.NONFINITE,
                Kind.STR,
                Kind.STR_CONTROL,
            }
        ),
    ),
    _codec(
        "MultipleChoiceField(int)",
        MultipleChoiceField(choices=[0, -1, 2**31 - 1]),
        frozenset(),
    ),
    _codec(
        "DecimalField(decimal_places=30)",
        DecimalField(decimal_places=30),
        frozenset(),
        _at_places(30),
    ),
)

# Failures owned by an open plan row (docs/internal/scale/ScaleOutPlan.md §0).
KNOWN_OPEN: dict[tuple[str, Kind], str] = {}


def _cursor_trip(sample: Sample) -> Value:
    """A sort value through a signed cursor token and back, beside an int
    tiebreaker (the shape every keyset cursor has)."""
    payload = decode_cursor(encode_cursor("next", (sample.value, 7)))
    if payload is None:
        raise RuntimeError("a cursor the codec minted did not decode")
    if payload.values[1] != 7 or type(payload.values[1]) is not int:
        raise RuntimeError(f"the tiebreaker came back {payload.values[1]!r}")
    return payload.values[0]


CURSOR_CARRIES: frozenset[Kind] = frozenset(
    {
        Kind.NONE,
        Kind.BOOL,
        Kind.INT,
        Kind.INT64,
        Kind.BIGINT,
        Kind.FLOAT,
        Kind.NONFINITE,
        Kind.STR,
        Kind.STR_CONTROL,
        Kind.STR_NUL,
        Kind.BYTES,
        Kind.DECIMAL,
        Kind.DECIMAL_SPECIAL,
        Kind.DATETIME,
        Kind.DATETIME_AWARE,
        Kind.DATETIME_ZONED,
        Kind.DATE,
        Kind.TIME,
        Kind.TIME_AWARE,
        Kind.TIMEDELTA,
        Kind.UUID,
        Kind.IP,
        Kind.NETWORK,
        Kind.INTERFACE,
        Kind.ENUM,
    }
)

CURSOR_CODEC = Codec(
    name="keyset cursor (encode_cursor/decode_cursor)",
    trip=_cursor_trip,
    carries=CURSOR_CARRIES,
    covers=(
        "hyperdjango/keyset.py:encode_cursor",
        "hyperdjango/keyset.py:decode_cursor",
    ),
    refusals=_REFUSALS,
)


class _Hue(enum.Enum):
    """A plain enum (neither str nor int) whose value is a tuple."""

    TEAL = (0, 128, 128)


class _Stage(enum.Enum):
    """A plain enum with a date value."""

    LAUNCH = datetime.date(2024, 2, 29)


def test_cursor_values_by_name() -> None:
    """The values the corpus does not hold, and the refusals by name."""
    for label, value in (
        ("a plain Enum member valued a date", _Stage.LAUNCH),
        ("an IPv6 interface", ipaddress.ip_interface("2001:db8::1/64")),
        (
            "a time at -00:00:01",
            datetime.time(
                1, 2, 3, 4, datetime.timezone(-datetime.timedelta(seconds=1))
            ),
        ),
        ("a subnormal negative float", -5e-324),
    ):
        payload = decode_cursor(encode_cursor("prev", (value,)))
        got = None if payload is None else payload.values[0]
        check(
            f"cursor carries {label}",
            payload is not None and type(got) is type(value) and got == value,
            repr(got),
        )
    refusals: tuple[tuple[str, object, type[Exception], str], ...] = (
        (
            "a time in a ZoneInfo zone",
            datetime.time(9, 0, tzinfo=zoneinfo.ZoneInfo("Europe/Paris")),
            ValueError,
            "has no UTC offset without a date",
        ),
        (
            "a sort value too long for a cursor a reader may follow",
            "x" * CURSOR_MAX_LENGTH,
            KeysetError,
            "past CURSOR_MAX_LENGTH",
        ),
        ("a list", [1, 2], TypeError, "cannot carry a list sort value"),
        ("a dict", {"a": 1}, TypeError, "cannot carry a dict sort value"),
        (
            "a member of an enum whose value has no tag",
            _Hue.TEAL,
            TypeError,
            "cannot carry a tuple sort value",
        ),
    )
    for label, value, exc_type, text in refusals:
        try:
            encode_cursor("next", (value,))
        except exc_type as exc:
            check(f"cursor refuses {label} by name", text in str(exc), str(exc))
        else:
            check(f"cursor refuses {label} by name", False, "it was encoded")


def test_the_two_findings_by_name() -> None:
    field = DecimalField(decimal_places=2)
    try:
        got: object = field.to_internal_value("12.345")
    except ValueError:
        check(
            "DecimalField refuses more places than it holds instead of rounding", True
        )
    else:
        check(
            "DecimalField refuses more places than it holds instead of rounding",
            False,
            repr(got),
        )
    ip = IPAddressField()
    for bad in ("hello:world", "010.1.1.1", "1:2:3"):
        try:
            got = ip.to_internal_value(bad)
        except ValueError:
            check(f"IPAddressField refuses {bad!r}", True)
        else:
            check(f"IPAddressField refuses {bad!r}", False, repr(got))
    for good in ("192.0.2.1", "2001:db8::1", "::1"):
        check(f"IPAddressField keeps {good!r}", ip.to_internal_value(good) == good)
    # An interface the field served ("10.1.2.3/24") is accepted with its
    # prefix, not refused as "not an address"; the full width is the address.
    for sent, kept in (
        ("10.1.2.3/24", "10.1.2.3/24"),
        ("2001:db8::dead:beef/64", "2001:db8::dead:beef/64"),
        ("10.1.2.3/32", "10.1.2.3"),
        ("2001:db8::1/128", "2001:db8::1"),
    ):
        check(
            f"IPAddressField reads {sent!r} as {kept!r}",
            ip.to_internal_value(sent) == kept,
        )
    for bad in ("10.1.2.3/33", "2001:db8::1/129"):
        try:
            got = ip.to_internal_value(bad)
        except ValueError:
            check(f"IPAddressField refuses {bad!r}", True)
        else:
            check(f"IPAddressField refuses {bad!r}", False, repr(got))


def main() -> bool:
    run_audit((*CODECS, CURSOR_CODEC), KNOWN_OPEN)
    test_the_two_findings_by_name()
    test_cursor_values_by_name()
    return finish()


if __name__ == "__main__":
    run_main(main)
