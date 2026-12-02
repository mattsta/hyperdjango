#!/usr/bin/env python3
"""Everything written inside an `Annotated` survives being wrapped in Optional.

`Annotated[T, ...] | None` used to arrive at the validator builder with the
`Annotated` still wrapped around it, because the Optional branch recurses with
the union's single non-None member passed through verbatim. The builder reads
that argument as the field's type, so the type it compared against became
`typing.Annotated` — which matches no branch of the type-check chain — and the
metadata list stayed empty. The result was a field that validated nothing at
all: a `str` field accepted an int, a `ge=10` field accepted 1, and a callable
validator written into the annotation was never called.

The required form (`Annotated[str, shout]`) always worked; this file pins that
too, so the fix cannot regress the shape it was already right about.

It also pins the dump gate that the fix uncovered. `model_dump()` and
`model_dump_json()` took a native fast path whenever the class had ANY compiled
specs, and that serializer walks the specs — so on a class where one field
stayed on the Python side, the caller silently got a dict (or a JSON object)
missing that field. The gate is now "the specs are the whole answer for this
class" — which covers that case plus a computed field and an excluded one;
`scripts/test_model_dump_json_native.py` holds the rest of it.

# hyper-test: unit
"""

import enum
import sys
from dataclasses import dataclass, field
from typing import Annotated, Optional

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


def shout(value: str) -> str:
    """A plain callable used as annotation metadata."""
    return value.upper()


def hush(value: str) -> str:
    return value.lower()


class Exclaim:
    """A callable object used as annotation metadata."""

    def __call__(self, value: str) -> str:
        return value + "!"


class Trimmer:
    """Metadata exposing the `.validate(value, field_name)` protocol."""

    def validate(self, value: str, field_name: str) -> str:
        return value.strip()


def test_callable_runs_on_the_required_form(r: Results) -> None:
    print("\n[callable metadata — required form]")

    class M(BaseModel):
        x: Annotated[str, shout]

    r.check("plain callable runs", M(x="hi").x == "HI", repr(M(x="hi").x))

    class WithObject(BaseModel):
        x: Annotated[str, Exclaim()]

    r.check("callable object runs", WithObject(x="hi").x == "hi!")

    class WithProtocol(BaseModel):
        x: Annotated[str, Trimmer()]

    r.check("validate() protocol runs", WithProtocol(x="  hi  ").x == "hi")


def test_callable_runs_through_optional(r: Results) -> None:
    print("\n[callable metadata — Optional form]")

    class M(BaseModel):
        x: Annotated[str, shout] | None = None

    r.check("callable runs inside Optional", M(x="hi").x == "HI", repr(M(x="hi").x))
    r.check("None still passes through", M().x is None)
    r.check("explicit None still passes through", M(x=None).x is None)

    class Typed(BaseModel):
        x: Optional[Annotated[str, shout]] = None  # noqa: UP045

    r.check("typing.Optional spelling too", Typed(x="hi").x == "HI")


def test_constraints_survive_optional(r: Results) -> None:
    print("\n[declared constraints — Optional form]")

    class M(BaseModel):
        s: Annotated[str, Field(min_length=3, max_length=5)] | None = None
        n: Annotated[int, Field(ge=10)] | None = None

    r.rejects("min_length enforced under Optional", lambda: M(s="ab"))
    r.rejects("max_length enforced under Optional", lambda: M(s="abcdef"))
    r.accepts("in-range string accepted", lambda: M(s="abcd"))
    r.rejects("ge bound enforced under Optional", lambda: M(n=1))
    r.accepts("in-range number accepted", lambda: M(n=10))
    r.check("None still permitted for both", M().s is None and M().n is None)


def test_type_check_survives_optional(r: Results) -> None:
    print("\n[type check — Optional form]")

    class M(BaseModel):
        s: Annotated[str, Field(min_length=1)] | None = None
        n: Annotated[int, Field(ge=0)] | None = None

    r.rejects("int rejected by an Annotated str field", lambda: M(s=12345))
    r.rejects("str rejected by an Annotated int field", lambda: M(n="nope"))


def test_metadata_order_is_inner_first(r: Results) -> None:
    print("\n[metadata order]")

    class M(BaseModel):
        x: Annotated[Annotated[str, shout], hush] | None = None

    # shout uppercases, hush lowercases. Inner-first ordering ends lowercase;
    # the reverse would end uppercase, so the value names the order.
    r.check("inner metadata runs before outer", M(x="Hi").x == "hi", repr(M(x="Hi").x))

    class N(BaseModel):
        x: Annotated[Annotated[str, hush], shout] | None = None

    r.check("and the other way round", N(x="Hi").x == "HI", repr(N(x="Hi").x))


def test_constrained_optional_is_natively_eligible(r: Results) -> None:
    print("\n[eligibility]")

    class M(BaseModel):
        x: Annotated[str, Field(max_length=4)] | None = None

    # dynamic-attr: __dhi_native_plan__ is present only on a validator closure
    # that compiled natively — its presence IS the question being asked
    r.check(
        "constrained Optional compiles to a native spec",
        getattr(M.__dhi_validators__["x"], "__dhi_native_plan__", None) is not None,
    )
    r.check("and the class reaches the ultra-fast path", M.__dhi_use_ultra_fast__)
    r.rejects("while still enforcing the length", lambda: M(x="abcde"))
    r.accepts("and still accepting None", lambda: M(x=None))


class Tier(enum.Enum):
    FREE = "free"
    PAID = "paid"


def test_dump_covers_every_field_on_a_hybrid_class(r: Results) -> None:
    print("\n[dump gate]")

    class Hybrid(BaseModel):
        name: str
        # A callable in the annotation keeps this field on the Python side, so
        # the compiled specs cover `name` and `tier` but not `note`.
        note: Annotated[str, shout] | None = None
        tier: Tier = Tier.FREE

    obj = Hybrid(name="a", note="hi")
    r.check("class really is hybrid", Hybrid.__dhi_has_nested_fields__)
    dumped = obj.model_dump()
    r.check(
        "model_dump keeps the Python-side field",
        set(dumped) == {"name", "note", "tier"},
        repr(sorted(dumped)),
    )
    r.check("and its value is the validated one", dumped["note"] == "HI")
    as_json = obj.model_dump_json()
    r.check("model_dump_json keeps it too", '"note"' in as_json, as_json)


def main() -> int:
    print("\n── Annotated metadata survives Optional ──\n")
    results = Results()
    for test in (
        test_callable_runs_on_the_required_form,
        test_callable_runs_through_optional,
        test_constraints_survive_optional,
        test_type_check_survives_optional,
        test_metadata_order_is_inner_first,
        test_constrained_optional_is_natively_eligible,
        test_dump_covers_every_field_on_a_hybrid_class,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Annotated metadata: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
