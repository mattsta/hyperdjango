"""A typed scalar field refuses what is not its type, on every validation path.

# hyper-test: unit

Run: uv run hyper-test typed_field_validation

What was wrong
--------------
The model validator's lax type check had arms only for int, float, str, bytes,
bool and the list/set types. A field annotated ``Decimal``, ``datetime``,
``date``, ``time``, ``timedelta``, ``UUID``, an ``ipaddress`` address or
network, ``tuple`` or ``dict`` reached no arm and accepted ANY value:
``value: datetime`` held the str ``"garbage"``, a UUID field held the int 7.
The native class spec mirrored that on purpose — those types compiled to type
code 0, "no check" — so ORM models, which all declare ``created_at`` and
``updated_at``, could stay on the ultra-fast construction path. The same gap is
why a model read back from its own JSON held the ISO text instead of the
datetime.

Why it mattered
---------------
A value that is not the declared type is a lie every reader of the attribute
trusts: arithmetic on a "datetime" that is a str, a UUID comparison that is
always false, a JSON body whose timestamp field holds anything a client sent.

What this proves
----------------
For each type: the inputs the lax contract lists are coerced to the exact
declared type, anything else is refused with a ValidationError — on the Python
closure (the per-field validator), on the native construction of a class that
is natively eligible (``__dhi_full_native__``), and on the native one-pass JSON
reader (``json_loads_model``), which must give the same value or the same error
text as the closure. A strict field takes only the exact type. An ORM-shaped
class with ``created_at: datetime | None`` is still natively eligible, and its
timestamps are checked. The two model JSON writers agree on the timedelta,
address and bytes forms, and both refuse bytes that are not UTF-8 by naming the
field.

Peak RSS: under 100 MB — every input is a few bytes.
"""

from __future__ import annotations

import datetime as dt
import decimal
import ipaddress
import json
import uuid
from dataclasses import dataclass
from types import GenericAlias

from hyperdjango import _hyperdjango_native as native
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, ConfigDict
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

# The values under test are, by construction, of every type: this is the one
# boundary where the input type is the thing being tested.
type Input = object


@dataclass(frozen=True, slots=True)
class Case:
    """One declared type: inputs it coerces (with the value each becomes) and
    inputs it refuses."""

    name: str
    annotation: type | GenericAlias
    accepts: tuple[tuple[Input, Input], ...]
    refuses: tuple[Input, ...]


_DT = dt.datetime(
    2024, 2, 29, 12, 30, 45, 1, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))
)
_UUID = uuid.UUID("7d444840-9dc0-11d1-b245-5ffdce74fad2")

CASES: tuple[Case, ...] = (
    Case(
        "Decimal",
        decimal.Decimal,
        (
            (decimal.Decimal("1.10"), decimal.Decimal("1.10")),
            (3, decimal.Decimal(3)),
            ("1.10", decimal.Decimal("1.10")),
            ("-0", decimal.Decimal("-0")),
            (0.1, decimal.Decimal("0.1")),
        ),
        ("garbage", True, [1], None),
    ),
    Case(
        "datetime",
        dt.datetime,
        ((_DT, _DT), (_DT.isoformat(), _DT)),
        ("garbage", 1_700_000_000, dt.date(2024, 1, 1), None),
    ),
    Case(
        "date",
        dt.date,
        (
            (dt.date(2024, 2, 29), dt.date(2024, 2, 29)),
            ("2024-02-29", dt.date(2024, 2, 29)),
        ),
        (dt.datetime(2024, 2, 29, 1, 0), "garbage", 20240229),
    ),
    Case(
        "time",
        dt.time,
        (
            (dt.time(12, 30), dt.time(12, 30)),
            ("12:30:00.000001", dt.time(12, 30, 0, 1)),
        ),
        ("25:00", 1230, "garbage"),
    ),
    Case(
        "timedelta",
        dt.timedelta,
        (
            (dt.timedelta(days=1), dt.timedelta(days=1)),
            ("P1DT0.000001S", dt.timedelta(days=1, microseconds=1)),
            ("-PT0.000001S", dt.timedelta(microseconds=-1)),
            ("PT0S", dt.timedelta(0)),
            ("P1W", dt.timedelta(weeks=1)),
            (90, dt.timedelta(seconds=90)),
            (1.5, dt.timedelta(seconds=1.5)),
        ),
        ("garbage", "P1Y", "PT", "P", "1 day, 0:00:00", True, [1]),
    ),
    Case(
        "UUID",
        uuid.UUID,
        ((_UUID, _UUID), (str(_UUID), _UUID)),
        ("garbage", 7, _UUID.bytes),
    ),
    Case(
        "IPv4Address",
        ipaddress.IPv4Address,
        (
            (ipaddress.IPv4Address("192.0.2.1"), ipaddress.IPv4Address("192.0.2.1")),
            ("192.0.2.1", ipaddress.IPv4Address("192.0.2.1")),
        ),
        ("2001:db8::1", 3_221_225_985, "garbage"),
    ),
    Case(
        "IPv6Address",
        ipaddress.IPv6Address,
        (("2001:db8::1", ipaddress.IPv6Address("2001:db8::1")),),
        ("192.0.2.1", ipaddress.IPv4Address("192.0.2.1"), "garbage"),
    ),
    Case(
        "IPv4Network",
        ipaddress.IPv4Network,
        (("192.0.2.0/24", ipaddress.IPv4Network("192.0.2.0/24")),),
        ("192.0.2.1/24", "garbage", 24),
    ),
    Case(
        "IPv6Network",
        ipaddress.IPv6Network,
        (("2001:db8::/64", ipaddress.IPv6Network("2001:db8::/64")),),
        ("192.0.2.0/24", "garbage"),
    ),
    Case(
        "tuple",
        tuple,
        (((1, "a"), (1, "a")), ([1, "a"], (1, "a"))),
        ("ab", {"a": 1}, 5),
    ),
    Case(
        "dict",
        dict,
        (({"a": 1}, {"a": 1}),),
        ([("a", 1)], "a", 5),
    ),
    Case(
        "dict[int, str]",
        dict[int, str],
        (({"1": "a", "-2": "b"}, {1: "a", -2: "b"}), ({3: "c"}, {3: "c"})),
        ({"x": "a"}, {"1.0": "a"}, {True: "a"}, ["1"]),
    ),
    Case(
        "dict[bool, str]",
        dict[bool, str],
        (({"true": "a", "false": "b"}, {True: "a", False: "b"}),),
        ({"True": "a"}, {1: "a"}),
    ),
    Case(
        "bytes",
        bytes,
        ((b"\x00\xff", b"\x00\xff"), ("é", "é".encode())),
        (5, "a\ud800b", ["a"]),
    ),
)


_META = type(BaseModel)


def _box(case: Case, *, strict: bool) -> type[BaseModel]:
    namespace: dict[str, str | dict[str, type | GenericAlias] | ConfigDict] = {
        "__module__": __name__,
        "__qualname__": f"Box_{case.name}",
        "__annotations__": {"value": case.annotation},
    }
    if strict:
        namespace["model_config"] = ConfigDict(strict=True)
    return _META(f"Box_{case.name}", (BaseModel,), namespace)


def _same(want: Input, got: Input) -> bool:
    if type(want) is not type(got):
        return False
    if isinstance(want, decimal.Decimal) and isinstance(got, decimal.Decimal):
        return want.compare_total(got) == 0
    if isinstance(want, dict) and isinstance(got, dict):
        return list(want.items()) == list(got.items()) and all(
            type(a) is type(b) for a, b in zip(want, got, strict=True)
        )
    return want == got


def _closure_message(box: type[BaseModel], value: Input) -> str | None:
    """The per-field Python validator's refusal text, or None when it accepts."""
    try:
        box.__dhi_validators__["value"](value)
    except ValidationError as exc:
        return exc.message
    return None


def _native_message(box: type[BaseModel], value: Input) -> str | None:
    """The native construction's refusal text, or None when it accepts."""
    try:
        box(value=value)
    except ValidationErrors as exc:
        return exc.errors[0].message
    return None


def _json_loads_model(
    box: type[BaseModel], value: Input
) -> tuple[Input | None, str | None]:
    """What the native one-pass JSON reader makes of ``{"value": <value>}``."""
    instance = object.__new__(box)
    result = native.json_loads_model(
        json.dumps({"value": value}).encode(),
        instance,
        box.__dhi_compiled_specs__,
        0,
    )
    if result is not None:
        return None, result[0][1]
    return instance.value, None


def _is_json_text(value: Input) -> bool:
    """Whether the value has a JSON text the reader can be handed. A str with
    a lone surrogate has none (it is not UTF-8)."""
    if isinstance(value, str):
        return "\ud800" not in value
    return isinstance(value, (int, float, list)) or (
        isinstance(value, dict) and all(isinstance(k, str) for k in value)
    )


def test_lax_contract() -> None:
    for case in CASES:
        box = _box(case, strict=False)
        check(
            f"{case.name}: a class with this field is natively eligible",
            box.__dhi_full_native__ and box.__dhi_use_ultra_fast__,
            f"full_native={box.__dhi_full_native__}",
        )
        for given, want in case.accepts:
            closure = box.__dhi_validators__["value"](given)
            check(
                f"{case.name}: closure coerces {given!r}",
                _same(want, closure),
                f"got {closure!r} ({type(closure).__name__})",
            )
            built = box(value=given).value
            check(
                f"{case.name}: native construction coerces {given!r}",
                _same(want, built),
                f"got {built!r} ({type(built).__name__})",
            )
            if _is_json_text(given):
                loaded, error = _json_loads_model(box, given)
                check(
                    f"{case.name}: json_loads_model coerces {given!r}",
                    error is None and _same(want, loaded),
                    f"got {loaded!r}, error {error!r}",
                )
        for bad in case.refuses:
            closure_msg = _closure_message(box, bad)
            native_msg = _native_message(box, bad)
            check(
                f"{case.name}: closure refuses {bad!r}",
                closure_msg is not None,
                "accepted",
            )
            check(
                f"{case.name}: native construction refuses {bad!r} with the closure's text",
                native_msg is not None and native_msg == closure_msg,
                f"native {native_msg!r} vs closure {closure_msg!r}",
            )
            if _is_json_text(bad):
                _, json_msg = _json_loads_model(box, bad)
                check(
                    f"{case.name}: json_loads_model refuses {bad!r} with the closure's text",
                    json_msg is not None and json_msg == closure_msg,
                    f"json {json_msg!r} vs closure {closure_msg!r}",
                )


def test_strict_contract() -> None:
    for case in CASES:
        box = _box(case, strict=True)
        exact = next((w for g, w in case.accepts if type(g) is type(w)), None)
        if exact is not None:
            check(
                f"{case.name} strict: an exact instance passes",
                _same(exact, box(value=exact).value),
            )
        for given, want in case.accepts:
            if type(given) is type(want):
                continue
            check(
                f"{case.name} strict: {given!r} is refused (no coercion)",
                _native_message(box, given) is not None,
            )


class Stamped(BaseModel):
    """The shape every ORM model has."""

    name: str
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None


def test_orm_shape() -> None:
    check(
        "created_at/updated_at: the class stays natively eligible",
        Stamped.__dhi_full_native__ and Stamped.__dhi_use_ultra_fast__,
    )
    now = dt.datetime.now(dt.UTC)
    row = Stamped(name="a", created_at=now, updated_at=None)
    check("a datetime from the clock is kept as is", row.created_at is now)
    check("None is kept for an Optional timestamp", row.updated_at is None)
    parsed = Stamped(name="a", created_at="2024-01-01T00:00:00+00:00").created_at
    check(
        "ISO text becomes the datetime",
        parsed == dt.datetime(2024, 1, 1, tzinfo=dt.UTC)
        and type(parsed) is dt.datetime,
        repr(parsed),
    )
    msg = _native_message_field(Stamped, {"name": "a", "created_at": "garbage"})
    check("garbage in a timestamp is refused", msg is not None, "accepted")
    msg = _native_message_field(Stamped, {"name": "a", "created_at": 1_700_000_000})
    check("a numeric timestamp is refused", msg is not None, "accepted")


def _native_message_field(box: type[BaseModel], data: dict[str, Input]) -> str | None:
    try:
        box.model_validate(data)
    except ValidationErrors as exc:
        return exc.errors[0].message
    return None


class Forms(BaseModel):
    span: dt.timedelta
    net: ipaddress.IPv4Network
    raw: bytes


def test_json_forms() -> None:
    check("the form class takes the native writer", Forms.__dhi_native_dump_ok__)
    for span, text in (
        (dt.timedelta(days=1, microseconds=1), "P1DT0.000001S"),
        (dt.timedelta(0), "PT0S"),
        (dt.timedelta(microseconds=-1), "-PT0.000001S"),
        (dt.timedelta(days=-1, seconds=1), "-PT23H59M59S"),
        (dt.timedelta(hours=1, seconds=0.5), "PT1H0.5S"),
        (dt.timedelta.max, "P999999999DT23H59M59.999999S"),
    ):
        model = Forms(span=span, net="192.0.2.0/24", raw=b"ok")
        native_doc = json.loads(model.model_dump_json())
        python_doc = model.model_dump(mode="json")
        check(
            f"timedelta {span!r} → {text} on both writers",
            native_doc["span"] == text and python_doc["span"] == text,
            f"native {native_doc['span']!r}, python {python_doc['span']!r}",
        )
        check(
            f"{text} reads back as the same timedelta",
            Forms.model_validate_json(model.model_dump_json()).span == span,
        )
    model = Forms(span=dt.timedelta(1), net="192.0.2.0/24", raw=b"\xc3\xa9")
    check(
        "a network and UTF-8 bytes: both writers agree byte for byte",
        model.model_dump_json()
        == json.dumps(
            model.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
        ),
        model.model_dump_json(),
    )
    bad = Forms(span=dt.timedelta(1), net="192.0.2.0/24", raw=b"\xc3\x28")
    for label, write in (
        ("native writer", bad.model_dump_json),
        ("indent writer", lambda: bad.model_dump_json(indent=1)),
    ):
        try:
            write()
        except ValueError as exc:
            check(
                f"{label}: bytes that are not UTF-8 are refused naming the field",
                str(exc) == "raw: bytes that are not UTF-8 have no JSON form",
                str(exc),
            )
        else:
            check(f"{label}: bytes that are not UTF-8 are refused", False, "written")


def main() -> bool:
    test_lax_contract()
    test_strict_contract()
    test_orm_shape()
    test_json_forms()
    return finish()


if __name__ == "__main__":
    run_main(main)
