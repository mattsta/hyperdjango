"""A model nested inside another model's JSON form is its own JSON form, on both writers, byte for byte.

# hyper-test: unit

Run: uv run hyper-test nested_model_json_parity

What was wrong
--------------
A model's JSON form has two writers — the native walk behind
``model_dump_json`` and the Python path (``model_dump(mode="json")``, the
``indent`` path) — and they disagreed about a model nested inside it:

* Below one level of an untyped container (a model in a list in a list, a
  model in a dict in a list, ...) the Python path's ``_serialize_for_json``
  had no model branch and fell through to ``str(model)`` — its repr, which
  reads back as a string. The native writer called the model's plain
  ``model_dump()``.
* That plain ``model_dump()`` hands back Python values with the nested
  model's field types gone, so a nested ``dict[int, V]`` field — whose keys
  that model's own JSON form spells as text — was refused as a non-str key.
* The native walk of a TYPED nested field (``inner: Inner``) walked the
  nested class's compiled specs whatever that class was: a nested
  ``@computed_field`` was dropped, a nested ``exclude=True`` field written,
  a nested model's ``extra`` values dropped — the checks ``model_dump_json``
  makes for the top-level class were never made for a nested one.

What the platform does now
--------------------------
A model met anywhere inside a model's JSON form is written as its own
``model_dump(mode="json")`` — ITS field rules, its own key permission among
them — on the Python path and on the native path's generic model mode; the
native typed walk takes a nested model's specs only on the terms it takes the
top-level one (``__dhi_native_dump_ok__``, no extras) and otherwise writes it
the same way.

What this proves
----------------
Over a corpus of nested shapes — typed, in untyped containers at depth, with
a spelled-key field, an enum-keyed field, a computed field, an excluded
field, extras, a zoned datetime, a Decimal, a timedelta, a class with no
compiled specs — the native document and the Python document are identical
bytes, the nested model's part of it is exactly that model's own JSON form,
and a nested refusal reads the same on both.

Peak RSS: under 60 MB — every document is a few hundred bytes.
"""

from __future__ import annotations

import datetime as dt
import decimal
import enum
import json
import zoneinfo

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field


class Colour(enum.StrEnum):
    RED = "red"


class Level(enum.IntEnum):
    LOW = 1


class IntKeys(BaseModel):
    keys: dict[int, str]


class EnumKeys(BaseModel):
    colours: dict[Colour, int]
    levels: dict[Level, str]


class Computed(BaseModel):
    a: int

    @computed_field
    @property
    def doubled(self) -> int:
        return self.a * 2


class Withheld(BaseModel):
    shown: int
    secret: str = Field(exclude=True)


class Extras(BaseModel):
    model_config = {"extra": "allow"}
    a: int


class Scalars(BaseModel):
    when: dt.datetime
    amount: decimal.Decimal
    span: dt.timedelta


class Patterned(BaseModel):
    # A pattern keeps the field off the native specs, so the class has none.
    code: str = Field(pattern=r"[A-Z]+")


class TypedNest(BaseModel):
    int_keys: IntKeys
    computed: Computed
    withheld: Withheld
    extras: Extras
    scalars: Scalars
    patterned: Patterned


class ListNest(BaseModel):
    items: list[IntKeys]


class UntypedNest(BaseModel):
    bag: dict
    rows: list


NEW_YORK = zoneinfo.ZoneInfo("America/New_York")


def _scalars() -> Scalars:
    return Scalars(
        when=dt.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=NEW_YORK),
        amount=decimal.Decimal("1.10"),
        span=dt.timedelta(days=1, microseconds=1),
    )


def _members() -> tuple[BaseModel, ...]:
    return (
        IntKeys(keys={1: "a", -2: "b"}),
        EnumKeys(colours={Colour.RED: 1}, levels={Level.LOW: "x"}),
        Computed(a=2),
        Withheld(shown=1, secret="s"),
        Extras(a=1, more="m"),
        _scalars(),
        Patterned(code="AB"),
    )


def _corpus() -> tuple[tuple[str, BaseModel], ...]:
    members = _members()
    return (
        (
            "typed nested fields",
            TypedNest(
                int_keys=IntKeys(keys={7: "a"}),
                computed=Computed(a=3),
                withheld=Withheld(shown=1, secret="s"),
                extras=Extras(a=1, more="m"),
                scalars=_scalars(),
                patterned=Patterned(code="XY"),
            ),
        ),
        ("a typed list of models", ListNest(items=[IntKeys(keys={1: "a"})])),
        (
            "models one level down in untyped containers",
            UntypedNest(
                bag={f"m{i}": m for i, m in enumerate(members)}, rows=list(members)
            ),
        ),
        (
            "models at depth in untyped containers",
            UntypedNest(
                bag={"deep": [{"x": [m]} for m in members]},
                rows=[[m] for m in members] + [(members[0], members[1])],
            ),
        ),
    )


def _python_document(box: BaseModel) -> str:
    return json.dumps(
        box.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
    )


def _own_form(model: BaseModel) -> str:
    return json.dumps(
        model.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
    )


def test_both_writers_agree_byte_for_byte() -> None:
    for name, box in _corpus():
        check(
            f"{name}: the outer class takes the native writer",
            type(box).__dhi_native_dump_ok__,
        )
        native = box.model_dump_json()
        python = _python_document(box)
        check(
            f"{name}: native and Python documents are the same bytes",
            native == python,
            f"native={native}\npython={python}",
        )


def test_a_nested_model_is_its_own_json_form() -> None:
    members = _members()
    box = UntypedNest(bag={"deep": [[m] for m in members]}, rows=[])
    document = json.loads(box.model_dump_json())
    for member, written in zip(members, document["bag"]["deep"], strict=True):
        check(
            f"{type(member).__name__} two levels down is its own JSON form",
            json.dumps(written[0], separators=(",", ":"), ensure_ascii=False)
            == _own_form(member),
            repr(written[0]),
        )
    typed = json.loads(
        TypedNest(
            int_keys=IntKeys(keys={7: "a"}),
            computed=Computed(a=3),
            withheld=Withheld(shown=1, secret="s"),
            extras=Extras(a=1, more="m"),
            scalars=_scalars(),
            patterned=Patterned(code="XY"),
        ).model_dump_json()
    )
    check(
        "a typed nested computed field is written",
        typed["computed"] == {"a": 3, "doubled": 6},
        repr(typed["computed"]),
    )
    check(
        "a typed nested excluded field is withheld",
        typed["withheld"] == {"shown": 1},
        repr(typed["withheld"]),
    )
    check(
        "a typed nested model's extras are written",
        typed["extras"] == {"a": 1, "more": "m"},
        repr(typed["extras"]),
    )
    check(
        "a typed nested dict[int, V] is spelled",
        typed["int_keys"] == {"keys": {"7": "a"}},
        repr(typed["int_keys"]),
    )


class NoneKeyed(BaseModel):
    loose: dict


def test_a_nested_refusal_reads_the_same_on_both_writers() -> None:
    box = UntypedNest(bag={"m": [NoneKeyed(loose={None: 1})]}, rows=[])
    messages: list[str] = []
    for write in (box.model_dump_json, lambda: _python_document(box)):
        try:
            text = write()
        except TypeError as exc:
            messages.append(str(exc))
        else:
            messages.append(f"WROTE {text}")
    check(
        "a None key inside a nested model is refused alike by both writers",
        messages[0]
        == messages[1]
        == "a JSON object key must be str, not NoneType: it would read back as its text",
        repr(messages),
    )


def main() -> bool:
    test_both_writers_agree_byte_for_byte()
    test_a_nested_model_is_its_own_json_form()
    test_a_nested_refusal_reads_the_same_on_both_writers()
    return finish()


if __name__ == "__main__":
    run_main(main)
