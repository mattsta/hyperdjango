#!/usr/bin/env python3
"""A default that must be produced per instance no longer demotes its class.

The native spec carried ONE default object and handed it to every instance that
omitted the field, so any default that has to be fresh each time was refused:
a declared `default_factory`, and a `list`/`dict`/`set` written as a literal
default, which is one object owned by the class. Both fell back to the Python
loop, and since a field that cannot compile demotes the WHOLE class, either one
cost its class the ultra-fast construction path. `default="now()"` becomes a
factory in this framework, so it was not a rare shape.

The spec now carries the factory as well, and the native init calls it once per
constructed instance. The thing this must not get wrong is exactly the bug the
old refusal was protecting against, so that is what most of this file asserts:
two instances must never share one mutable default.

# hyper-test: unit
"""

import sys
from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as OrmField
from hyperdjango.models import Model
from hyperdjango.validation.core import BaseModel, Field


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


class FactoryModel(BaseModel):
    """Every shape of default that has to be produced rather than shared."""

    tags: list[str] = []
    meta: dict[str, int] = {}
    marks: set[int] = set()
    made: list[int] = Field(default_factory=lambda: [1, 2])


class DictDefaultModel(BaseModel):
    """A field whose ONLY reason to be off the native path was its default."""

    meta: dict[str, int] = {}
    count: int = 0


class NowDefaultOrm(TimestampMixin, Model):
    class Meta:
        table = "t8_now_default_orm"

    id: int = OrmField(primary_key=True, auto=True)
    joined_at: datetime = OrmField(default="now()")


def test_factory_columns_are_eligible(r: Results) -> None:
    print("\n[eligibility]")
    r.check(
        "a default='now()' column is ultra-fast", NowDefaultOrm.__dhi_use_ultra_fast__
    )
    r.check(
        "a dict literal default no longer demotes its class",
        DictDefaultModel.__dhi_use_ultra_fast__,
    )
    r.check(
        "the factory field is in the compiled specs",
        "joined_at" in {s[0] for s in (NowDefaultOrm.__dhi_native_init_specs__ or ())},
    )
    # A parameterised list/set used to validate its items in a Python loop
    # whatever its default was, so this class stayed hybrid and every field on
    # it lost the fast path with the list. Both halves now compile: the default
    # is produced natively and the items are checked natively, so nothing here
    # is off the path. The semantics that had to survive that — per-item type
    # errors naming the same index, the container's own type check, length
    # meaning element count — are pinned in
    # scripts/test_collection_eligibility.py.
    r.check(
        "a parameterised list field no longer demotes its class",
        not FactoryModel.__dhi_has_nested_fields__,
        str(FactoryModel.__dhi_nested_field_specs__),
    )
    r.check(
        "the whole factory class is ultra-fast",
        FactoryModel.__dhi_use_ultra_fast__,
    )


def test_mutable_defaults_are_not_shared(r: Results) -> None:
    print("\n[per-instance defaults]")
    a = FactoryModel()
    b = FactoryModel()
    r.check("two instances get distinct lists", a.tags is not b.tags)
    r.check("distinct dicts", a.meta is not b.meta)
    r.check("distinct sets", a.marks is not b.marks)
    r.check("distinct factory-built lists", a.made is not b.made)

    a.tags.append("x")
    a.meta["k"] = 1
    a.marks.add(9)
    a.made.append(3)
    r.check("mutating one leaves the other empty", b.tags == [] and b.meta == {})
    r.check("set too", b.marks == set())
    r.check("and the factory default keeps its value", b.made == [1, 2])

    r.check(
        "a supplied value still wins", FactoryModel(tags=["given"]).tags == ["given"]
    )

    # The same question of a field the NATIVE init now produces itself.
    c = DictDefaultModel()
    d = DictDefaultModel()
    c.meta["k"] = 1
    r.check("the natively-produced dict default is per instance", d.meta == {})
    r.check(
        "and a supplied one still wins",
        DictDefaultModel(meta={"z": 9}).meta == {"z": 9},
    )


def test_now_default_is_produced_per_instance(r: Results) -> None:
    print("\n[default='now()']")
    first = NowDefaultOrm()
    second = NowDefaultOrm()
    r.check("the column holds a datetime", isinstance(first.joined_at, datetime))
    r.check(
        "not the factory object itself",
        not callable(first.joined_at),
        repr(first.joined_at),
    )
    r.check("produced separately per instance", first.joined_at is not second.joined_at)
    r.check("timestamps still default to None", first.created_at is None)

    given = datetime(2020, 1, 2, 3, 4, 5)
    r.check(
        "a supplied value still wins", NowDefaultOrm(joined_at=given).joined_at is given
    )


def test_a_factory_that_raises_propagates(r: Results) -> None:
    print("\n[a factory that raises]")

    def boom() -> list[int]:
        raise RuntimeError("factory exploded")

    class Exploding(BaseModel):
        items: list[int] = Field(default_factory=boom)

    # A factory raising is a program error, not a value being rejected, so it
    # has to arrive as itself rather than as a validation message.
    try:
        Exploding()
    except RuntimeError as exc:
        r.check("the factory's own error reaches the caller", "exploded" in str(exc))
    else:
        r.check("the factory's own error reaches the caller", False, "no error")


def test_dump_sees_the_produced_value(r: Results) -> None:
    print("\n[serialization]")
    dumped = DictDefaultModel().model_dump()
    r.check(
        "model_dump carries the produced default", dumped == {"meta": {}, "count": 0}
    )
    r.check(
        "and the Python dump path agrees",
        DictDefaultModel().model_dump(by_alias=True) == dumped,
    )


def main() -> int:
    print("\n── Per-instance defaults on the ultra-fast path ──\n")
    results = Results()
    for test in (
        test_factory_columns_are_eligible,
        test_mutable_defaults_are_not_shared,
        test_now_default_is_produced_per_instance,
        test_a_factory_that_raises_propagates,
        test_dump_sees_the_produced_value,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Default-factory eligibility: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
