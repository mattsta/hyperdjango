#!/usr/bin/env python3
# hyper-test: unit
"""Which STORE the ORM's hydration constructors use, and who may call a wrapper.

Run: uv run hyper-test hydration_store_shape

What was wrong
--------------
``Model.from_record``, ``Model.from_partial_record`` and
``Model.from_validated_data`` each build the row's mapping as an ordinary
dictionary and then hand the whole thing to a freshly allocated instance in one
store. That store must not enter ``BaseModel.__setattr__`` — a hydration is not
an assignment anybody made, and the override exists to honour frozen fields and
validate-on-assignment — so all three spelled it
``object_setattr(instance, "__dict__", d)``: a CALL of the pinned
``object.__setattr__`` wrapper descriptor.

That was the right answer when it was written. It stopped being one when the
attribute-write audit measured what such a call costs and gave classes a
cheaper route: a class that guards nothing hands ``__setattr__`` back to
``object`` at class creation, which makes its ``tp_setattro`` the interpreter's
own generic setter, and ``instance.__dict__ = d`` on such a class is a plain
``STORE_ATTR`` with no Python frame and no descriptor call in between. Every
ORM model that is not frozen and did not ask for validate-on-assignment is such
a class. All three constructors went on calling the wrapper anyway, and each
call read a module global once per row to find it.

``scripts/bench_hydration_store_bisect.py`` prices the two over the same row:
2.4 M/s for the store the interpreter performs against 1.7 M/s for the same
store made by calling the wrapper — and that is with the wrapper hoisted into a
local, which the real code did not have. At width the row copy in front of the
store is the binding constraint and the two converge, which is why
``model_from_record`` read at the control with the call still in it and why the
shape survived. ``from_partial_record`` and ``from_validated_data`` had no
registry row at all until this work, so nothing had ever measured them.

What this proves
----------------
The shape, by reading ``hyperdjango/models.py`` as a syntax tree: each of the
three constructors decides its store on one class flag, stores through the
interpreter when that flag says the class has no override to enter, and keeps
the wrapper call only in the other branch — the one a frozen model, a
validate-on-assignment model or a model whose author wrote a ``__setattr__``
takes, where the interpreter's store would be refused or would re-enter the
override once per row.

And the inventory: every call of ``object_setattr`` or ``object.__setattr__``
anywhere under ``hyperdjango/`` is accounted for by name, with what it is. The
hydration fallbacks are listed individually; every other one is the written
constructor of a frozen dataclass, which is the only thing the pinned binding
is for, and no module may add a new kind of site without this test being
changed to say so.

And the answers, because a store is only correct if what it stores is what was
there before: all three entry points coerce an enum column and hydrate an STI
child as its own class; the two that read a DATABASE row translate a
custom-field column back and the one that takes validated data does not, which
is written down here so a later change cannot move it by accident;
``from_partial_record`` keeps its placeholders and they still refuse to be
read; a row hydrated through any of them still meets the frozen-field and
validate-on-assignment refusals on a USER write; a frozen model — which takes
the fallback branch — still hydrates; and twenty-four threads hydrating
through all three at once get twenty-four independent instances with no
mapping shared between them.

Reverting the store to ``object_setattr(instance, "__dict__", d)`` fails the
shape checks by name. Dropping the fallback branch fails the frozen-model
hydration check.

Measured peak RSS: 72 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import ast
import enum
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from hyperdjango.fields import MoneyField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.query import DeferredColumn, DeferredFieldError, DeferredSpec
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.config import ConfigDict
from hyperdjango.validation.core.validator import ValidationError

#: How many threads hydrate at once. The platform serves on this many.
CONCURRENCY: int = 24

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "hyperdjango"
MODELS_SOURCE = PACKAGE / "models.py"

#: The three constructors that build an instance without running ``__init__``.
HYDRATORS: tuple[str, ...] = (
    "from_record",
    "from_partial_record",
    "from_validated_data",
)

#: The class flag that says whether an assignment onto an instance of a class
#: is the interpreter's own store. Set where the assignment route is installed.
STORE_FLAG: str = "__dhi_store_is_objects__"

#: The ONE call of the wrapper each hydrator is allowed to keep, and why.
#:
#: A frozen model would refuse ``instance.__dict__ = d`` outright and a
#: validate-on-assignment model would re-enter its own override once per row,
#: so a class that guards assignment cannot be hydrated by the interpreter's
#: store. It is a call per row for such a class and no call at all for every
#: other one, which is every model an application declares unless it asked for
#: otherwise.
HYDRATION_FALLBACKS: dict[str, str] = {
    "from_record": "the guarded-class branch",
    "from_partial_record": "the guarded-class branch",
    "from_validated_data": "the guarded-class branch",
}

#: Every module under ``hyperdjango/`` that may call ``object_setattr`` or
#: ``object.__setattr__``, and what the calls in it are.
#:
#: There are exactly two kinds. ``hyperdjango/models.py`` holds the three
#: hydration fallbacks above. Everything else is the written constructor of a
#: **frozen** dataclass, or a ``__post_init__`` normalising a frozen instance's
#: own field — a frozen class cannot assign to itself, which is the whole point
#: of frozen, and the constructor the decorator would have generated reaches
#: ``object.__setattr__`` through a CLOSURE CELL once per field. A shared cell
#: does not parallelise at all, so the pinned module-level binding is strictly
#: better than what it replaced. It is not better than letting the interpreter
#: store, which is why nothing that CAN let the interpreter store may appear
#: here.
#:
#: ``hyperdjango/validation/core/model.py`` is the one entry that is neither:
#: ``BaseModel.__setattr__`` IS the override, and the store at its end has to
#: go around itself.
ALLOWED_MODULES: dict[str, str] = {
    "hyperdjango/models.py": "the three hydration fallbacks for a guarded class",
    "hyperdjango/accrual.py": "written constructors of the frozen window and state records, and frozen __post_init__ normalisation",
    "hyperdjango/windows.py": "written constructors of the frozen pick results, and frozen __post_init__ normalisation",
    "hyperdjango/audit.py": "frozen __post_init__ storing EntityRef's derived canonical key",
    "hyperdjango/auth/user.py": "written constructors of frozen dataclasses",
    "hyperdjango/channels.py": "written constructors of frozen dataclasses",
    "hyperdjango/currency.py": "frozen __post_init__ of Currency deriving its quantum from its minor units",
    "hyperdjango/metrics_catalog.py": "frozen __post_init__ of MetricAdapter and the written constructor of the frozen NormalisedUsage",
    "hyperdjango/sketch.py": "frozen __post_init__ of SketchSpec deriving its boundary table, index bounds and fingerprint",
    "hyperdjango/units.py": "frozen __post_init__ of Unit and Granularity and the written constructor of the frozen BoundGranularity",
    "hyperdjango/exprcore.py": "written constructor of the frozen column-scope record",
    "hyperdjango/guard/requirements.py": "written constructors of the frozen compiled requirement records",
    "hyperdjango/guard/types.py": "written constructors of frozen dataclasses",
    "hyperdjango/lookups.py": "written constructor of the frozen key-parts record",
    "hyperdjango/keyset.py": "written constructors of the frozen cursor records",
    "hyperdjango/orgs/api_keys.py": "written constructor of the frozen key-answer record",
    "hyperdjango/auth/service_identity.py": "written constructors of the frozen service principal and rotation result",
    "hyperdjango/auth/user_api_keys.py": "written constructors of the frozen user-key principal and owner-authority records",
    "hyperdjango/orgs/guard.py": "written constructors of the frozen compiled org check records",
    "hyperdjango/orgs/plans.py": "written constructor of the frozen plan snapshot",
    "hyperdjango/orgs/principal.py": "written constructors of frozen principal records",
    "hyperdjango/orgs/resource_keys.py": "the frozen KeyTransport stores its header lower-cased and pinned in __post_init__, once per declared transport",
    "hyperdjango/pricing.py": "written constructors of frozen dataclasses",
    "hyperdjango/query.py": "written constructors of frozen dataclasses",
    "hyperdjango/query_cache.py": "written constructor of the frozen version snapshot",
    "hyperdjango/realtime.py": "written constructors of the frozen live-query records",
    "hyperdjango/response.py": "written constructors of frozen dataclasses",
    "hyperdjango/rest.py": "written constructors of frozen dataclasses",
    "hyperdjango/signing.py": "written constructors of frozen dataclasses",
    "hyperdjango/standalone_middleware.py": "written constructors of frozen dataclasses",
    "hyperdjango/telemetry/context.py": "written constructors of frozen dataclasses",
    "hyperdjango/uploads.py": "written constructor of the frozen UploadPolicy, which checks its declaration and fixes a read-only type table",
    "hyperdjango/jobs/asset_partitions.py": "written constructors of the frozen StaticPartitions and MultiPartitions, which check the keys / dimensions they are given and store them as tuples",
    "hyperdjango/jobs/dags.py": "written constructor of the frozen OnUpdate, which checks its asset keys and stores them and its mode once",
    "hyperdjango/telemetry/sampling.py": "written constructors of frozen dataclasses",
    "hyperdjango/telemetry/tracing.py": "written constructors of frozen dataclasses",
    "hyperdjango/templating.py": "written constructors of frozen dataclasses",
    "hyperdjango/tenantref.py": "written constructor of the frozen tenant reference",
    "hyperdjango/validation/core/model.py": "the override's own store, plus frozen constructors",
    "hyperdjango/views.py": "written constructors of frozen dataclasses",
}


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Row(TimestampMixin, Model):
    """An ordinary model: nothing guarded, so the interpreter stores."""

    class Meta:
        table = "hydration_store_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    score: int = Field(default=0)
    colour: Colour | None = Field(default=None)


class Swatch(TimestampMixin, Model):
    """A column declared with ``create_field(...)``, translated on the way out."""

    class Meta:
        table = "hydration_store_swatches"

    id: int = Field(primary_key=True)
    label: str = Field(max_length=40)
    price: Decimal = create_field(MoneyField(), default=Decimal(0))


class Animal(TimestampMixin, Model):
    """The STI parent — one table, a discriminator, several classes."""

    class Meta:
        table = "hydration_store_animals"
        sti_column = "kind"

    id: int = Field(primary_key=True)
    name: str = Field(max_length=40)


class Cat(Animal):
    class Meta:
        sti_type = "cat"

    lives: int = Field(default=9)


class Locked(TimestampMixin, Model):
    """A frozen FIELD: the class keeps its override, so the fallback runs."""

    class Meta:
        table = "hydration_store_locked"

    id: int = Field(primary_key=True)
    label: str = Field(max_length=40, frozen=True)


class Checked(TimestampMixin, Model):
    """``validate_assignment``: also guarded, also the fallback."""

    model_config = ConfigDict(validate_assignment=True)

    class Meta:
        table = "hydration_store_checked"

    id: int = Field(primary_key=True)
    count: int = Field(default=0)


class FrozenRow(TimestampMixin, Model):
    """A frozen MODEL: ``instance.__dict__ = d`` would be refused outright."""

    model_config = ConfigDict(frozen=True)

    class Meta:
        table = "hydration_store_frozen"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=40)


def _record(index: int = 7) -> dict[str, object]:
    return {"id": index, "title": f"row-{index}", "score": 3, "colour": "red"}


def _spec() -> DeferredSpec:
    names = frozenset({"score", "colour"})
    return DeferredSpec(
        names=names,
        placeholders={name: DeferredColumn("Row", name) for name in names},
    )


def _hydrator_bodies() -> dict[str, ast.FunctionDef]:
    tree = ast.parse(MODELS_SOURCE.read_text())
    found: dict[str, ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in HYDRATORS:
            found[node.name] = node
    return found


def _wrapper_calls(node: ast.AST) -> list[ast.Call]:
    """Every ``object_setattr(...)`` / ``object.__setattr__(...)`` call under ``node``."""
    calls: list[ast.Call] = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        if (
            isinstance(func, ast.Name)
            and func.id == "object_setattr"
            or (
                isinstance(func, ast.Attribute)
                and func.attr == "__setattr__"
                and isinstance(func.value, ast.Name)
                and func.value.id == "object"
            )
        ):
            calls.append(sub)
    return calls


def _python_sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        source = path.read_text()
        if "setattr" not in source:
            continue
        yield path.relative_to(ROOT).as_posix(), ast.parse(source)


# ── the shape ────────────────────────────────────────────────────────────────


def test_each_hydrator_stores_through_the_interpreter() -> None:
    """The store is an assignment, taken when the class has no override."""
    for name, body in _hydrator_bodies().items():
        branches = [
            node
            for node in ast.walk(body)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Attribute)
            and node.test.attr == STORE_FLAG
        ]
        check(
            f"{name} decides its store on {STORE_FLAG}",
            len(branches) == 1,
            f"{len(branches)} such branches",
        )
        if len(branches) != 1:
            continue
        branch = branches[0]
        stores = [
            node.lineno
            for node in ast.walk(ast.Module(body=branch.body, type_ignores=[]))
            if isinstance(node, ast.Attribute)
            and node.attr == "__dict__"
            and isinstance(node.ctx, ast.Store)
        ]
        check(
            f"{name} stores instance.__dict__ = d when the class has no override",
            len(stores) == 1,
            f"{len(stores)} assignments in that branch",
        )
        check(
            f"{name} makes no wrapper call on that branch",
            not _wrapper_calls(ast.Module(body=branch.body, type_ignores=[])),
            "a wrapper call is still on the unguarded path",
        )


def test_the_only_wrapper_call_left_is_the_guarded_fallback() -> None:
    """A wrapper call may survive only in the branch a guarded class takes."""
    for name, body in _hydrator_bodies().items():
        branches = [
            node
            for node in ast.walk(body)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Attribute)
            and node.test.attr == STORE_FLAG
        ]
        calls = _wrapper_calls(body)
        check(
            f"{name} keeps exactly one wrapper call — {HYDRATION_FALLBACKS[name]}",
            len(calls) == 1,
            f"{len(calls)} calls",
        )
        if len(branches) != 1 or len(calls) != 1:
            continue
        fallback = ast.Module(body=branches[0].orelse, type_ignores=[])
        check(
            f"{name}'s wrapper call is on the guarded branch and nowhere else",
            len(_wrapper_calls(fallback)) == 1,
            "the call is not in the else of the store decision",
        )


def test_no_module_calls_a_wrapper_store_unaccounted_for() -> None:
    """The set of modules that call the wrapper is closed and named."""
    found: dict[str, int] = {}
    for relative, tree in _python_sources():
        calls = len(_wrapper_calls(tree))
        if calls:
            found[relative] = calls
    unlisted = sorted(set(found) - set(ALLOWED_MODULES))
    check(
        "no module calls object.__setattr__ without being accounted for",
        not unlisted,
        f"{unlisted} — a frozen dataclass constructor belongs on the list with "
        f"its reason; anything else should let the interpreter store",
    )
    gone = sorted(set(ALLOWED_MODULES) - set(found))
    check(
        "every module on the list still has calls to account for",
        not gone,
        f"{gone} no longer call it — drop them from the list",
    )


def test_models_keeps_only_the_three_fallbacks() -> None:
    """``models.py`` has no wrapper call outside the three hydrators."""
    tree = ast.parse(MODELS_SOURCE.read_text())
    total = len(_wrapper_calls(tree))
    check(
        "hyperdjango/models.py calls the wrapper exactly three times",
        total == len(HYDRATORS),
        f"{total} calls",
    )


def test_the_store_flag_reports_what_the_class_carries() -> None:
    """The flag is read back from the class, not inferred from its plan."""
    check(
        "an ordinary model stores through the interpreter",
        Row.__dhi_store_is_objects__ and Row.__setattr__ is object.__setattr__,
        f"{Row.__dhi_store_is_objects__}",
    )
    for guarded in (Locked, Checked, FrozenRow):
        check(
            f"{guarded.__name__} keeps its override and takes the fallback",
            not guarded.__dhi_store_is_objects__
            and guarded.__setattr__ is not object.__setattr__,
            f"{guarded.__dhi_store_is_objects__}",
        )


# ── the answers ──────────────────────────────────────────────────────────────


def test_from_record_hydrates_every_row_shape() -> None:
    row = Row.from_record(_record())
    check("the row carries its columns", (row.id, row.title) == (7, "row-7"))
    check("an enum column is coerced to its member", row.colour is Colour.RED)
    check("the row reports itself as read from the database", row._loaded_from_db)
    check(
        "its fields-set carries every field and is its own set",
        row.__pydantic_fields_set__ == set(Row.__dhi_field_names_tuple__)
        and row.__pydantic_fields_set__ is not Row.__dhi_field_names_set__,
    )
    check(
        "two hydrated rows share no mapping",
        Row.from_record(_record(1)).__dict__
        is not Row.from_record(_record(2)).__dict__,
    )

    swatch = Swatch.from_record({"id": 1, "label": "gold", "price": "12.50"})
    check(
        "a custom-field column is translated back",
        isinstance(swatch.price, Decimal) and swatch.price == Decimal("12.50"),
        f"{swatch.price!r}",
    )

    cat = Cat.from_record({"id": 3, "name": "tom", "kind": "cat", "lives": 7})
    check(
        "an STI child hydrates as its own class",
        isinstance(cat, Cat) and cat.lives == 7,
        f"{type(cat).__name__}",
    )


def test_from_partial_record_hydrates_and_refuses_what_it_did_not_load() -> None:
    partial = Row.from_partial_record({"id": 4, "title": "narrowed"}, _spec())
    check("a narrowed row carries what it loaded", partial.title == "narrowed")
    check(
        "its fields-set names only the columns that arrived",
        partial.__pydantic_fields_set__ == {"id", "title"},
        f"{sorted(partial.__pydantic_fields_set__)}",
    )
    check("it reports itself as read from the database", partial._loaded_from_db)
    try:
        bool(partial.score)
    except DeferredFieldError as exc:
        check("an unloaded column refuses to be read", "score" in str(exc), str(exc))
    else:
        check("an unloaded column refuses to be read", False, "it read as data")


def test_from_validated_data_fills_defaults_and_coerces() -> None:
    built = Row.from_validated_data({"id": 9, "title": "bulk", "colour": "blue"})
    check("a validated row carries what was supplied", built.title == "bulk")
    check("an enum value is coerced", built.colour is Colour.BLUE)
    check("an omitted field takes its default", built.score == 0)
    check(
        "the fields-set names only what the caller supplied",
        "score" not in built.__pydantic_fields_set__,
        f"{sorted(built.__pydantic_fields_set__)}",
    )
    try:
        Row.from_validated_data({"id": 9, "title": "bulk", "colour": "chartreuse"})
    except Exception as exc:  # noqa: BLE001 — the type is the subject of the check
        check(
            "an unmappable enum value is still refused per row",
            "chartreuse" in str(exc),
            str(exc),
        )
    else:
        check("an unmappable enum value is still refused per row", False, "accepted")


def test_the_three_entry_points_agree_where_they_should() -> None:
    """The same row through all three, and the one place they differ on purpose.

    Two of these build an instance out of a DATABASE row and one builds it out
    of a dict a batch validator accepted, so they are not interchangeable and
    the store must not make them look as if they were. Enum coercion and STI
    class selection belong to all three; translating a custom-field column back
    belongs only to the two that read a row, because a caller-supplied value is
    already what the field accepts. Writing both halves down is what keeps a
    later change from quietly moving one.
    """
    columns: dict[str, object] = {"id": 1, "label": "gold", "price": "12.50"}
    from_row = Swatch.from_record(dict(columns))
    from_partial = Swatch.from_partial_record(
        dict(columns), DeferredSpec(names=frozenset(), placeholders={})
    )
    check(
        "both row constructors translate a custom-field column back",
        isinstance(from_row.price, Decimal)
        and from_row.price == from_partial.price == Decimal("12.50"),
        f"{from_row.price!r} {from_partial.price!r}",
    )
    supplied = Swatch.from_validated_data({"id": 1, "label": "gold", "price": "12.50"})
    check(
        "the validated-data constructor stores what it was handed, untranslated",
        supplied.price == "12.50",
        f"{supplied.price!r}",
    )

    enums = {
        "from_record": Row.from_record(_record()).colour,
        "from_partial_record": Row.from_partial_record(
            _record(), DeferredSpec(names=frozenset(), placeholders={})
        ).colour,
        "from_validated_data": Row.from_validated_data(_record()).colour,
    }
    check(
        "all three coerce an enum column to its member",
        set(enums.values()) == {Colour.RED},
        f"{enums}",
    )

    kitten = {"id": 3, "name": "tom", "kind": "cat", "lives": 7}
    classes = {
        "from_record": type(Cat.from_record(dict(kitten))),
        "from_partial_record": type(
            Cat.from_partial_record(
                dict(kitten), DeferredSpec(names=frozenset(), placeholders={})
            )
        ),
        "from_validated_data": type(Cat.from_validated_data(dict(kitten))),
    }
    check(
        "all three hydrate an STI child as its own class",
        set(classes.values()) == {Cat},
        f"{classes}",
    )


def test_a_guarded_model_still_hydrates() -> None:
    """The fallback branch is the only thing that makes these work.

    A frozen model refuses ``instance.__dict__ = d`` the same way it refuses
    every other assignment, so dropping the branch does not make hydration
    slower — it makes it raise. Each of these is reported by name rather than
    allowed to escape, because a raise here is the defect this test is for.
    """
    spec = DeferredSpec(
        names=frozenset({"title"}),
        placeholders={"title": DeferredColumn("FrozenRow", "title")},
    )
    cases: tuple[tuple[str, Callable[[], object], Callable[[object], bool]], ...] = (
        (
            "a frozen model hydrates",
            lambda: FrozenRow.from_record({"id": 2, "title": "fixed"}),
            lambda row: row.title == "fixed",
        ),
        (
            "a frozen model hydrates partially too",
            lambda: FrozenRow.from_partial_record({"id": 3}, spec),
            lambda row: row.id == 3,
        ),
        (
            "a validate-on-assignment model builds from validated data",
            lambda: Checked.from_validated_data({"id": 5, "count": 2}),
            lambda row: row.count == 2,
        ),
    )
    for label, build, holds in cases:
        try:
            row = build()
        except TypeError as exc:
            check(label, False, f"hydration was refused: {exc}")
            continue
        check(label, holds(row), f"{row!r}")


def test_a_user_write_still_meets_the_guard() -> None:
    """Hydration goes around the override; a USER write does not."""
    row = Row.from_record(_record())
    row.title = "renamed"
    check("an ordinary write lands", row.title == "renamed")
    check("and it lands in the instance dict", row.__dict__["title"] == "renamed")

    locked = Locked.from_record({"id": 1, "label": "fixed"})
    try:
        locked.label = "changed"
    except TypeError as exc:
        check("a frozen field still refuses assignment", "frozen" in str(exc), str(exc))
    else:
        check("a frozen field still refuses assignment", False, f"{locked.label!r}")

    frozen = FrozenRow.from_record({"id": 2, "title": "fixed"})
    try:
        frozen.title = "changed"
    except TypeError as exc:
        check("a frozen model still refuses assignment", "frozen" in str(exc), str(exc))
    else:
        check("a frozen model still refuses assignment", False, f"{frozen.title!r}")

    checked = Checked.from_record({"id": 1, "count": 3})
    try:
        checked.count = "not a number"
    except ValidationError as exc:
        check("validate_assignment still refuses a bad value", "count" in str(exc))
    else:
        check("validate_assignment still refuses a bad value", False, "accepted")
    check("and the refused write left the old value", checked.count == 3)


def test_concurrent_hydration_is_independent() -> None:
    def one(index: int) -> bool:
        plain = Row.from_record(_record(index))
        partial = Row.from_partial_record({"id": index, "title": f"p-{index}"}, _spec())
        built = Row.from_validated_data({"id": index, "title": f"b-{index}"})
        return (
            plain.id == index
            and plain.colour is Colour.RED
            and partial.title == f"p-{index}"
            and built.title == f"b-{index}"
            and plain.__dict__ is not partial.__dict__
            and partial.__dict__ is not built.__dict__
        )

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = list(pool.map(one, range(CONCURRENCY)))
    check(
        f"{CONCURRENCY} threads hydrated through all three entry points "
        f"and got independent instances",
        all(results),
        f"{results.count(False)} of {CONCURRENCY} threads disagreed",
    )


def main() -> bool:
    print("=" * 70)
    print("hydration store shape")
    print("=" * 70)
    test_each_hydrator_stores_through_the_interpreter()
    test_the_only_wrapper_call_left_is_the_guarded_fallback()
    test_no_module_calls_a_wrapper_store_unaccounted_for()
    test_models_keeps_only_the_three_fallbacks()
    test_the_store_flag_reports_what_the_class_carries()
    test_from_record_hydrates_every_row_shape()
    test_from_partial_record_hydrates_and_refuses_what_it_did_not_load()
    test_from_validated_data_fills_defaults_and_coerces()
    test_the_three_entry_points_agree_where_they_should()
    test_a_guarded_model_still_hydrates()
    test_a_user_write_still_meets_the_guard()
    test_concurrent_hydration_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
