# hyper-test: unit
"""An element's own constraints are applied to every element of a collection.

What was wrong. ``list[Annotated[str, Field(pattern=...)]]`` — the natural way
to say "a list of key names" — failed class creation with ``TypeError:
cannot use 'typing._AnnotatedAlias' as a frozendict key``: the native
collection lookup hashed the element annotation, and a ``FieldInfo`` does not
hash. With hashable metadata (``Annotated[int, Gt(0)]``) the class built and
was worse: the element reader unwrapped ``Annotated`` and dropped its
metadata, the item loop compared the element type against ``int``/``str`` and
matched nothing, so the elements were not checked at all — not the bound, not
even their type. Separately, a collection read through its container coercer
(``list[Decimal]``) that ALSO declared a length bound fell from the coerced
native plan to the bare-collection plan, which checks the container and its
length and reads no element.

What the fix is. An ``Annotated`` element is read by the validator its own
metadata builds — the one the same annotation gets as a field — so a pattern,
a length, a bound or a callable applies per element, and its refusal names the
element's index. A collection whose elements are read by a coercer never
takes the bare-collection native plan.

What this proves, on both construction paths (``Model(...)`` and
``model_validate``): each element constraint refuses a bad element by its
index and passes a good one; the element type is checked; the list's own
length bounds still count elements; ``set``, ``tuple``, a ``dict`` value and
an ``Optional`` element carry their constraint too; a ``list[Decimal]`` with a
length bound still coerces its elements.

Peak RSS: about 60 MB.
"""

from decimal import Decimal
from typing import Annotated

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field, Gt
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

KEY = Annotated[str, Field(pattern=r"^[a-z]+\Z")]


class Keys(BaseModel):
    keys: list[KEY] = Field(min_length=1, max_length=3)


class Positive(BaseModel):
    values: list[Annotated[int, Gt(0)]]


class Shapes(BaseModel):
    tags: set[Annotated[str, Field(max_length=3)]] = Field(default_factory=set)
    pair: tuple[KEY, ...] = ()
    labels: dict[str, Annotated[str, Field(min_length=2)]] = Field(default_factory=dict)
    maybe: list[Annotated[str, Field(min_length=2)] | None] = Field(
        default_factory=list
    )


class Amounts(BaseModel):
    amounts: list[Decimal] = Field(max_length=2)


def _refusal(model: type[BaseModel], data: dict[str, object]) -> str:
    """The refusal text of both construction paths, or "" when both accept;
    the two must agree on whether to refuse."""
    texts: list[str] = []
    for build in (lambda: model(**data), lambda: model.model_validate(data)):
        try:
            build()
        except ValidationError as exc:
            texts.append(str(exc))
        except ValidationErrors as exc:
            texts.append("; ".join(str(e) for e in exc.errors))
        else:
            texts.append("")
    if bool(texts[0]) != bool(texts[1]):
        return f"PATHS DISAGREE: {texts!r}"
    return texts[0]


def test_class_builds_and_applies_the_pattern() -> None:
    print("\n── list[Annotated[str, Field(pattern=...)]] ──")
    check("valid keys pass", _refusal(Keys, {"keys": ["ab", "cd"]}) == "")
    bad = _refusal(Keys, {"keys": ["ab", "C!"]})
    check("a key off the pattern is refused by its index", "Item 1" in bad, bad)
    trailing = _refusal(Keys, {"keys": ["ab\n"]})
    check("a trailing newline is refused", trailing != "", trailing)
    wrong = _refusal(Keys, {"keys": ["ab", 3]})
    check("an element of the wrong type is refused", "Item 1" in wrong, wrong)
    check(
        "the list's own length bounds still count elements",
        _refusal(Keys, {"keys": []}) != ""
        and _refusal(Keys, {"keys": ["a", "b", "c", "d"]}) != "",
    )


def test_hashable_metadata_is_applied() -> None:
    print("\n── list[Annotated[int, Gt(0)]] ──")
    check("positive values pass", _refusal(Positive, {"values": [1, 2]}) == "")
    zero = _refusal(Positive, {"values": [1, 0]})
    check("a value at the bound is refused by its index", "Item 1" in zero, zero)
    text = _refusal(Positive, {"values": ["x"]})
    check("a string is refused, not passed through", text != "", text)


def test_every_container_kind() -> None:
    print("\n── set, tuple, dict value, Optional element ──")
    check(
        "good shapes pass",
        _refusal(
            Shapes,
            {
                "tags": ["ab"],
                "pair": ["ab", "cd"],
                "labels": {"k": "vv"},
                "maybe": ["vv", None],
            },
        )
        == "",
    )
    for name, data in (
        ("set element over its length", {"tags": ["abcd"]}),
        ("tuple element off its pattern", {"pair": ["ab", "X"]}),
        ("dict value under its length", {"labels": {"k": "v"}}),
        ("optional element under its length", {"maybe": ["v"]}),
    ):
        text = _refusal(Shapes, data)
        check(f"refused: {name}", text != "" and "DISAGREE" not in text, text)


def test_a_coerced_collection_with_a_length_bound() -> None:
    print("\n── list[Decimal] with max_length ──")
    built = Amounts(amounts=["1.50", 2])
    check(
        "elements are coerced on construction",
        built.amounts == [Decimal("1.50"), Decimal(2)]
        and all(type(a) is Decimal for a in built.amounts),
        repr(built.amounts),
    )
    text = _refusal(Amounts, {"amounts": ["not a number"]})
    check("an element that does not coerce is refused", text != "", text)
    check("the length bound holds", _refusal(Amounts, {"amounts": [1, 2, 3]}) != "")


def main() -> int:
    test_class_builds_and_applies_the_pattern()
    test_hashable_metadata_is_applied()
    test_every_container_kind()
    test_a_coerced_collection_with_a_length_bound()
    return finish()


if __name__ == "__main__":
    run_main(main)
