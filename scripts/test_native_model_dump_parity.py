"""The native python-mode ``model_dump()`` returns what the Python ``model_dump()`` returns, nested models included.

# hyper-test: unit

Run: uv run hyper-test native_model_dump_parity

What was wrong
--------------
``BaseModel.model_dump()`` with no options hands a class whose compiled specs
are its whole answer (``__dhi_native_dump_ok__``, no extras) to the native
``dump_model_compiled``. That walk made its own rules for the values inside:

* a typed nested model (``inner: Inner``, ``list[Inner]``, ``A | B``) was
  walked through ITS compiled specs whatever its class was — the checks the
  Python gate makes for the top-level class were never made for a nested one.
  A nested ``@computed_field`` was dropped, a nested ``Field(exclude=True)``
  value was published, a nested model's ``extra`` values were dropped;
* a model one level into an untyped ``dict`` or ``list`` field stayed a model
  instance, where the Python path returns its ``model_dump()``;
* a list or dict field's value was the instance's own object, where the Python
  path returns a new one — mutating the dump mutated the model.

What the platform does now
--------------------------
Each field value is what ``BaseModel._dump_field_value`` makes of it in python
mode (every model at any depth is its own dump); a nested model is walked
natively only on the terms of the top-level gate (``nestedWalkAnswers``) and
is otherwise dumped by its own ``model_dump()``.

What this proves
----------------
Over typed nested, optional nested, list-of-nested, union-of-models, aliased,
computed-field, excluded-field, extras-allowed and no-specs members, typed and
one or two levels into untyped containers, the native dump (the outer classes
take it) equals the Python dump of the same instance, and the nested parts are
exactly each member's own dump.

Peak RSS: under 60 MB — every value is a few fields.
"""

from __future__ import annotations

import datetime as dt
import decimal

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field


class Plain(BaseModel):
    a: int
    when: dt.date


class Aliased(BaseModel):
    name: str = Field(alias="Name")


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


class Patterned(BaseModel):
    # A pattern keeps the field off the native specs, so the class has none.
    code: str = Field(pattern=r"[A-Z]+")


class Other(BaseModel):
    b: str


class TypedNest(BaseModel):
    plain: Plain
    aliased: Aliased
    computed: Computed
    withheld: Withheld
    extras: Extras
    patterned: Patterned
    either: Computed | Other
    many: list[Withheld]


class OptionalNest(BaseModel):
    # An optional nested model is not on the native specs, so this class is
    # dumped by the Python path — here it is a MEMBER of a native outer class.
    inner: Withheld | None = None
    missing: Computed | None = None


class UntypedNest(BaseModel):
    bag: dict
    rows: list
    tags: list[str]
    amount: decimal.Decimal


def _members() -> tuple[BaseModel, ...]:
    return (
        Plain(a=1, when=dt.date(2024, 2, 29)),
        Aliased(Name="n"),
        Computed(a=2),
        Withheld(shown=1, secret="s"),
        Extras(a=1, more="m"),
        Patterned(code="AB"),
        Other(b="o"),
        OptionalNest(inner=Withheld(shown=2, secret="t")),
    )


def _typed() -> TypedNest:
    return TypedNest(
        plain=Plain(a=1, when=dt.date(2024, 2, 29)),
        aliased=Aliased(Name="n"),
        computed=Computed(a=3),
        withheld=Withheld(shown=1, secret="s"),
        extras=Extras(a=1, more="m"),
        patterned=Patterned(code="XY"),
        either=Computed(a=4),
        many=[Withheld(shown=5, secret="u"), Withheld(shown=6, secret="v")],
    )


def _untyped() -> UntypedNest:
    members = _members()
    return UntypedNest(
        bag={f"m{i}": m for i, m in enumerate(members)} | {"deep": [members[2]]},
        rows=[*members, [members[3]]],
        tags=["x", "y"],
        amount=decimal.Decimal("1.10"),
    )


def _python_dump(model: BaseModel) -> dict[str, object]:
    """The Python path of the same call: an exclude naming no field changes
    nothing the dump holds and keeps the native walk out of it."""
    return model.model_dump(exclude={"__no_such_field__"})


def test_the_outer_classes_take_the_native_dump() -> None:
    for box in (_typed(), _untyped()):
        check(
            f"{type(box).__name__} takes the native dump",
            type(box).__dhi_native_dump_ok__ and not box.__pydantic_extra__,
        )


def test_native_equals_python() -> None:
    for box in (_typed(), _untyped()):
        native = box.model_dump()
        python = _python_dump(box)
        check(
            f"{type(box).__name__}: the native dump is the Python dump",
            native == python,
            f"native={native!r}\npython={python!r}",
        )


def test_typed_nested_models_keep_their_own_rules() -> None:
    dumped = _typed().model_dump()
    expected: dict[str, object] = {
        "plain": {"a": 1, "when": dt.date(2024, 2, 29)},
        "aliased": {"name": "n"},
        "computed": {"a": 3, "doubled": 6},
        "withheld": {"shown": 1},
        "extras": {"a": 1, "more": "m"},
        "patterned": {"code": "XY"},
        "either": {"a": 4, "doubled": 8},
        "many": [{"shown": 5}, {"shown": 6}],
    }
    for key, want in expected.items():
        check(
            f"typed nested {key!r} is its own dump",
            dumped[key] == want,
            repr(dumped[key]),
        )


def test_untyped_members_are_their_own_dump() -> None:
    box = _untyped()
    dumped = box.model_dump()
    members = _members()
    for i, member in enumerate(members):
        own = member.model_dump()
        check(
            f"{type(member).__name__} in an untyped dict is its own dump",
            dumped["bag"][f"m{i}"] == own,
            repr(dumped["bag"][f"m{i}"]),
        )
        check(
            f"{type(member).__name__} in an untyped list is its own dump",
            dumped["rows"][i] == own,
            repr(dumped["rows"][i]),
        )
    # Two levels in, a model is its own dump too, on both paths.
    check(
        "a model two levels into an untyped dict is its own dump",
        dumped["bag"]["deep"][0] == members[2].model_dump()
        and dumped["rows"][-1][0] == members[3].model_dump(),
        repr(dumped["bag"]["deep"][0]),
    )
    check(
        "a list or dict field's dump is a new object, not the model's own",
        dumped["tags"] is not box.tags
        and dumped["bag"] is not box.bag
        and dumped["rows"] is not box.rows
        and dumped["tags"] == ["x", "y"],
        repr(dumped["tags"]),
    )


def main() -> bool:
    test_the_outer_classes_take_the_native_dump()
    test_native_equals_python()
    test_typed_nested_models_keep_their_own_rules()
    test_untyped_members_are_their_own_dump()
    return finish()


if __name__ == "__main__":
    run_main(main)
