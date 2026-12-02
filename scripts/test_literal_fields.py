# hyper-test: unit
"""A ``Literal[...]`` field holds one of its declared values, or is refused.

What was wrong. ``Literal`` was read only by the JSON-schema writer (an
``enum`` node); the validator builder took a ``Literal`` field for one that
states nothing and accepted every value — ``format: Literal["sm1"]`` stored
``"sm0"``, a number, a list. The element reader said so in its docstring
("a Literal states nothing an element could be checked against"), so
``list[Literal["a", "b"]]`` accepted any element too. hypersecret's typed
envelope body found it: a foreign envelope format was stored with a 201.

What the fix is. A ``Literal`` field runs a membership check with its other
custom checks, and a ``Literal`` element is read by the same check. A member
must be equal AND of the declared type, so ``True`` is not ``Literal[1]`` and
``1.0`` is not either. ``Literal[None]`` matches None.

What this proves, on both construction paths (``Model(...)`` and
``model_validate``, which must agree): a declared value passes and is kept;
another value, another type, ``True`` for ``1`` are refused naming the
declared values; ``Literal[...] | None`` takes None; ``Literal[None]`` takes
None and refuses anything else; ``list[Literal]`` refuses a bad element by its
index; the JSON schema is unchanged (``enum``).

Peak RSS: about 60 MB.
"""

from typing import Literal

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors


class Envelope(BaseModel):
    format: Literal["sm1"]
    level: Literal[1, 2, 3] = 1
    mode: Literal["a", "b"] | None = None


class Nothing(BaseModel):
    value: Literal[None]


class Modes(BaseModel):
    modes: list[Literal["read", "write"]] = Field(default_factory=list)


def _refusal(model: type[BaseModel], data: dict[str, object]) -> str:
    """The refusal text of both construction paths, or "" when both accept."""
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


def test_field() -> None:
    print("\n── a Literal field ──")
    check("a declared value passes", _refusal(Envelope, {"format": "sm1"}) == "")
    built = Envelope(format="sm1", level=2, mode="b")
    check(
        "…and is kept",
        (built.format, built.level, built.mode) == ("sm1", 2, "b"),
        repr(built),
    )
    other = _refusal(Envelope, {"format": "sm0"})
    check(
        "another value is refused naming the declared values",
        "format" in other and "'sm1'" in other and "DISAGREE" not in other,
        other,
    )
    for name, data in (
        ("a number for a string literal", {"format": 1}),
        ("True for Literal[1]", {"format": "sm1", "level": True}),
        ("1.0 for Literal[1]", {"format": "sm1", "level": 1.0}),
        ("a value outside an Optional literal", {"format": "sm1", "mode": "c"}),
    ):
        text = _refusal(Envelope, data)
        check(f"refused: {name}", text != "" and "DISAGREE" not in text, text)
    check(
        "an Optional literal takes None",
        _refusal(Envelope, {"format": "sm1", "mode": None}) == "",
    )


def test_literal_none() -> None:
    print("\n── Literal[None] ──")
    check("None passes", _refusal(Nothing, {"value": None}) == "")
    check("anything else is refused", _refusal(Nothing, {"value": 0}) != "")


def test_elements() -> None:
    print("\n── list[Literal[...]] ──")
    check("declared elements pass", _refusal(Modes, {"modes": ["read", "write"]}) == "")
    bad = _refusal(Modes, {"modes": ["read", "admin"]})
    check("a bad element is refused by its index", "Item 1" in bad, bad)


def test_schema_unchanged() -> None:
    print("\n── JSON schema ──")
    props = Envelope.model_json_schema()["properties"]
    check(
        "a Literal is still an enum node",
        props["format"].get("enum") == ["sm1"]
        and props["level"].get("enum") == [1, 2, 3],
        str(props),
    )


def main() -> int:
    test_field()
    test_literal_none()
    test_elements()
    test_schema_unchanged()
    return finish()


if __name__ == "__main__":
    run_main(main)
