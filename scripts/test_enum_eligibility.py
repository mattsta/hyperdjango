#!/usr/bin/env python3
"""An enum column no longer demotes its class off the ultra-fast path.

A class reaches the ultra-fast construction path only when EVERY field compiles
to a native spec, and an enum field could not. Coercing a text column's `str`
(or an integer column's `int`) into a member is a CALL, and the native
validator had no way to make one: the spec's carrier slot already held nested
model classes, and an enum class is a type object too, so nothing could tell
them apart. A type code now does, and the native validator calls the class.

Eligibility changes are exactly the kind that quietly stop enforcing something,
so most of this file is about semantics rather than speed: that coercion still
happens on both the required and the optional form, that an invalid value is
still rejected with the message naming the enum, that int- and str-mixin enums
still behave as the mixed-in type, and that a validator written onto an enum
field runs — which it did not before, because the enum branch returned before
ever reaching the custom-validator loop.

# hyper-test: unit
"""

import enum
import sys
from dataclasses import dataclass, field
from typing import Annotated

from hyperdjango import _hyperdjango_native as native
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as OrmField
from hyperdjango.models import Model
from hyperdjango.validation.core import BaseModel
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


class Status(enum.Enum):
    DRAFT = "draft"
    LIVE = "live"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Tier(enum.StrEnum):
    FREE = "free"
    PAID = "paid"


class EnumModel(BaseModel):
    required: Status
    optional: Status | None = None
    level: Level = Level.LOW
    tier: Tier = Tier.FREE


class EnumOrm(TimestampMixin, Model):
    class Meta:
        table = "t8_enum_orm"

    id: int = OrmField(primary_key=True, auto=True)
    title: str = OrmField(max_length=50)
    status: Status = OrmField(default=Status.DRAFT)


def test_enum_classes_are_eligible(r: Results) -> None:
    print("\n[eligibility]")
    r.check("a plain enum model is ultra-fast", EnumModel.__dhi_use_ultra_fast__)
    r.check("no field is demoting it", not EnumModel.__dhi_has_nested_fields__)
    r.check("an ORM model with an enum column too", EnumOrm.__dhi_use_ultra_fast__)
    r.check(
        "the enum field is in the compiled specs",
        "status" in {s[0] for s in (EnumOrm.__dhi_native_init_specs__ or ())},
    )


def test_enum_coercion_on_both_forms(r: Results) -> None:
    print("\n[enum coercion]")
    m = EnumModel(required="live", optional="draft")
    r.check("required form coerces a raw str", m.required is Status.LIVE)
    r.check("optional form coerces a raw str", m.optional is Status.DRAFT)
    r.check("equality against a member holds", m.required == Status.LIVE)

    already = EnumModel(required=Status.LIVE)
    r.check("a member passes through unchanged", already.required is Status.LIVE)
    r.check("optional defaults to None", already.optional is None)
    r.check(
        "explicit None is accepted",
        EnumModel(required="live", optional=None).optional is None,
    )
    r.check("a declared default is the member", already.level is Level.LOW)


def test_int_and_str_mixin_enums(r: Results) -> None:
    print("\n[mixin enums]")
    m = EnumModel(required="live", level=2, tier="paid")
    r.check("IntEnum coerces from an int", m.level is Level.HIGH)
    r.check("and compares as an int", m.level == 2)
    r.check("StrEnum coerces from a str", m.tier is Tier.PAID)
    r.check("and is still a str", isinstance(m.tier, str) and m.tier == "paid")


def test_invalid_enum_values_are_rejected(r: Results) -> None:
    print("\n[invalid enum values]")
    for label, kwargs in (
        ("unknown string", {"required": "nope"}),
        ("wrong type", {"required": 7}),
        ("None where not permitted", {"required": None}),
        ("unknown on the optional form", {"required": "live", "optional": "nope"}),
    ):
        try:
            EnumModel(**kwargs)
        except ValidationErrors as exc:
            messages = [e.message for e in exc.errors]
            named = any("Invalid Status value" in msg for msg in messages)
            r.check(f"{label} rejected, naming the enum", named, str(messages))
        except ValidationError as exc:
            r.check(
                f"{label} rejected, naming the enum",
                "Invalid Status value" in exc.message,
            )
        else:
            r.check(f"{label} rejected, naming the enum", False, "accepted")


def test_a_missing_required_enum_still_says_so(r: Results) -> None:
    print("\n[required enum]")
    try:
        EnumModel()
    except ValidationErrors as exc:
        r.check(
            "an absent required enum reports 'Field required'",
            any(e.message == "Field required" for e in exc.errors),
            str([e.message for e in exc.errors]),
        )
    else:
        r.check("an absent required enum reports 'Field required'", False, "accepted")


def test_enum_survives_dump_and_json(r: Results) -> None:
    print("\n[enum serialization]")
    m = EnumModel(required="live")
    dumped = m.model_dump()
    r.check("model_dump keeps the member", dumped["required"] is Status.LIVE)
    r.check(
        "and the Python dump path agrees",
        m.model_dump(by_alias=True)["required"] is Status.LIVE,
    )
    r.check(
        "json mode emits the declared value",
        m.model_dump(mode="json")["required"] == "live",
        repr(m.model_dump(mode="json")["required"]),
    )
    # Compact separators: model_dump_json renders the way every other JSON
    # surface in this framework does, and the way its native writer does.
    r.check(
        "model_dump_json emits it too",
        '"required":"live"' in m.model_dump_json(),
        m.model_dump_json(),
    )
    r.check(
        "a str-mixin enum emits its value too",
        m.model_dump(mode="json")["tier"] == "free",
    )


def test_validate_field_refuses_an_enum_spec(r: Results) -> None:
    print("\n[the per-field entry point says what it cannot do]")
    enum_constraints = (
        9,
        0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    try:
        native.validate_field("live", "status", enum_constraints)
    except ValueError as exc:
        r.check(
            "validate_field refuses, saying why", "enum class" in str(exc), str(exc)
        )
    else:
        r.check("validate_field refuses, saying why", False, "accepted")


def test_a_custom_validator_on_an_enum_field_runs(r: Results) -> None:
    print("\n[a validator written onto an enum field]")
    seen: list[Status] = []

    def record(value: Status) -> Status:
        seen.append(value)
        return value

    class Watched(BaseModel):
        status: Annotated[Status, record]

    got = Watched(status="live")
    r.check("it still coerces", got.status is Status.LIVE)
    r.check(
        "and the validator saw the coerced member", seen == [Status.LIVE], repr(seen)
    )
    r.check(
        "so the class stays hybrid rather than skipping it",
        not Watched.__dhi_use_ultra_fast__,
    )


def main() -> int:
    print("\n── Enum columns on the ultra-fast path ──\n")
    results = Results()
    for test in (
        test_enum_classes_are_eligible,
        test_enum_coercion_on_both_forms,
        test_int_and_str_mixin_enums,
        test_invalid_enum_values_are_rejected,
        test_a_missing_required_enum_still_says_so,
        test_enum_survives_dump_and_json,
        test_validate_field_refuses_an_enum_spec,
        test_a_custom_validator_on_an_enum_field_runs,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Enum eligibility: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
