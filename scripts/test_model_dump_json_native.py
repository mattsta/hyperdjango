#!/usr/bin/env python3
"""
model_dump_json()'s native writer must produce what the Python one produces.

`model_dump_json` builds a dict and serialises it. There is a Zig writer that
goes straight from the instance's __dict__ to JSON bytes, skipping the
intermediate dict and the second pass over the values — but it walks the
compiled field specs and nothing else, so it is only an answer for a class
where those specs ARE the whole answer. Three things put a value outside them:

  * a field the specs never covered, which the writer silently OMITS,
  * a `@computed_field`, which is a property and appears in no spec, so the
    writer silently omits that too,
  * a `Field(exclude=True)`, which the specs carry like any other field, so the
    writer silently EMITS it. That one is not a completeness nicety:
    `exclude=True` is how a model says a value must not leave the process.

This file is the parity corpus that decides when the writer may be used. Every
value shape a field can hold is here — datetime naive and aware, date, time,
Decimal, UUID, bytes, plain Enum and StrEnum and IntEnum, nested models, lists
of models, list and dict fields, None, non-ASCII text, and a payload wide
enough to outgrow the writer's stack buffer — and each is asserted BYTE for
byte against the Python rendering, not merely parsed and compared.

Two renderings were corrected rather than matched, and are asserted on their
own below:

  * The output is compact. The stdlib writes `", "` and `": "`; the writer
    writes neither, and so does every other JSON surface in this framework. A
    method whose bytes depended on whether its class happened to qualify for a
    fast path would be worse than either shape.
  * A non-finite float comes out as the bare `Infinity` / `-Infinity` / `NaN`
    token, which is what `json.dumps` writes with its default `allow_nan` and
    what `json.loads`, `model_validate_json` and this platform's own parser
    read back as the float that went in — on the native writer and on the
    Python path alike. The quoted spelling it once wrote was a JSON *string*,
    so a float came back a str; `null` would delete the value.

Usage:
    uv run hyper-test model_dump_json_native

# hyper-test: unit
"""

import datetime
import decimal
import enum
import json
import math
import sys
import uuid

from hyperdjango._hyperdjango_native import dump_model_to_json

from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field

passed = 0
failed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        print(f"  FAIL: {name}{' — ' + detail if detail else ''}")


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Tier(enum.StrEnum):
    FREE = "free"
    PRO = "pro"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 9


class Inner(BaseModel):
    name: str
    count: int


class Scalars(BaseModel):
    s: str
    i: int
    f: float
    b: bool
    n: str | None = None


class Temporal(BaseModel):
    naive: datetime.datetime
    aware: datetime.datetime
    d: datetime.date
    t: datetime.time


class Exotic(BaseModel):
    dec: decimal.Decimal
    uid: uuid.UUID
    raw: bytes


class OffSpec(BaseModel):
    """A Decimal with a digit limit is checked by the Python closure only, so
    this class has a field the native specs do not cover."""

    dec: decimal.Decimal = Field(max_digits=6)
    uid: uuid.UUID
    raw: bytes


class Enums(BaseModel):
    colour: Colour
    tier: Tier
    level: Level


class Containers(BaseModel):
    tags: list[str]
    meta: dict[str, int]


class Nested(BaseModel):
    label: str
    inner: Inner


class NestedList(BaseModel):
    label: str
    items: list[Inner]


class Text(BaseModel):
    # Holds a control character on purpose: the writer's escaping of it is
    # under test, and a str field refuses C0 controls unless it opts out.
    body: str = Field(allow_control_chars=True)


class Wide(BaseModel):
    a: str
    b: str
    c: str


class Floats(BaseModel):
    value: float


class Excluded(BaseModel):
    shown: str
    secret: str = Field(default="", exclude=True)


class Computed(BaseModel):
    first: str
    last: str

    @computed_field
    @property
    def full(self) -> str:
        return f"{self.first} {self.last}"


class Extras(BaseModel):
    model_config = {"extra": "allow"}
    known: str


CORPUS: list[tuple[str, BaseModel]] = [
    ("scalars", Scalars(s="hi", i=3, f=1.5, b=True)),
    ("scalars with None", Scalars(s="", i=-7, f=0.0, b=False, n=None)),
    (
        "temporal",
        Temporal(
            naive=datetime.datetime(2026, 3, 23, 14, 30, 45, 123456),
            aware=datetime.datetime(2026, 3, 23, 14, 30, 45, tzinfo=datetime.UTC),
            d=datetime.date(2026, 3, 23),
            t=datetime.time(14, 30, 45),
        ),
    ),
    (
        "temporal at a non-UTC offset",
        Temporal(
            naive=datetime.datetime(1, 1, 1),
            aware=datetime.datetime(
                2026,
                3,
                23,
                6,
                30,
                45,
                tzinfo=datetime.timezone(datetime.timedelta(hours=-6)),
            ),
            d=datetime.date(9999, 12, 31),
            t=datetime.time(0, 0, 0),
        ),
    ),
    (
        "decimal / uuid / bytes",
        Exotic(
            dec=decimal.Decimal("19.99"),
            uid=uuid.UUID("550e8400-e29b-41d4-a716-446655440000"),
            raw=b"bytes",
        ),
    ),
    ("enums", Enums(colour=Colour.RED, tier=Tier.PRO, level=Level.HIGH)),
    (
        "enums, other members",
        Enums(colour=Colour.BLUE, tier=Tier.FREE, level=Level.LOW),
    ),
    ("containers", Containers(tags=["a", "b"], meta={"x": 1})),
    ("empty containers", Containers(tags=[], meta={})),
    ("nested model", Nested(label="outer", inner=Inner(name="in", count=2))),
    (
        "list of models",
        NestedList(
            label="outer", items=[Inner(name="a", count=1), Inner(name="b", count=2)]
        ),
    ),
    ("empty list of models", NestedList(label="outer", items=[])),
    ("non-ASCII", Text(body="héllo wörld — 日本語 🎉  ")),
    ("escapes", Text(body='quote " backslash \\ newline \n tab \t control \x01')),
    ("empty string", Text(body="")),
    ("wide payload", Wide(a="x" * 3000, b="y" * 3000, c="z" * 3000)),
    ("float", Floats(value=1.7976931348623157e308)),
    ("negative zero", Floats(value=-0.0)),
    ("excluded field", Excluded(shown="visible", secret="hidden")),
    ("computed field", Computed(first="Ada", last="Lovelace")),
    ("extra values", Extras(known="k", surprise=7)),
]


# ---------------------------------------------------------------------------
# The parity sweep
# ---------------------------------------------------------------------------


def python_reference(inst: BaseModel) -> str:
    """model_dump_json's own slow path, driven directly.

    Not a re-implementation: the same dict-then-serialise the method falls back
    to, so the sweep compares the two paths rather than comparing the method
    with a second guess at what it should say.
    """
    data = inst.model_dump(mode="json")
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def test_every_shape_renders_identically() -> None:
    """Whatever path the method takes, its bytes are the same bytes."""
    for name, inst in CORPUS:
        got = inst.model_dump_json()
        want = python_reference(inst)
        check(
            f"{name}: identical to the Python rendering",
            got == want,
            f"{got!r} != {want!r}",
        )


def test_the_writer_itself_agrees_where_it_is_allowed_to_run() -> None:
    """On an eligible class, the native writer's own bytes match.

    The sweep above goes through the method, which may or may not have reached
    the writer. This calls the writer directly on every class the gate lets
    through, so a regression that quietly stopped taking the fast path cannot
    hide as a pass.
    """
    ran = 0
    for name, inst in CORPUS:
        cls = type(inst)
        if not (cls.__dhi_native_dump_ok__ and not inst.__pydantic_extra__):
            continue
        compiled = cls.__dhi_compiled_specs__
        if compiled is None:
            continue
        ran += 1
        native = dump_model_to_json(inst, compiled).decode("utf-8")
        want = python_reference(inst)
        check(
            f"{name}: native writer matches", native == want, f"{native!r} != {want!r}"
        )
    check(
        "the writer was exercised on a real share of the corpus",
        ran >= 10,
        f"ran on {ran}",
    )


def test_every_rendering_is_parseable_json() -> None:
    """A rendering nobody can parse is not a rendering."""
    for name, inst in CORPUS:
        text = inst.model_dump_json()
        try:
            json.loads(text)
        except ValueError as exc:
            check(f"{name}: parses as JSON", False, f"{exc}: {text[:120]!r}")
        else:
            check(f"{name}: parses as JSON", True)


# ---------------------------------------------------------------------------
# The gate: three ways a class stays on the Python path
# ---------------------------------------------------------------------------


def test_an_excluded_field_keeps_the_class_off_the_writer() -> None:
    """Field(exclude=True) means the value does not leave the process.

    The writer walks the compiled specs, which carry an excluded field like any
    other, so it would publish exactly the thing the model asked to withhold.
    Asserted on the output rather than only on the flag, because the flag is
    the mechanism and the absent value is the promise.
    """
    inst = Excluded(shown="visible", secret="hidden")
    check(
        "an excluded field keeps the class off the native dump",
        type(inst).__dhi_native_dump_ok__ is False,
    )
    check(
        "model_dump_json withholds it",
        inst.model_dump_json() == '{"shown":"visible"}',
        inst.model_dump_json(),
    )
    check(
        "model_dump withholds it too",
        inst.model_dump() == {"shown": "visible"},
        repr(inst.model_dump()),
    )
    # And the writer really would have leaked it, which is why the gate exists.
    leaked = dump_model_to_json(inst, type(inst).__dhi_compiled_specs__).decode("utf-8")
    check("the writer alone would have emitted it", "hidden" in leaked, leaked)


def test_a_computed_field_keeps_the_class_off_the_writer() -> None:
    """A computed field is a property, so no spec describes it."""
    inst = Computed(first="Ada", last="Lovelace")
    check(
        "a computed field keeps the class off the native dump",
        type(inst).__dhi_native_dump_ok__ is False,
    )
    check(
        "model_dump_json includes it",
        inst.model_dump_json()
        == '{"first":"Ada","last":"Lovelace","full":"Ada Lovelace"}',
        inst.model_dump_json(),
    )
    check(
        "model_dump includes it",
        inst.model_dump()
        == {
            "first": "Ada",
            "last": "Lovelace",
            "full": "Ada Lovelace",
        },
        repr(inst.model_dump()),
    )


def test_extra_values_keep_the_instance_off_the_writer() -> None:
    """Extras live on the instance, so the check is per call, not per class."""
    with_extra = Extras(known="k", surprise=7)
    without = Extras(known="k")
    check(
        "the class itself is eligible",
        type(with_extra).__dhi_native_dump_ok__ is True,
    )
    check(
        "an instance holding extras renders them",
        with_extra.model_dump_json() == '{"known":"k","surprise":7}',
        with_extra.model_dump_json(),
    )
    check(
        "model_dump renders them too",
        with_extra.model_dump() == {"known": "k", "surprise": 7},
        repr(with_extra.model_dump()),
    )
    check(
        "an instance holding none still renders",
        without.model_dump_json() == '{"known":"k"}',
        without.model_dump_json(),
    )


def test_a_field_outside_the_specs_keeps_the_class_off_the_writer() -> None:
    """A Decimal with a digit limit is not a native-init field.

    It leaves the class short of full-native, and the writer would drop it
    from the document entirely — the failure mode this gate exists to stop.
    (A plain Decimal or UUID field IS native now: exact instances pass the
    native check and anything else goes through the shared coercer.)
    """
    exotic = OffSpec(
        dec=decimal.Decimal("19.99"),
        uid=uuid.UUID("550e8400-e29b-41d4-a716-446655440000"),
        raw=b"bytes",
    )
    check(
        "a class with a field outside the specs is not eligible",
        type(exotic).__dhi_native_dump_ok__ is False,
    )
    rendered = json.loads(exotic.model_dump_json())
    check(
        "every field survives the Python path",
        sorted(rendered) == ["dec", "raw", "uid"],
        repr(rendered),
    )


# ---------------------------------------------------------------------------
# The two corrected renderings
# ---------------------------------------------------------------------------


def test_the_output_is_compact() -> None:
    """No space after a comma or a colon, whichever path ran.

    The two paths have to agree byte for byte or the method's output would
    depend on an eligibility flag the caller cannot see. Compact is the side
    they agree on, and the side every other JSON surface here already takes.
    """
    eligible = Scalars(s="hi", i=3, f=1.5, b=True)
    check(
        "the eligible class takes the writer",
        type(eligible).__dhi_native_dump_ok__ is True,
    )
    check(
        "eligible output is compact",
        eligible.model_dump_json() == '{"s":"hi","i":3,"f":1.5,"b":true,"n":null}',
        eligible.model_dump_json(),
    )
    ineligible = Computed(first="Ada", last="Lovelace")
    check(
        "ineligible output is compact too",
        ", " not in ineligible.model_dump_json()
        and '": ' not in ineligible.model_dump_json(),
        ineligible.model_dump_json(),
    )


def test_an_indent_still_indents() -> None:
    """The one way to ask for anything other than compact."""
    inst = Scalars(s="hi", i=3, f=1.5, b=True)
    pretty = inst.model_dump_json(indent=2)
    check("an indent produces newlines", "\n" in pretty, pretty)
    check("an indent still parses", json.loads(pretty)["s"] == "hi", pretty)


def test_non_finite_floats_round_trip() -> None:
    """A float must come back a float, on both writers.

    The native writer answers the no-arguments call; an indent sends the same
    model through `model_dump(mode="json")` and the stdlib. Both must write the
    bare token, and `model_validate_json` must read it back to the same model.
    """
    for value, token in (
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (float("nan"), "NaN"),
    ):
        inst = Floats(value=value)
        text = inst.model_dump_json()
        check(
            f"{token} renders as the bare token",
            text == '{"value":' + token + "}",
            text,
        )
        for label, doc in (
            ("native", text),
            ("indent", inst.model_dump_json(indent=1)),
        ):
            restored = json.loads(doc)["value"]
            check(
                f"{token} ({label}) reads back as a float, not a str",
                isinstance(restored, float)
                and (math.isnan(restored) if token == "NaN" else restored == value),
                repr(restored),
            )
            again = Floats.model_validate_json(doc).value
            check(
                f"{token} ({label}) survives model_validate_json",
                isinstance(again, float)
                and (math.isnan(again) if token == "NaN" else again == value),
                repr(again),
            )
        dumped = inst.model_dump(mode="json")["value"]
        check(
            f"{token}: model_dump(mode='json') keeps the float",
            isinstance(dumped, float)
            and (math.isnan(dumped) if token == "NaN" else dumped == value),
            repr(dumped),
        )
    finite = Floats(value=1.5)
    check(
        "a finite float is still a JSON number",
        finite.model_dump_json() == '{"value":1.5}',
        finite.model_dump_json(),
    )


# ---------------------------------------------------------------------------
# Arguments still route to the Python path
# ---------------------------------------------------------------------------


def test_arguments_are_honoured() -> None:
    """Every keyword the writer cannot express sends the call the long way."""
    inst = Scalars(s="hi", i=3, f=1.5, b=True, n=None)
    check(
        "exclude_none drops the null",
        inst.model_dump_json(exclude_none=True) == '{"s":"hi","i":3,"f":1.5,"b":true}',
        inst.model_dump_json(exclude_none=True),
    )
    check(
        "exclude names a field out",
        inst.model_dump_json(exclude={"s", "n"}) == '{"i":3,"f":1.5,"b":true}',
        inst.model_dump_json(exclude={"s", "n"}),
    )
    check(
        "include names the only fields in",
        inst.model_dump_json(include={"i"}) == '{"i":3}',
        inst.model_dump_json(include={"i"}),
    )
    check(
        "exclude_defaults drops the default",
        '"n"' not in inst.model_dump_json(exclude_defaults=True),
        inst.model_dump_json(exclude_defaults=True),
    )


def main() -> int:
    print("\n── model_dump_json native-writer parity ──\n")
    for test in (
        test_every_shape_renders_identically,
        test_the_writer_itself_agrees_where_it_is_allowed_to_run,
        test_every_rendering_is_parseable_json,
        test_an_excluded_field_keeps_the_class_off_the_writer,
        test_a_computed_field_keeps_the_class_off_the_writer,
        test_extra_values_keep_the_instance_off_the_writer,
        test_a_field_outside_the_specs_keeps_the_class_off_the_writer,
        test_the_output_is_compact,
        test_an_indent_still_indents,
        test_non_finite_floats_round_trip,
        test_arguments_are_honoured,
    ):
        test()

    print(f"\nResults: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
