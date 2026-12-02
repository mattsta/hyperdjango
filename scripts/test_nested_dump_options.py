"""The options of a model_dump / model_dump_json call apply to every model inside the dump, at any depth.

# hyper-test: unit

Run: uv run hyper-test nested_dump_options

What was wrong
--------------
``model_dump`` passed ``by_alias``, ``exclude_unset``, ``exclude_defaults`` and
``exclude_none`` to a model that is a field's value or an item one level into
a list or dict field (``_dump_field_value``), and to nothing else. In the JSON
form a model deeper than that — a model in a list in a dict field, a model a
computed field returns, a model among a model's ``extra`` values — was written
by ``_serialize_for_json`` as ``model_dump(mode="json")`` with every option at
its default: under ``by_alias=True`` the same class was keyed by alias at one
depth and by field name at the next, and ``exclude_none`` left the Nones in.

The rule, as pydantic documents it: these options govern the whole dump, so
they apply recursively to every nested model, whatever holds it.
(``include`` and ``exclude`` name the outer model's own fields and stay with
it.) The native writers answer only a call with none of the options set
(their gate), so both writers write the same document for any call.

What this proves
----------------
For each option set, a model met at every depth and through every carrier —
typed field, one level into untyped dict and list fields, two and three
levels in, a computed field's value, an extra value — is written as exactly
that model's own dump under the same options, on the ``model_dump(mode="json")``
path and on ``model_dump_json``; the python-mode dump applies them at every
one of those places too; and a call with no options still has the native and Python
documents agree byte for byte.

Peak RSS: under 60 MB — every document is a few hundred bytes.
"""

from __future__ import annotations

import json

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field


class Inner(BaseModel):
    name: str = Field(alias="Name")
    note: str | None = None
    count: int = 0


class Outer(BaseModel):
    model_config = {"extra": "allow"}
    typed: Inner
    bag: dict
    rows: list

    @computed_field
    @property
    def picked(self) -> Inner:
        return Inner(Name="p", count=3)


class NoOptions(BaseModel):
    bag: dict
    rows: list


def _inner() -> Inner:
    return Inner(Name="n", note=None)


def _outer() -> Outer:
    return Outer(
        typed=_inner(),
        bag={"one": _inner(), "deep": [{"x": [_inner()]}]},
        rows=[_inner(), [_inner()], ({"t": _inner()},)],
        stray=_inner(),
    )


OPTION_SETS: tuple[dict[str, bool], ...] = (
    {"by_alias": True},
    {"exclude_none": True},
    {"exclude_defaults": True},
    {"exclude_unset": True},
    {
        "by_alias": True,
        "exclude_none": True,
        "exclude_defaults": True,
        "exclude_unset": True,
    },
)


def _places(document: dict[str, object]) -> dict[str, object]:
    """Every place a nested Inner lands in the outer document."""
    bag = document["bag"]
    rows = document["rows"]
    assert isinstance(bag, dict) and isinstance(rows, list)
    return {
        "typed field": document["typed"],
        "one level into a dict": bag["one"],
        "three levels into a dict": bag["deep"][0]["x"][0],
        "one level into a list": rows[0],
        "two levels into a list": rows[1][0],
        "in a dict in a tuple in a list": rows[2][0]["t"],
        "a computed field's value": document["picked"],
        "an extra value": document["stray"],
    }


def test_json_form_applies_options_at_every_depth() -> None:
    model = _outer()
    for options in OPTION_SETS:
        label = "+".join(sorted(options))
        document = model.model_dump(mode="json", **options)
        for place, written in _places(document).items():
            own = (
                Inner(Name="p", count=3)
                if place == "a computed field's value"
                else _inner()
            ).model_dump(mode="json", **options)
            check(
                f"{label}: Inner {place} is its own dump under the options",
                written == own,
                f"{written!r} want {own!r}",
            )
        text = model.model_dump_json(**options)
        check(
            f"{label}: model_dump_json is the JSON-mode dump",
            text == json.dumps(document, separators=(",", ":"), ensure_ascii=False),
            text,
        )


def test_python_mode_applies_options_at_every_depth() -> None:
    model = _outer()
    document = model.model_dump(by_alias=True, exclude_none=True)
    for place, written in _places(document).items():
        own = (
            Inner(Name="p", count=3)
            if place == "a computed field's value"
            else _inner()
        ).model_dump(by_alias=True, exclude_none=True)
        check(
            f"python mode: Inner {place} is its own dump under the options",
            written == own,
            f"{written!r} want {own!r}",
        )


def test_no_options_both_writers_agree() -> None:
    box = NoOptions(bag={"d": [{"x": [_inner()]}]}, rows=[[_inner()]])
    check(
        "the outer class takes the native writer",
        NoOptions.__dhi_native_dump_ok__,
    )
    native = box.model_dump_json()
    python = json.dumps(
        box.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
    )
    check("no options: native and Python documents agree", native == python, native)
    check(
        "no options: a deep model is written by field name with its None",
        '{"name":"n","note":null,"count":0}' in native,
        native,
    )


def main() -> bool:
    test_json_form_applies_options_at_every_depth()
    test_python_mode_applies_options_at_every_depth()
    test_no_options_both_writers_agree()
    return finish()


if __name__ == "__main__":
    run_main(main)
