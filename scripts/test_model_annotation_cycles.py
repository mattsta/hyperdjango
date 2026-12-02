#!/usr/bin/env python3
"""Two classes may reference each other, written the way you would write them.

A field annotated with a class defined LOWER in the same module could not be
declared in source. The annotation resolved to a forward reference, the field
was dropped — no validator, no entry in `model_fields`, absent from every dump —
and a warning said so. The documented remedy was to write the annotation into
`__annotations__` by hand afterwards and call `model_rebuild(force=True)`, which
is not a thing anyone writes on purpose.

The class that completes such a cycle is itself a model, so its creation is the
event that can resolve the one waiting on it. That is what now happens: a class
whose annotations name something undefined goes on a pending list, and every
subsequent model class creation retries the list, handing over the class being
built by name (its module has not bound the name yet at that point). A pair that
reference each other therefore resolve at the moment the second one is defined.

What is left over is a name that is genuinely nowhere — a typo, or a type that
only exists under TYPE_CHECKING. That used to be a warning plus a silently
missing field, which is the worst of both. It is now one more resolution attempt
at first use, and then a refusal that names the class, the field, and the fix.

# hyper-test: unit
"""

import sys
from dataclasses import dataclass, field

from hyperdjango.validation.core import BaseModel, UnresolvedAnnotationError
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


# ── The pair, written as anyone would write it ─────────────────────────────
#
# Branch names Leaf before Leaf exists. Nothing below this pair rebuilds them.


class Branch(BaseModel):
    name: str
    leaf: Leaf | None = None


class Leaf(BaseModel):
    label: str
    back: Branch | None = None


# ── A three-class cycle, and a chain that closes from the far end ──────────


class Alpha(BaseModel):
    beta: Beta | None = None


class Beta(BaseModel):
    gamma: Gamma | None = None


class Gamma(BaseModel):
    alpha: Alpha | None = None


# ── A name that is genuinely nowhere ───────────────────────────────────────


class Broken(BaseModel):
    ok: int = 0
    bad: NoSuchTypeAnywhere | None = None  # noqa: F821


def test_mutual_reference_resolves(r: Results) -> None:
    print("\n[a mutual pair resolves when the second class is defined]")
    r.check("Branch has no unresolved fields", Branch.__dhi_unresolved_fields__ == ())
    r.check("and 'leaf' is a real field", "leaf" in Branch.model_fields)
    r.check("Leaf sees Branch too", "back" in Leaf.model_fields)

    branch = Branch(name="trunk", leaf={"label": "a"})
    r.check(
        "a dict is coerced into the referenced model", isinstance(branch.leaf, Leaf)
    )
    r.check("and its own fields validated", branch.leaf.label == "a")
    r.check("None is still permitted", Branch(name="bare").leaf is None)
    r.rejects("and the nested model still rejects bad data", lambda: Leaf(label=7))

    leaf = Leaf(label="x", back={"name": "trunk"})
    r.check("the other direction works too", isinstance(leaf.back, Branch))


def test_cycle_of_three_resolves(r: Results) -> None:
    print("\n[a three-class cycle resolves]")
    for cls in (Alpha, Beta, Gamma):
        r.check(
            f"{cls.__name__} has no unresolved fields",
            cls.__dhi_unresolved_fields__ == (),
            repr(cls.__dhi_unresolved_fields__),
        )
    a = Alpha(beta={"gamma": {"alpha": {}}})
    r.check("nested three deep round-trips", isinstance(a.beta, Beta))
    r.check("and the innermost link too", isinstance(a.beta.gamma, Gamma))


def test_dump_and_schema_include_the_field(r: Results) -> None:
    print("\n[the resolved field is a first-class field everywhere]")
    dumped = Branch(name="t", leaf={"label": "a"}).model_dump()
    r.check("model_dump carries it", dumped.get("leaf") == {"label": "a", "back": None})
    # Branch is part of a cycle, so the document takes the $ref root shape and
    # the real node lives in $defs.
    schema = Branch.model_json_schema()
    branch_node = schema["$defs"]["Branch"]
    r.check("model_json_schema describes it", "leaf" in branch_node["properties"])
    r.check("and points it at the other class", "Leaf" in schema["$defs"])


def test_a_name_that_is_nowhere_refuses(r: Results) -> None:
    print("\n[a name that is genuinely nowhere]")
    r.check(
        "the class records the field as unresolved",
        Broken.__dhi_unresolved_fields__ == ("bad",),
        repr(Broken.__dhi_unresolved_fields__),
    )
    try:
        Broken(ok=1)
    except UnresolvedAnnotationError as exc:
        message = str(exc)
        r.check("construction refuses", True)
        r.check("the message names the class", "Broken" in message, message)
        r.check("and the field", "'bad'" in message, message)
        r.check("and the fix", "model_rebuild()" in message, message)
    else:
        r.check("construction refuses", False, "no error raised")

    try:
        Broken.model_json_schema()
    except UnresolvedAnnotationError:
        r.check("schema generation refuses too", True)
    else:
        r.check("schema generation refuses too", False, "no error raised")


def test_defining_the_name_later_unblocks_it(r: Results) -> None:
    print("\n[defining the name later unblocks the class]")

    class LateRef(BaseModel):
        value: DefinedAfterwards | None = None  # noqa: F821

    r.check("blocked to start with", LateRef.__dhi_unresolved_fields__ == ("value",))

    class DefinedAfterwards(BaseModel):
        n: int = 0

    # LateRef is declared in a function body, so the module globals the resolver
    # reads never gain `DefinedAfterwards` — this is exactly the case the error
    # message points at model_rebuild() for.
    LateRef.model_rebuild(_types_namespace={"DefinedAfterwards": DefinedAfterwards})
    r.check("model_rebuild clears it", LateRef.__dhi_unresolved_fields__ == ())
    built = LateRef(value={"n": 3})
    r.check("and the field now validates", isinstance(built.value, DefinedAfterwards))
    r.check("with its value intact", built.value.n == 3)


def test_a_healthy_class_is_untouched(r: Results) -> None:
    print("\n[a class with nothing outstanding is unaffected]")

    class Plain(BaseModel):
        a: int
        b: str = "x"

    r.check("no unresolved fields", Plain.__dhi_unresolved_fields__ == ())
    r.check("still ultra-fast", Plain.__dhi_use_ultra_fast__)
    r.check("and still validates", Plain(a=1).a == 1)
    r.rejects("and still rejects", lambda: Plain(a="no"))


def main() -> int:
    print("\n── Two-class annotation cycles ──\n")
    results = Results()
    for test in (
        test_mutual_reference_resolves,
        test_cycle_of_three_resolves,
        test_dump_and_schema_include_the_field,
        test_a_name_that_is_nowhere_refuses,
        test_defining_the_name_later_unblocks_it,
        test_a_healthy_class_is_untouched,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Annotation cycles: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
