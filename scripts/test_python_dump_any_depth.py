"""A python-mode model_dump() dumps every nested model at any depth, and leaves out a field nobody set.

# hyper-test: unit

Run: uv run hyper-test python_dump_any_depth

What was wrong
--------------
Python-mode ``model_dump()`` (``BaseModel._dump_field_value``, and its native
mirror ``dump_model_compiled`` in ``zig/src/model_validator.zig``) replaced a
model by its dump only when it was the field's value or an item ONE level
into a list or dict field. A model two or more levels into a container
(``list[list[M]]``, ``dict[str, list[M]]``, ``list[dict[str, M]]``, an
untyped ``list``/``dict`` holding containers of models, a tuple or set of
models), a model a computed field returns, and a model held as an extra value
stayed the model instance, where pydantic's python-mode dump makes every
nested model its dict at any depth. Containers past the first level were the
model's own objects, so changing the dump changed the model.

A field the instance holds no value for (``model_construct`` without a
required field) was skipped by the native dump but written as ``None`` by the
Python path (``getattr(self, name, None)``) — a value nobody set, and the two
paths disagreed. Pydantic's ``model_construct`` leaves such a field unset and
its dumps leave it out.

What the platform does now
--------------------------
Both paths make each value the same way (``_python_form`` / ``dumpValue``):
every model, at any depth, is its own ``model_dump()`` under the call's
options; every container around it is rebuilt fresh — a list as a list, a
dict as a dict with the same keys, a tuple as a tuple, a set as a set and a
frozenset as a frozenset (subclasses as the base container). A set whose
member dumps to a dict raises TypeError (a dict is unhashable), as pydantic's
python-mode dump of a set of models does. A field with no value is left out
of ``model_dump`` and ``model_dump_json`` on both paths. Nesting past the
native walk's ceiling hands the dump to the Python path, which makes the same
values.

What this proves
----------------
Over that corpus the native dump equals the Python dump of the same instance
and equals the pydantic-shaped expectation spelled out here; every container
in the dump is a new object and mutating the dump leaves the model as it
was; options reach a deep model; a set of models raises TypeError on both
paths; a nest past the ceiling and a list holding itself are answered by the
Python path (the dump, and RecursionError) rather than the native one; an
unset field is absent from both dumps and both JSON documents.

Peak RSS: under 60 MB — every value is a few fields.
"""

from __future__ import annotations

import json

from hyperdjango import _hyperdjango_native as _dhi_native
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field

# One past the native walk's ceiling (json_writer.RESPONSE_MAX_DEPTH = 64).
PAST_NATIVE_DEPTH = 80


class M(BaseModel):
    a: int
    note: str | None = None


class Aliased(BaseModel):
    name: str = Field(alias="Name")
    note: str | None = None


class TypedDeep(BaseModel):
    grid: list[list[M]]
    groups: dict[str, list[M]]
    rows: list[dict[str, M]]


class UntypedDeep(BaseModel):
    bag: dict
    rows: list


class Computes(BaseModel):
    a: int

    @computed_field
    @property
    def pair(self) -> list[list[M]]:
        return [[M(a=self.a)], [M(a=self.a + 1)]]


class Extras(BaseModel):
    model_config = {"extra": "allow"}
    a: int


class OptionsBox(BaseModel):
    bag: dict


def _m(a: int) -> M:
    return M(a=a)


def _d(a: int) -> dict[str, int | None]:
    return {"a": a, "note": None}


def _python_dump(model: BaseModel) -> dict[str, object]:
    """The Python path of the same call: an exclude naming no field changes
    nothing the dump holds and keeps the native walk out of it."""
    return model.model_dump(exclude={"__no_such_field__"})


def _typed() -> TypedDeep:
    return TypedDeep(
        grid=[[_m(1), _m(2)], [_m(3)]],
        groups={"x": [_m(4)], "y": []},
        rows=[{"k": _m(5)}, {}],
    )


def _untyped() -> UntypedDeep:
    return UntypedDeep(
        bag={
            "list_in_dict": [_m(1)],
            "dict_in_list_in_dict": [{"k": _m(2)}],
            "tuple": (_m(3), 7),
            "frozen_plain": frozenset({1, 2}),
            "set_plain": {"s"},
            "three": [[[_m(4)]]],
        },
        rows=[[_m(5)], ({"t": _m(6)},), [], "text"],
    )


def test_outer_classes_take_the_native_dump() -> None:
    # A typed container of models is read through its container coercer and
    # carried on the native spec, so TypedDeep takes the native dump too; held
    # inside an UntypedDeep it is reached by the native walk, which hands it to
    # its own model_dump(). The Python path is driven explicitly below, so
    # both paths are still compared for every shape.
    check("UntypedDeep takes the native dump", UntypedDeep.__dhi_native_dump_ok__)
    check("TypedDeep takes the native dump", TypedDeep.__dhi_native_dump_ok__)
    holder = UntypedDeep(bag={"typed": [_typed()]}, rows=[])
    check(
        "a TypedDeep inside a native class dumps the same on both paths",
        holder.model_dump()
        == _python_dump(holder)
        == {"bag": {"typed": [_typed().model_dump()]}, "rows": []},
        repr(holder.model_dump()),
    )


def test_typed_containers_dump_at_any_depth() -> None:
    box = _typed()
    want = {
        "grid": [[_d(1), _d(2)], [_d(3)]],
        "groups": {"x": [_d(4)], "y": []},
        "rows": [{"k": _d(5)}, {}],
    }
    for label, dumped in (("native", box.model_dump()), ("python", _python_dump(box))):
        check(
            f"{label}: typed containers two levels deep hold dumps",
            dumped == want,
            repr(dumped),
        )


def test_untyped_containers_dump_at_any_depth() -> None:
    box = _untyped()
    want = {
        "bag": {
            "list_in_dict": [_d(1)],
            "dict_in_list_in_dict": [{"k": _d(2)}],
            "tuple": (_d(3), 7),
            "frozen_plain": frozenset({1, 2}),
            "set_plain": {"s"},
            "three": [[[_d(4)]]],
        },
        "rows": [[_d(5)], ({"t": _d(6)},), [], "text"],
    }
    native = box.model_dump()
    python = _python_dump(box)
    for label, dumped in (("native", native), ("python", python)):
        check(
            f"{label}: untyped containers hold dumps at every depth",
            dumped == want,
            repr(dumped),
        )
        bag = dumped["bag"]
        check(
            f"{label}: a tuple stays a tuple, a frozenset a frozenset, a set a set",
            type(bag["tuple"]) is tuple
            and type(bag["frozen_plain"]) is frozenset
            and type(bag["set_plain"]) is set
            and type(dumped["rows"][1]) is tuple,
            repr(bag),
        )
    check("native dump equals the Python dump", native == python)


def test_containers_are_fresh_copies() -> None:
    box = _untyped()
    for label, dumped in (("native", box.model_dump()), ("python", _python_dump(box))):
        bag, rows = dumped["bag"], dumped["rows"]
        fresh = (
            bag is not box.bag
            and rows is not box.rows
            and bag["list_in_dict"] is not box.bag["list_in_dict"]
            and bag["dict_in_list_in_dict"][0] is not box.bag["dict_in_list_in_dict"][0]
            and bag["three"][0] is not box.bag["three"][0]
            and bag["three"][0][0] is not box.bag["three"][0][0]
            and bag["set_plain"] is not box.bag["set_plain"]
            and rows[0] is not box.rows[0]
            and rows[2] is not box.rows[2]
        )
        check(f"{label}: every container in the dump is a new object", fresh)
        bag["three"][0][0].append("x")
        bag["set_plain"].add("y")
        rows[2].append(1)
        check(
            f"{label}: mutating the dump leaves the model as it was",
            box.bag["three"][0][0] == [_m(4)]
            and box.bag["set_plain"] == {"s"}
            and box.rows[2] == [],
            repr(box.bag),
        )


def test_computed_field_and_extras_dump_their_models() -> None:
    dumped = Computes(a=1).model_dump()
    check(
        "a computed field's models are dumped at any depth",
        dumped == {"a": 1, "pair": [[_d(1)], [_d(2)]]},
        repr(dumped),
    )
    extras = Extras(a=1, one=_m(2), deep={"k": [_m(3)]})
    dumped = extras.model_dump()
    check(
        "extra values' models are dumped at any depth",
        dumped == {"a": 1, "one": _d(2), "deep": {"k": [_d(3)]}},
        repr(dumped),
    )
    check(
        "an extra container in the dump is a new object",
        dumped["deep"] is not extras.__pydantic_extra__["deep"]
        and dumped["deep"]["k"] is not extras.__pydantic_extra__["deep"]["k"],
    )


def test_options_reach_a_deep_model() -> None:
    box = OptionsBox(bag={"k": [[Aliased(Name="n")]], "t": (Aliased(Name="m"),)})
    dumped = box.model_dump(by_alias=True, exclude_none=True)
    check(
        "by_alias + exclude_none apply to a model three levels in and in a tuple",
        dumped == {"bag": {"k": [[{"Name": "n"}]], "t": ({"Name": "m"},)}},
        repr(dumped),
    )


def test_a_set_of_models_is_refused_on_both_paths() -> None:
    box = UntypedDeep(bag={"s": {_m(1)}}, rows=[])
    for label, dump in (
        ("native", box.model_dump),
        ("python", lambda: _python_dump(box)),
    ):
        try:
            dump()
            refused = ""
        except TypeError as exc:
            refused = str(exc)
        check(
            f"{label}: a set member that dumps to a dict raises TypeError",
            "unhashable" in refused and "dict" in refused,
            refused,
        )
    frozen = UntypedDeep(bag={}, rows=[frozenset({_m(2)})])
    try:
        frozen.model_dump()
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check("a frozenset of models raises TypeError", "unhashable" in refused, refused)


def test_past_the_native_ceiling_the_python_path_answers() -> None:
    nest: list[object] = [_m(9)]
    want: list[object] = [_d(9)]
    for _ in range(PAST_NATIVE_DEPTH):
        nest = [nest]
        want = [want]
    box = UntypedDeep(bag={}, rows=nest)
    check(
        "the native walk hands a nest past its ceiling back (None)",
        _dhi_native.dump_model_compiled(box, UntypedDeep.__dhi_compiled_specs__)
        is None,
    )
    check(
        "model_dump answers it with the model dumped at the bottom",
        box.model_dump() == {"bag": {}, "rows": want},
    )
    loop: list[object] = []
    loop.append(loop)
    looped = UntypedDeep.model_construct(bag={}, rows=loop)
    try:
        looped.model_dump()
        outcome = "returned"
    except RecursionError:
        outcome = "RecursionError"
    check("a list holding itself raises RecursionError", outcome == "RecursionError")


def test_an_unset_field_is_left_out() -> None:
    partial = M.model_construct(note="n")
    check("M takes the native dump", M.__dhi_native_dump_ok__)
    for label, dumped in (
        ("native", partial.model_dump()),
        ("python", _python_dump(partial)),
        ("json mode", partial.model_dump(mode="json")),
    ):
        check(
            f"{label}: a field nobody set is absent, not None",
            dumped == {"note": "n"},
            repr(dumped),
        )
    native_json = partial.model_dump_json()
    python_json = partial.model_dump_json(exclude={"__no_such_field__"})
    check(
        "model_dump_json leaves it out on both paths",
        native_json == python_json == '{"note":"n"}',
        f"{native_json} / {python_json}",
    )
    options = partial.model_dump(exclude_none=True, exclude_defaults=True)
    check("with options it is still absent", options == {"note": "n"}, repr(options))
    nested = UntypedDeep(bag={"p": [partial]}, rows=[])
    check(
        "a nested partial model is dumped without the unset field",
        nested.model_dump()
        == _python_dump(nested)
        == {"bag": {"p": [{"note": "n"}]}, "rows": []},
        repr(nested.model_dump()),
    )
    check(
        "the JSON documents agree for the nested partial",
        nested.model_dump_json()
        == json.dumps(nested.model_dump(mode="json"), separators=(",", ":")),
        nested.model_dump_json(),
    )


def main() -> bool:
    test_outer_classes_take_the_native_dump()
    test_typed_containers_dump_at_any_depth()
    test_untyped_containers_dump_at_any_depth()
    test_containers_are_fresh_copies()
    test_computed_field_and_extras_dump_their_models()
    test_options_reach_a_deep_model()
    test_a_set_of_models_is_refused_on_both_paths()
    test_past_the_native_ceiling_the_python_path_answers()
    test_an_unset_field_is_left_out()
    return finish()


if __name__ == "__main__":
    run_main(main)
