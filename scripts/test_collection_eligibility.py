#!/usr/bin/env python3
"""
A `list[str]` field no longer costs its class the ultra-fast path.

A model class reaches the ultra-fast construction path only when EVERY field
compiles to a native spec; one field that cannot demotes the whole class. A
parameterised collection could not, because its items were checked by a Python
loop — so `tags: list[str]` sitting next to ten natively-compiled scalars sent
all eleven the slow way. That was the last of the all-or-nothing levers, after
timestamps, enums and per-instance defaults.

The native checker now walks the container and its items. Eligibility changes
are exactly the kind that quietly stop enforcing something, so this file is
mostly not about speed — it pins the semantics that had to survive the move:

  * the container's own type is still checked, with `isinstance` semantics, so
    a list subclass still passes; a set or frozenset field reads a list, a
    tuple or the other kind of set as its elements (a set's JSON form is an
    array, so refusing one made a set field unable to read its own dump), and
    a list field still reads only a list;
  * an item of the wrong type is still rejected, with the SAME message and the
    SAME index — `Item 2: Expected int, got str` — because the index is the
    only thing that tells a caller which element to fix;
  * an int item in a `list[float]` is still converted to a float, and a bool is
    still refused by both `list[int]` and `list[float]`;
  * `min_length`/`max_length` still count ELEMENTS, and are still checked
    before the items;
  * `list[str] | None` still accepts None;
  * the container handed back is a new object for a parameterised annotation
    and the caller's own for a bare one, which is what the Python loop did;
  * a set and a frozenset still serialise as JSON arrays.

It also pins the boundary: a `unique_items` list, a `strict` collection and a
numeric bound on a collection keep the Python closure, and their classes stay
hybrid rather than silently losing a check. A collection of enums or Decimals
is read by its container coercer, which the native init calls as a coerced
field, so those classes are native too (scripts/test_enum_containers.py).

Usage:
    uv run hyper-test collection_eligibility

# hyper-test: unit
"""

import enum
import json
import sys
from dataclasses import dataclass, field
from decimal import Decimal

from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors


@dataclass(slots=True)
class Results:
    """Pass/fail tally for one run of this file."""

    passed: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  PASS: {name}")
            return
        self.failed += 1
        message = f"{name}{': ' + detail if detail else ''}"
        self.failures.append(message)
        print(f"  FAIL: {message}")

    def message_for(self, call) -> str:
        """The single validation message `call` raises, or '' if it raises none."""
        try:
            call()
        except ValidationErrors as exc:
            return "; ".join(f"{e.field}: {e.message}" for e in exc.errors)
        except ValidationError as exc:
            return f"{exc.field}: {exc.message}"
        return ""

    def rejects_with(self, name: str, call, expected: str) -> None:
        got = self.message_for(call)
        self.check(name, got == expected, f"got {got!r}, want {expected!r}")

    def accepts(self, name: str, call) -> None:
        got = self.message_for(call)
        self.check(name, got == "", f"rejected: {got}")


class Colour(enum.Enum):
    RED = "red"


class Bag(BaseModel):
    """One field per (container, item type) pair the checker knows."""

    tags: list[str] = []
    nums: list[int] = []
    ratios: list[float] = []
    flags: list[bool] = []
    marks: set[int] = set()
    frozen: frozenset[str] = frozenset()


class Bounded(BaseModel):
    tags: list[str] = Field(default_factory=list, min_length=1, max_length=3)


class Nullable(BaseModel):
    tags: list[str] | None = None


class Bare(BaseModel):
    """No item type stated, so nothing to check per item and nothing to rebuild."""

    anything: list = []


class WideScalars(BaseModel):
    """A collection sitting beside scalars — the shape the lever is about."""

    name: str = ""
    count: int = 0
    tags: list[str] = []
    ratio: float = 0.0


class DecimalItems(BaseModel):
    """An item type the native checker does not know."""

    amounts: list[Decimal] = []


class EnumItems(BaseModel):
    """Another one. A collection of enums stays on the Python loop."""

    colours: list[Colour] = []


class UniqueTags(BaseModel):
    tags: list[str] = Field(default_factory=list, unique_items=True)


class StrictTags(BaseModel):
    tags: list[str] = Field(default_factory=list, strict=True)


class BoundedCollection(BaseModel):
    """A numeric bound on a collection, which is not a comparison it can make."""

    tags: list[str] = Field(default_factory=list, gt=1)


class ListSubclass(list):
    pass


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


def test_a_collection_no_longer_demotes_its_class(r: Results) -> None:
    print("\n[eligibility]")
    for cls in (Bag, Bounded, Nullable, Bare, WideScalars):
        r.check(
            f"{cls.__name__} is ultra-fast",
            cls.__dhi_use_ultra_fast__,
            f"off-path: {[s[0] for s in (cls.__dhi_nested_field_specs__ or ())]}",
        )
    names = {s[0] for s in (Bag.__dhi_native_init_specs__ or ())}
    r.check(
        "every collection field is in the compiled specs",
        {"tags", "nums", "ratios", "flags", "marks", "frozen"} <= names,
        str(sorted(names)),
    )
    r.check(
        "a collection beside scalars takes the whole class with it",
        not WideScalars.__dhi_nested_field_specs__,
        str(WideScalars.__dhi_nested_field_specs__),
    )


def test_the_boundary_is_where_it_is_stated(r: Results) -> None:
    """Three shapes the checker does not handle keep their Python closure."""
    print("\n[boundary]")
    for cls, why in (
        (DecimalItems, "a collection of Decimals"),
        (EnumItems, "a collection of enums"),
    ):
        r.check(
            f"{why} is native through its container coercer",
            cls.__dhi_use_ultra_fast__,
            f"hybrid={[s[0] for s in (cls.__dhi_nested_field_specs__ or ())]}",
        )
    for cls, why in (
        (UniqueTags, "unique_items"),
        (StrictTags, "strict"),
        (BoundedCollection, "a numeric bound on the collection"),
    ):
        r.check(
            f"{why} keeps the class hybrid",
            cls.__dhi_has_nested_fields__,
            f"native={[s[0] for s in (cls.__dhi_native_init_specs__ or ())]}",
        )


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


def test_values_survive(r: Results) -> None:
    print("\n[values]")
    bag = Bag(
        tags=["a", "b"],
        nums=[1, 2],
        ratios=[1, 2.5],
        flags=[True, False],
        marks={1, 2},
        frozen=frozenset({"x"}),
    )
    r.check("a list of str round-trips", bag.tags == ["a", "b"], repr(bag.tags))
    r.check("a list of int round-trips", bag.nums == [1, 2], repr(bag.nums))
    r.check(
        "an int item in a list[float] becomes a float",
        bag.ratios == [1.0, 2.5] and all(type(v) is float for v in bag.ratios),
        repr([type(v).__name__ for v in bag.ratios]),
    )
    r.check("a list of bool round-trips", bag.flags == [True, False], repr(bag.flags))
    r.check(
        "a set stays a set",
        bag.marks == {1, 2} and type(bag.marks) is set,
        repr(bag.marks),
    )
    r.check(
        "a frozenset stays a frozenset",
        bag.frozen == frozenset({"x"}) and type(bag.frozen) is frozenset,
        repr(bag.frozen),
    )


def test_the_container_is_not_aliased(r: Results) -> None:
    """A parameterised annotation hands back a new container, a bare one does not.

    That is the Python item loop's behaviour, kept exactly: it built a new list
    from the validated items, and for an annotation with no item type it never
    entered the loop at all. The difference is observable — a caller that keeps
    its list and mutates it changes the model in the bare case and does not in
    the other — so it is asserted rather than left to chance.
    """
    print("\n[identity]")
    given = ["a"]
    r.check("a parameterised list is copied", Bag(tags=given).tags is not given)
    r.check("and is equal to what was given", Bag(tags=given).tags == given)
    bare_given = ["a"]
    r.check(
        "a bare list is handed back as-is",
        Bare(anything=bare_given).anything is bare_given,
    )


def test_a_list_subclass_is_accepted(r: Results) -> None:
    """isinstance semantics, matching the check the Python validator made."""
    print("\n[subclass]")
    sub = ListSubclass(["a", "b"])
    r.accepts("a list subclass passes the container check", lambda: Bag(tags=sub))
    r.check(
        "and its items are validated",
        Bag(tags=sub).tags == ["a", "b"],
        repr(Bag(tags=sub).tags),
    )
    r.rejects_with(
        "a list subclass with a bad item is still rejected",
        lambda: Bag(tags=ListSubclass(["a", 2])),
        "tags: Item 1: Expected str, got int",
    )


# ---------------------------------------------------------------------------
# Rejections — the same messages the Python loop produced
# ---------------------------------------------------------------------------


def test_item_errors_name_the_field_the_type_and_the_index(r: Results) -> None:
    print("\n[item errors]")
    r.rejects_with(
        "a str item that is an int",
        lambda: Bag(tags=["a", 1]),
        "tags: Item 1: Expected str, got int",
    )
    r.rejects_with(
        "the index is the item's own position",
        lambda: Bag(tags=["a", "b", "c", None]),
        "tags: Item 3: Expected str, got NoneType",
    )
    r.rejects_with(
        "an int item that is a str",
        lambda: Bag(nums=[1, "x"]),
        "nums: Item 1: Expected int, got str",
    )
    r.rejects_with(
        "a bool is not an int item",
        lambda: Bag(nums=[True]),
        "nums: Item 0: Expected int, got bool",
    )
    r.rejects_with(
        "a float is not an int item either",
        lambda: Bag(nums=[1.5]),
        "nums: Item 0: Expected int, got float",
    )
    r.rejects_with(
        "a bool is not a float item",
        lambda: Bag(ratios=[True]),
        "ratios: Item 0: Expected float, got bool",
    )
    r.rejects_with(
        "a str is not a float item",
        lambda: Bag(ratios=[1.0, "x"]),
        "ratios: Item 1: Expected float, got str",
    )
    r.rejects_with(
        "an int is not a bool item",
        lambda: Bag(flags=[1]),
        "flags: Item 0: Expected bool, got int",
    )
    r.rejects_with(
        "a set's items are checked too",
        lambda: Bag(marks={"x"}),
        "marks: Item 0: Expected int, got str",
    )


def test_the_container_type_is_still_checked(r: Results) -> None:
    print("\n[container errors]")
    r.rejects_with(
        "a str is not a list",
        lambda: Bag(tags="notalist"),
        "tags: Expected list, got str",
    )
    r.check(
        "a set field reads a list as its elements",
        Bag(marks=[1, 2, 2]).marks == {1, 2} and type(Bag(marks=[1, 2]).marks) is set,
        repr(Bag(marks=[1, 2]).marks),
    )
    r.check(
        "a frozenset field reads a set as its elements",
        type(Bag(frozen={"a"}).frozen) is frozenset,
        repr(Bag(frozen={"a"}).frozen),
    )
    r.rejects_with(
        "a set's items read from a list are still checked",
        lambda: Bag(marks=[1, "x"]),
        "marks: Item 1: Expected int, got str",
    )
    r.rejects_with(
        "a tuple is not a list",
        lambda: Bag(tags=("a",)),
        "tags: Expected list, got tuple",
    )
    r.accepts("a frozenset is a frozenset", lambda: Bag(frozen=frozenset({"a"})))
    r.rejects_with(
        "a dict is not a list",
        lambda: Bag(tags={"a": 1}),
        "tags: Expected list, got dict",
    )


def test_length_counts_elements(r: Results) -> None:
    """min_length/max_length on a collection mean element count, not characters.

    The same reading `model_json_schema` writes as `minItems`/`maxItems` and
    `schema_import` reads back into the same `min_length` knob, so a schema
    round trip does not change what the model enforces.
    """
    print("\n[length]")
    r.rejects_with(
        "too few elements",
        lambda: Bounded(tags=[]),
        "tags: Length must be >= 1, got 0",
    )
    r.accepts("at the lower bound", lambda: Bounded(tags=["a"]))
    r.accepts("at the upper bound", lambda: Bounded(tags=["a", "b", "c"]))
    r.rejects_with(
        "too many elements",
        lambda: Bounded(tags=["a", "b", "c", "d"]),
        "tags: Length must be <= 3, got 4",
    )
    # Length is checked BEFORE the items, the order the Python validator used:
    # an over-long list reports its length rather than the first bad element.
    r.rejects_with(
        "length is reported before an item error",
        lambda: Bounded(tags=["a", "b", "c", 4]),
        "tags: Length must be <= 3, got 4",
    )
    # A long string of characters is NOT a long collection.
    r.accepts("one long string is one element", lambda: Bounded(tags=["x" * 500]))


def test_optional_still_accepts_none(r: Results) -> None:
    print("\n[optional]")
    r.check("None is accepted", Nullable(tags=None).tags is None)
    r.check("so is a list", Nullable(tags=["a"]).tags == ["a"])
    r.check("and the default is None", Nullable().tags is None)
    r.rejects_with(
        "a bad item is still rejected through the optional wrapper",
        lambda: Nullable(tags=[1]),
        "tags: Item 0: Expected str, got int",
    )
    r.rejects_with(
        "and so is the wrong container",
        lambda: Nullable(tags="x"),
        "tags: Expected list, got str",
    )


def test_mutable_defaults_stay_distinct(r: Results) -> None:
    """The collection default is produced per instance, not shared by the class."""
    print("\n[defaults]")
    a, b = Bag(), Bag()
    r.check("two instances get distinct lists", a.tags is not b.tags)
    r.check("distinct sets", a.marks is not b.marks)
    a.tags.append("x")
    a.marks.add(1)
    r.check("mutating one leaves the other empty", b.tags == [] and b.marks == set())


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def test_collections_serialize_as_arrays(r: Results) -> None:
    """A set has exactly one JSON shape, and both dump paths now write it.

    Before, a set fell through the native writer's type ladder to `str()`,
    which renders `{'a', 'b'}` — not an array and not parseable — and a
    frozenset did the same on the Python side, which tested `isinstance(value,
    set)` and a frozenset is not one.
    """
    print("\n[serialization]")
    bag = Bag(
        tags=["a"],
        nums=[1],
        ratios=[1.5],
        flags=[True],
        marks={7},
        frozen=frozenset({"z"}),
    )
    text = bag.model_dump_json()
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        r.check("the document parses", False, f"{exc}: {text}")
        return
    r.check("the document parses", True)
    r.check("a list is an array", parsed["tags"] == ["a"], repr(parsed["tags"]))
    r.check("a set is an array", parsed["marks"] == [7], repr(parsed["marks"]))
    r.check(
        "a frozenset is an array too", parsed["frozen"] == ["z"], repr(parsed["frozen"])
    )
    r.check(
        "model_dump keeps the Python types",
        bag.model_dump()["marks"] == {7}
        and bag.model_dump()["frozen"] == frozenset({"z"}),
        repr(bag.model_dump()),
    )
    # Both dump paths agree, which is what lets the native writer stand in.
    reference = json.dumps(
        bag.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
    )
    r.check("the two dump paths agree", text == reference, f"{text!r} != {reference!r}")


def test_a_multi_element_set_agrees_between_the_paths(r: Results) -> None:
    """Set order is arbitrary but stable, and both paths read the same object."""
    print("\n[set order]")
    bag = Bag(marks={5, 9, 13, 21, 34})
    text = bag.model_dump_json()
    reference = json.dumps(
        bag.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
    )
    r.check("the two dump paths agree", text == reference, f"{text!r} != {reference!r}")
    r.check(
        "every element is present",
        sorted(json.loads(text)["marks"]) == [5, 9, 13, 21, 34],
        text,
    )


def test_the_boundary_shapes_still_validate(r: Results) -> None:
    """Staying hybrid means keeping the check, not losing it."""
    print("\n[boundary semantics]")
    r.accepts(
        "a Decimal list accepts Decimals",
        lambda: DecimalItems(amounts=[Decimal("1.5")]),
    )
    r.rejects_with(
        "unique_items still rejects a duplicate",
        lambda: UniqueTags(tags=["a", "a"]),
        "tags: List items must be unique, found duplicate: 'a'",
    )
    r.rejects_with(
        "strict still rejects a list subclass",
        lambda: StrictTags(tags=ListSubclass(["a"])),
        "tags: Expected exactly list, got ListSubclass",
    )
    r.accepts("strict accepts an exact list", lambda: StrictTags(tags=["a"]))


def main() -> int:
    print("\n── A parameterised collection compiles natively ──\n")
    r = Results()
    for test in (
        test_a_collection_no_longer_demotes_its_class,
        test_the_boundary_is_where_it_is_stated,
        test_values_survive,
        test_the_container_is_not_aliased,
        test_a_list_subclass_is_accepted,
        test_item_errors_name_the_field_the_type_and_the_index,
        test_the_container_type_is_still_checked,
        test_length_counts_elements,
        test_optional_still_accepts_none,
        test_mutable_defaults_stay_distinct,
        test_collections_serialize_as_arrays,
        test_a_multi_element_set_agrees_between_the_paths,
        test_the_boundary_shapes_still_validate,
    ):
        test(r)

    print(f"\nResults: {r.passed} passed, {r.failed} failed")
    if r.failures:
        print("\nFailures:")
        for line in r.failures:
            print(f"  {line}")
    return 0 if r.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
