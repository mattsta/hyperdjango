#!/usr/bin/env python3
"""Optional and timestamp fields compile natively — without relaxing anything.

A model class takes the ultra-fast construction path only when EVERY field
compiles to a native constraint spec; one field that cannot demotes the whole
class. `Optional[T]` could not, and neither could a bare `datetime`, and since
`created_at: datetime | None` is declared on every model in this framework,
that meant no ORM model in the platform ever reached the fast path.

The two changes that fix it are eligibility changes, and eligibility changes are
exactly the kind that quietly stop enforcing something. So this file is mostly
not about speed: it pins the validation semantics that must survive the move.

  * `None` is accepted where the annotation permits it and rejected where it
    does not;
  * the inner type's constraints still apply to a non-None value — a bound, a
    length, a strict type check;
  * enum fields still coerce, on both the required and the optional form;
  * custom validators still run;
  * naive and aware datetimes are both still accepted, because the Python
    validator accepted both and this must not start rejecting stored rows;
  * a `strict=True` datetime field keeps the Python closure, because the native
    side has no type object to compare against.

It also pins the eligibility itself, so a future field type that silently
demotes every model again fails a test instead of only a benchmark.

# hyper-test: unit
"""

import enum
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as OrmField
from hyperdjango.models import Model
from hyperdjango.validation.core import BaseModel, Field, field_validator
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

    def rejects(self, name: str, call) -> None:
        try:
            call()
        except ValidationError, ValidationErrors:
            self.check(name, True)
            return
        self.check(name, False, "no rejection raised")

    def accepts(self, name: str, call) -> None:
        try:
            call()
        except (ValidationError, ValidationErrors) as exc:
            self.check(name, False, f"rejected: {exc}")
            return
        self.check(name, True)


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


def _shout(value: str) -> str:
    return value.upper()


class Shapes(BaseModel):
    """One field of every shape the eligibility rules have to decide about."""

    plain_int: int = Field(ge=0, le=100)
    opt_int: int | None = Field(default=None)
    opt_bounded: int | None = Field(default=None, ge=10)
    opt_str: str | None = Field(default=None, max_length=4)
    stamp: datetime | None = Field(default=None)
    day: date | None = Field(default=None)
    clock: time | None = Field(default=None)
    payload: dict | None = Field(default=None)
    colour: Colour = Field(default=Colour.RED)
    opt_colour: Colour | None = Field(default=None)


class StrictStamp(BaseModel):
    """A strict datetime keeps the Python closure — no type object natively."""

    stamp: datetime = Field(strict=True)


class PlainOptional(BaseModel):
    """The control for the custom-validator case: no validator attached."""

    shout: str | None = Field(default=None)


class LoudOptional(BaseModel):
    """A field validator on an optional field must still run."""

    shout: str | None = Field(default=None)
    stamp: datetime | None = Field(default=None)

    @field_validator("shout")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return _shout(value) if value is not None else None


class HybridForbid(BaseModel):
    """Native fields AND a nested one, with unknown keys forbidden.

    ``words`` holds paths, and that is what keeps this class hybrid: a
    collection of str/int/float/bool compiles natively, items and all, and so
    does a collection of any type the platform coerces (an enum, a Decimal, the
    date and time types, a UUID, a model), whose elements the native spec reads
    through the field's container coercer. ``list[str]`` or ``list[Decimal]``
    would put the whole class on the fast path and leave this test with nothing
    to exercise. An item type with no coercion rule of its own — a
    ``pathlib.Path`` — keeps its field on the Python loop, which is exactly the
    boundary the hybrid path exists for.
    """

    model_config = {"extra": "forbid"}

    count: int | None = Field(default=None)
    words: list[Path] | None = Field(default=None)


class HybridAllow(BaseModel):
    """The same shape with unknown keys collected instead of rejected."""

    model_config = {"extra": "allow"}

    count: int | None = Field(default=None)
    words: list[Path] | None = Field(default=None)


class OrmTimestamped(TimestampMixin, Model):
    """The universal shape: a scalar model that also carries the mixin."""

    class Meta:
        table = "test_construction_eligibility_orm"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=200)
    score: int = OrmField(default=0)


class OrmWithFactory(TimestampMixin, Model):
    """A default_factory column, which is a separate eligibility question."""

    class Meta:
        table = "test_construction_eligibility_factory"

    id: int = OrmField(primary_key=True, auto=True)
    metadata: dict[str, str] = OrmField(default_factory=dict)


# ── Tests ────────────────────────────────────────────────────────────────────


def test_eligibility(results: Results) -> None:
    """The classes that should reach the ultra-fast path now do."""
    results.check(
        "an ORM model with TimestampMixin is ultra-fast",
        OrmTimestamped.__dhi_use_ultra_fast__,
        f"nested: {[s[0] for s in (OrmTimestamped.__dhi_nested_field_specs__ or ())]}",
    )
    results.check(
        "no field of it landed on the nested/complex list",
        not OrmTimestamped.__dhi_nested_field_specs__,
        str(OrmTimestamped.__dhi_nested_field_specs__),
    )
    native_names = {s[0] for s in (OrmTimestamped.__dhi_native_init_specs__ or ())}
    results.check(
        "created_at and updated_at are in the compiled specs",
        {"created_at", "updated_at"} <= native_names,
        str(sorted(native_names)),
    )
    # These two were the limits this file pinned when timestamps first compiled,
    # and both have since been lifted. The semantics each has to keep are pinned
    # in scripts/test_default_factory_eligibility.py and
    # scripts/test_enum_eligibility.py; what is asserted here is only that
    # neither still costs its class the fast path.
    results.check(
        "a default_factory column no longer demotes its class",
        not OrmWithFactory.__dhi_nested_field_specs__,
        str(OrmWithFactory.__dhi_nested_field_specs__),
    )
    results.check(
        "an enum field no longer demotes its class",
        "colour" in {s[0] for s in (Shapes.__dhi_native_init_specs__ or ())},
        str(Shapes.__dhi_nested_field_specs__),
    )


def test_model_dump_includes_timestamps(results: Results) -> None:
    """`model_dump()` no longer drops the fields that were off the fast path.

    The native dump walks the compiled specs, so a field that could not compile
    was absent from its output entirely — `model_dump()` on any ORM model
    silently omitted `created_at` and `updated_at`. Making them compile fixes
    that, and this pins it.
    """
    row = OrmTimestamped(id=1, title="hello", score=7)
    row.created_at = datetime(2026, 3, 23, tzinfo=UTC)
    row.updated_at = datetime(2026, 3, 24, tzinfo=UTC)
    dumped = row.model_dump()
    results.check(
        "model_dump() carries created_at and updated_at",
        dumped.get("created_at") == datetime(2026, 3, 23, tzinfo=UTC)
        and dumped.get("updated_at") == datetime(2026, 3, 24, tzinfo=UTC),
        str(dumped),
    )
    results.check(
        "model_dump() still carries the scalar fields",
        dumped.get("id") == 1 and dumped.get("title") == "hello",
        str(dumped),
    )


def test_none_is_accepted_only_where_permitted(results: Results) -> None:
    """Nullable means nullable, and non-nullable still means non-nullable."""
    for name in (
        "opt_int",
        "opt_str",
        "stamp",
        "day",
        "clock",
        "payload",
        "opt_colour",
    ):
        results.accepts(
            f"{name}=None accepted", lambda n=name: Shapes(plain_int=1, **{n: None})
        )
    results.rejects(
        "plain_int=None rejected (annotation is not optional)",
        lambda: Shapes(plain_int=None),
    )
    results.accepts("all defaults omitted", lambda: Shapes(plain_int=0))
    built = Shapes(plain_int=0)
    results.check(
        "omitted optional fields default to None",
        built.opt_int is None and built.stamp is None and built.payload is None,
    )


def test_inner_constraints_survive(results: Results) -> None:
    """A non-None value still meets everything the inner type declared."""
    results.rejects(
        "opt_bounded=5 rejected (ge=10 still applies through Optional)",
        lambda: Shapes(plain_int=1, opt_bounded=5),
    )
    results.accepts(
        "opt_bounded=10 accepted",
        lambda: Shapes(plain_int=1, opt_bounded=10),
    )
    results.rejects(
        "opt_str='toolong' rejected (max_length=4 still applies)",
        lambda: Shapes(plain_int=1, opt_str="toolong"),
    )
    results.accepts("opt_str='ok' accepted", lambda: Shapes(plain_int=1, opt_str="ok"))
    results.rejects(
        "opt_int='nope' rejected (inner type check still applies)",
        lambda: Shapes(plain_int=1, opt_int="nope"),
    )
    results.rejects(
        "plain_int=101 rejected (le=100 unaffected)",
        lambda: Shapes(plain_int=101),
    )


def test_enum_coercion_survives(results: Results) -> None:
    """Enum fields still turn raw scalars into enum instances."""
    built = Shapes(plain_int=1, colour="blue", opt_colour="red")
    results.check(
        "a raw string coerces to the enum member on a required field",
        built.colour is Colour.BLUE,
        repr(built.colour),
    )
    results.check(
        "a raw string coerces on the Optional form too",
        built.opt_colour is Colour.RED,
        repr(built.opt_colour),
    )
    results.check(
        "Optional enum still accepts None",
        Shapes(plain_int=1, opt_colour=None).opt_colour is None,
    )
    results.rejects(
        "an invalid enum value is still rejected",
        lambda: Shapes(plain_int=1, colour="chartreuse"),
    )


def test_datetime_values_are_unchanged(results: Results) -> None:
    """Aware and naive datetimes both pass, and come back identical.

    The Python validator applied no type check to a non-strict datetime field,
    so both forms were accepted and stored as given. Rows already in the
    database carry both, and this must not start rejecting or rewriting either.
    """
    aware = datetime(2026, 3, 23, 14, 30, 45, 123456, tzinfo=UTC)
    naive = datetime(2026, 3, 23, 14, 30, 45, 123456)
    built_aware = Shapes(plain_int=1, stamp=aware)
    built_naive = Shapes(plain_int=1, stamp=naive)
    results.check("an aware datetime round-trips", built_aware.stamp is aware)
    results.check("a naive datetime round-trips", built_naive.stamp is naive)
    results.check(
        "a date round-trips",
        Shapes(plain_int=1, day=date(2026, 3, 23)).day == date(2026, 3, 23),
    )
    results.check(
        "a time round-trips",
        Shapes(plain_int=1, clock=time(14, 30)).clock == time(14, 30),
    )
    payload = {"a": 1, "b": [2, 3]}
    results.check(
        "a dict round-trips by identity, not by copy",
        Shapes(plain_int=1, payload=payload).payload is payload,
    )


def test_strict_datetime_keeps_the_python_closure(results: Results) -> None:
    """`strict=True` on a datetime still enforces an exact type.

    The native spec carries no type object, so a strict field of one of these
    types must NOT be compiled natively — if it were, the strict check would
    silently disappear.
    """
    results.accepts(
        "a strict datetime accepts a datetime",
        lambda: StrictStamp(stamp=datetime(2026, 1, 1)),
    )
    results.rejects(
        "a strict datetime rejects a date",
        lambda: StrictStamp(stamp=date(2026, 1, 1)),
    )
    results.rejects(
        "a strict datetime rejects a string",
        lambda: StrictStamp(stamp="2026-01-01"),
    )
    results.check(
        "the strict class did not reach the ultra-fast path",
        not StrictStamp.__dhi_use_ultra_fast__,
    )


def test_custom_validator_on_optional_still_runs(results: Results) -> None:
    """A custom validator attached to an Optional field is not skipped.

    The native tag is attached only to validators that compile fully natively,
    and one carrying a custom callable does not — so the Optional wrapper must
    not tag it either, or the callable would stop running.
    """
    results.check(
        "an optional field with a field validator transforms its value",
        LoudOptional(shout="hey").shout == "HEY",
        repr(LoudOptional(shout="hey").shout),
    )
    results.check(
        "and still accepts None",
        LoudOptional().shout is None,
    )
    results.check(
        "its optional timestamp field still works alongside",
        LoudOptional(stamp=datetime(2026, 1, 1, tzinfo=UTC)).stamp
        == datetime(2026, 1, 1, tzinfo=UTC),
    )
    results.check(
        "a class carrying a field validator stays off the ultra-fast path",
        not LoudOptional.__dhi_use_ultra_fast__,
    )
    results.check(
        "the plain optional field is unaffected",
        PlainOptional(shout="hey").shout == "hey",
    )


def test_construction_is_correct_through_model_validate(results: Results) -> None:
    """The dict entry point takes the same native path and gets the same answer."""
    row = OrmTimestamped.model_validate(
        {
            "id": 3,
            "title": "via model_validate",
            "score": 9,
            "created_at": datetime(2026, 5, 1, tzinfo=UTC),
            "updated_at": None,
        }
    )
    results.check(
        "model_validate fills every field including a None timestamp",
        row.id == 3
        and row.title == "via model_validate"
        and row.created_at == datetime(2026, 5, 1, tzinfo=UTC)
        and row.updated_at is None,
        repr(row.model_dump()),
    )
    results.rejects(
        "model_validate still rejects a bad scalar",
        lambda: OrmTimestamped.model_validate(
            {"id": 1, "title": "x", "score": "not-an-int"}
        ),
    )


def test_hybrid_extra_mode(results: Results) -> None:
    """A hybrid class judges "extra" against ALL its fields, not half of them.

    The hybrid path runs a native step over the natively-compiled fields and a
    Python step over the rest. The native step can only see the first half, so
    letting it enforce `extra="forbid"` made it reject the class's OWN nested
    field as an unknown key. That was reachable before — any class mixing a
    scalar with a list field — and became far easier to hit once timestamp
    columns started compiling natively, since the natively-compiled half is now
    rarely empty.
    """
    results.check(
        "the forbid class is on the hybrid path (native + nested both present)",
        bool(HybridForbid.__dhi_native_init_specs__)
        and bool(HybridForbid.__dhi_nested_field_specs__),
        f"native={HybridForbid.__dhi_native_init_specs__} "
        f"nested={HybridForbid.__dhi_nested_field_specs__}",
    )
    results.accepts(
        "forbid accepts its own nested field",
        lambda: HybridForbid(words=[Path("a/b")]),
    )
    results.accepts(
        "forbid accepts its own native field",
        lambda: HybridForbid(count=3),
    )
    results.accepts(
        "forbid accepts both together",
        lambda: HybridForbid(count=3, words=[Path("a"), Path("b")]),
    )
    results.rejects(
        "forbid still rejects a genuinely unknown key",
        lambda: HybridForbid(nonsense=1),
    )
    results.rejects(
        "forbid still rejects a bad value on the native half",
        lambda: HybridForbid(count="nope"),
    )

    collected = HybridAllow(count=1, words=[Path("a")], spare="kept")
    results.check(
        "allow collects only the genuinely unknown key",
        collected.__pydantic_extra__ == {"spare": "kept"},
        repr(collected.__pydantic_extra__),
    )
    results.check(
        "allow still assigns both declared fields",
        collected.count == 1 and collected.words == [Path("a")],
    )


def main() -> int:
    print("\n── Construction-path eligibility and the semantics it must keep ──\n")
    results = Results()
    for test in (
        test_eligibility,
        test_hybrid_extra_mode,
        test_model_dump_includes_timestamps,
        test_none_is_accepted_only_where_permitted,
        test_inner_constraints_survive,
        test_enum_coercion_survives,
        test_datetime_values_are_unchanged,
        test_strict_datetime_keeps_the_python_closure,
        test_custom_validator_on_optional_still_runs,
        test_construction_is_correct_through_model_validate,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Construction eligibility: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
