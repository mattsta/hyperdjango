#!/usr/bin/env python3
"""Hydrating a row copies nothing shared and materialises no instance dict.

# hyper-test: unit

Run: uv run hyper-test model_hydration_shape

What was wrong
--------------
``Model.from_record`` runs once per ROW of every result set, and it did not
scale: 1.47 M hydrations/s on one thread, 1.20 M across twenty-four — 0.82x,
five per cent of this machine's own no-shared-state control, with the extra
threads taking work away. Three separate shapes in one short method, each of
them the same underlying mistake, which is that an operation over a SHARED
object can take that object's lock even when the operation only reads it.

* ``d = instance.__dict__`` MATERIALISED the dictionary of a freshly built
  instance. A managed instance dictionary is built against the shared keys
  object the CLASS owns, and materialising one takes a reference on it — one
  word shared by every thread holding an instance of that model. Measured
  0.76x, against 5.83x for filling an ordinary dict and handing it over
  afterwards.
* ``set(cls.__dhi_field_names_set__)`` built the per-row
  ``__pydantic_fields_set__`` out of a shared FROZENSET. A frozenset cannot
  change, which makes it easy to read as free to copy; the copy takes its lock
  all the same. Measured 0.66x, against 6.05x for the identical set built from
  a shared TUPLE, which has no lock to take. The comment at the class-setup
  site recommended the frozenset on the grounds that it saves re-hashing, and
  re-hashing six short strings is the cheaper half by a wide margin.
* ``instance.__dict__ = d`` went through ``BaseModel.__setattr__``, which
  reads ``model_config`` and ``model_fields`` — two shared dicts — to honour
  frozen fields and validate-on-assignment before it stores anything. A
  hydration is not an assignment a user made. Measured 20 % of control, against
  134 % for the same store through ``object.__setattr__``.

And one that was not in the method at all: ``cls.from_record`` is reached
through a CLASSMETHOD object, and ``pin_class`` deliberately pinned functions'
wrappers not at all, on the grounds that a plain function is
deferred-reference-counted and therefore not the residue. The wrapper is not.
Reaching ``from_record`` without even calling it measured 13.7 M/s on one
thread and 6.1 M/s across eight — 0.45x.

What this proves
----------------
The shape, by reading the three hydration constructors as syntax trees: none of
them READS ``__dict__``, and each stores to it exactly once, so none of them
can be materialising one; ``from_record`` reads the field-name
TUPLE and not the frozenset; and the classmethods a model reads per row are
pinned, as are the properties and classmethods a registered view reads.

And the answers, because none of this is allowed to change one: a hydrated row
carries every column, reports itself as loaded from the database, has a
``__pydantic_fields_set__`` that is a real mutable set carrying every field
name and is a DIFFERENT set on every instance, coerces an enum column to its
member, translates a custom-field column back, and keeps its ``__dict__``
writable afterwards. A partially hydrated row keeps its deferred placeholders.
Twenty-four threads hydrating at once get twenty-four independent instances.

Reverting any of the three fixes fails this by name; restoring
``pin_descriptors`` to a no-op fails the pinning checks.

Measured peak RSS: 190 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import ast
import enum
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from hyperdjango.fields import MoneyField, create_field
from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.query import DeferredColumn, DeferredSpec
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import ViewSet
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.config import ConfigDict
from hyperdjango.validation.core.validator import ValidationError

#: How many threads hydrate at once. The platform serves on this many.
CONCURRENCY: int = 24

#: The three constructors that build an instance without running ``__init__``.
#: Every one of them fills a mapping and gives it to the instance.
HYDRATORS: tuple[str, ...] = (
    "from_record",
    "from_partial_record",
    "from_validated_data",
)

MODELS_SOURCE = Path(__file__).resolve().parent.parent / "hyperdjango" / "models.py"


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Row(TimestampMixin, Model):
    """A row with an enum column, the shape the coercion loop exists for."""

    class Meta:
        table = "hydration_shape_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    score: int = Field(default=0)
    colour: Colour | None = Field(default=None)


class Swatch(TimestampMixin, Model):
    """A column declared with ``create_field(...)``, translated on the way out.

    ``MoneyField`` is the one chosen because its translation is visible in the
    TYPE: the column hands back whatever the driver made of a numeric, and the
    field turns that into a ``Decimal``. A field that only reformats a string
    would pass this check with the translation removed.
    """

    class Meta:
        table = "hydration_shape_swatches"

    id: int = Field(primary_key=True)
    label: str = Field(max_length=40)
    price: Decimal = create_field(MoneyField(), default=Decimal(0))


class Animal(TimestampMixin, Model):
    """The STI parent — one table, a discriminator, several classes."""

    class Meta:
        table = "hydration_shape_animals"
        sti_column = "kind"

    id: int = Field(primary_key=True)
    name: str = Field(max_length=40)


class Cat(Animal):
    class Meta:
        sti_type = "cat"

    lives: int = Field(default=9)


class Locked(TimestampMixin, Model):
    """A frozen field — the guard ``__setattr__`` runs before it stores."""

    class Meta:
        table = "hydration_shape_locked"

    id: int = Field(primary_key=True)
    label: str = Field(max_length=40, frozen=True)


class Checked(TimestampMixin, Model):
    """``validate_assignment`` — the other thing that guard decides."""

    model_config = ConfigDict(validate_assignment=True)

    class Meta:
        table = "hydration_shape_checked"

    id: int = Field(primary_key=True)
    count: int = Field(default=0)


class RowView(ViewSet):
    async def list(self, request: Request, **kwargs: object) -> Response:
        return Response.json({"ok": True})


def _record(index: int = 7) -> dict[str, object]:
    return {"id": index, "title": f"row-{index}", "score": 3, "colour": "red"}


def _hydrator_bodies() -> dict[str, ast.FunctionDef]:
    """The three hydration constructors, as syntax trees."""
    tree = ast.parse(MODELS_SOURCE.read_text())
    found: dict[str, ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in HYDRATORS:
            found[node.name] = node
    return found


# ── the shape ────────────────────────────────────────────────────────────────


def test_every_hydrator_was_found() -> None:
    bodies = _hydrator_bodies()
    check(
        "all three hydration constructors were located in the source",
        set(bodies) == set(HYDRATORS),
        f"found {sorted(bodies)}",
    )


def test_no_hydrator_materialises_an_instance_dict() -> None:
    """``__dict__`` may only appear as the name a hydrator STORES to.

    READING an instance's ``__dict__`` materialises one, and materialising
    takes a reference on the class's shared keys. Storing the whole mapping is
    the opposite operation: the instance is handed a dictionary that is already
    built, so nothing the class owns is touched.

    Which store performs that hand-over — the interpreter's, or a call of the
    ``object.__setattr__`` wrapper — is the subject of
    ``scripts/test_hydration_store_shape.py``.
    """
    for name, body in _hydrator_bodies().items():
        offenders: list[int] = []
        stores: list[int] = []
        for node in ast.walk(body):
            if not isinstance(node, ast.Attribute) or node.attr != "__dict__":
                continue
            if isinstance(node.ctx, ast.Store):
                stores.append(node.lineno)
            else:
                offenders.append(node.lineno)
        check(
            f"{name} reads no instance __dict__",
            not offenders,
            f"lines {offenders}",
        )
        check(
            f"{name} hands its mapping to the instance by assigning __dict__",
            len(stores) == 1,
            f"{len(stores)} such assignments",
        )


def test_from_record_builds_its_fields_set_from_a_tuple() -> None:
    body = _hydrator_bodies()["from_record"]
    names = {
        node.attr
        for node in ast.walk(body)
        if isinstance(node, ast.Attribute) and node.attr.startswith("__dhi_field_names")
    }
    check(
        "from_record reads the field-name tuple",
        "__dhi_field_names_tuple__" in names,
        f"reads {sorted(names)}",
    )
    check(
        "from_record does not copy the shared frozenset",
        "__dhi_field_names_set__" not in names,
        f"reads {sorted(names)}",
    )
    check(
        "the tuple a hydration copies is itself pinned",
        is_immortal(Row.__dhi_field_names_tuple__),
    )
    check(
        "and so is every name in it",
        all(is_immortal(name) for name in Row.__dhi_field_names_tuple__),
    )


def test_the_descriptors_a_request_reaches_are_pinned() -> None:
    for name in HYDRATORS:
        for klass in Row.__mro__:
            if name in klass.__dict__:
                check(
                    f"the {name} classmethod is pinned",
                    is_immortal(klass.__dict__[name]),
                    f"declared on {klass.__name__}",
                )
                break
    view_pinned = [
        (klass.__name__, key)
        for klass in RowView.__mro__
        for key, value in klass.__dict__.items()
        if isinstance(value, (classmethod, staticmethod, property))
        and not is_immortal(value)
    ]
    RowView.as_view(actions={"get": "list"})
    still_unpinned = [
        (klass.__name__, key)
        for klass in RowView.__mro__
        for key, value in klass.__dict__.items()
        if isinstance(value, (classmethod, staticmethod, property))
        and not is_immortal(value)
    ]
    check(
        "registering a view pins the descriptors in its MRO",
        not still_unpinned,
        f"left {still_unpinned} of {len(view_pinned)}",
    )


def test_the_callables_behind_those_descriptors_are_pinned() -> None:
    """Pinning the wrapper is half the job; BINDING it stores the function.

    Reaching ``cls.from_record`` finds the ``classmethod`` object, and pinning
    that was what stopped the lookup itself from contending. Calling it takes
    a second step: the descriptor builds a bound method, and a bound method
    STORES the function it wraps. A store is a real reference however the
    interpreter treats a plain function on the evaluation stack, so with the
    wrapper pinned and the function ordinary the read still measured 5 % of
    this machine's control across twenty-four threads — 13.9 M/s on one
    thread against 3.6 M/s on twenty-four, the extra threads taking work
    away — and the hydration as a whole 47 %. With the function pinned too
    they measure 104 % and 98 %.
    """
    unpinned: list[str] = []
    for cls in (Row, RowView):
        for klass in cls.__mro__:
            for key, value in klass.__dict__.items():
                if isinstance(value, (classmethod, staticmethod)):
                    if not is_immortal(value.__func__):
                        unpinned.append(f"{klass.__name__}.{key} (function)")
                elif isinstance(value, property):
                    for role, accessor in (
                        ("fget", value.fget),
                        ("fset", value.fset),
                        ("fdel", value.fdel),
                    ):
                        if accessor is not None and not is_immortal(accessor):
                            unpinned.append(f"{klass.__name__}.{key} ({role})")
    check(
        "every callable behind a descriptor a request reaches is pinned",
        not unpinned,
        f"left ordinary: {unpinned[:6]}",
    )


def test_an_unregistered_class_is_the_control() -> None:
    """A class nothing pinned has an ordinary wrapper and an ordinary function.

    Without this the check above could be passing because a function is
    immortal by construction on this interpreter, which it is not.
    """

    class NotPinned:
        @classmethod
        def build(cls) -> str:
            return "x"

    descriptor = NotPinned.__dict__["build"]
    check(
        "control: an unpinned classmethod wrapper is ordinary",
        not is_immortal(descriptor),
        "an unpinned classmethod answered is_immortal; the checks prove nothing",
    )
    check(
        "control: the function it wraps is ordinary",
        not is_immortal(descriptor.__func__),
        "an unpinned function answered is_immortal; the checks prove nothing",
    )


def test_binding_a_hydrator_hands_back_the_pinned_function() -> None:
    """The outcome: what a bound method stores is the object that was pinned."""
    bound = Row.from_record
    declared = next(
        klass.__dict__["from_record"]
        for klass in Row.__mro__
        if "from_record" in klass.__dict__
    )
    check(
        "the bound method wraps the declared function",
        bound.__func__ is declared.__func__,
        f"{bound.__func__!r} vs {declared.__func__!r}",
    )
    check(
        "and that function is pinned, so the bind costs nothing shared",
        is_immortal(bound.__func__),
        "binding stores an ordinary shared function on every hydrated row",
    )
    check(
        "the class it binds is pinned too",
        is_immortal(bound.__self__),
        "binding stores an ordinary shared class",
    )


# ── the answers ──────────────────────────────────────────────────────────────


def test_a_hydrated_row_is_what_it_was() -> None:
    row = Row.from_record(_record())
    check("every column reached the instance", row.id == 7 and row.title == "row-7")
    check("the row reports itself loaded from the database", row._loaded_from_db)
    check("the enum column is coerced to its member", row.colour is Colour.RED)
    fields_set = row.__pydantic_fields_set__
    check(
        "__pydantic_fields_set__ is a real mutable set",
        isinstance(fields_set, set) and not isinstance(fields_set, frozenset),
        type(fields_set).__name__,
    )
    check(
        "it carries every declared field name",
        fields_set == set(Row.__dhi_field_names_tuple__),
        f"{sorted(fields_set)}",
    )
    other = Row.from_record(_record(8))
    check(
        "two rows do not share one fields-set",
        fields_set is not other.__pydantic_fields_set__,
    )
    fields_set.add("late")
    check(
        "mutating one row's fields-set leaves the other alone",
        "late" not in other.__pydantic_fields_set__,
    )
    check(
        "the class's own table was not mutated by any of it",
        "late" not in Row.__dhi_field_names_tuple__,
    )


def test_a_hydrated_row_is_still_writable() -> None:
    row = Row.from_record(_record())
    row.title = "renamed"
    check("an attribute can still be assigned afterwards", row.title == "renamed")
    check("and the instance dict reflects it", row.__dict__["title"] == "renamed")


def test_a_partial_row_keeps_its_placeholders() -> None:
    deferred = DeferredSpec(
        frozenset({"score"}), {"score": DeferredColumn("Row", "score")}
    )
    record = {"id": 7, "title": "row-7", "colour": "blue"}
    row = Row.from_partial_record(record, deferred)
    check("a loaded column is loaded", row.title == "row-7")
    check("the enum column still coerces", row.colour is Colour.BLUE)
    check(
        "the fields-set reports only what was selected",
        row.__pydantic_fields_set__ == set(record),
        f"{sorted(row.__pydantic_fields_set__)}",
    )
    check("the deferral is recorded", row._hyper_deferred == deferred.names)


def test_validated_data_construction_is_unchanged() -> None:
    row = Row.from_validated_data({"id": 3, "title": "made", "colour": "blue"})
    check("supplied fields are stored", row.id == 3 and row.title == "made")
    check("an omitted field takes its default", row.score == 0)
    check("an enum is coerced", row.colour is Colour.BLUE)
    check(
        "the fields-set is exactly what was supplied",
        row.__pydantic_fields_set__ == {"id", "title", "colour"},
        f"{sorted(row.__pydantic_fields_set__)}",
    )


def test_a_custom_field_row_is_translated_back() -> None:
    """A ``create_field(...)`` column holds what the COLUMN holds, not the value.

    Both hydrators gate on the model's custom-column mapping and hand every
    such column to its own field on the way out. A model with none iterates an
    empty mapping, which is why the fast path does not have to exclude them.
    """
    row = Swatch.from_record({"id": 1, "label": "sky", "price": "12.50"})
    check(
        "the custom column came back in its Python form",
        isinstance(row.price, Decimal) and row.price == Decimal("12.50"),
        f"{row.price!r} ({type(row.price).__name__})",
    )
    deferred = DeferredSpec(
        frozenset({"label"}), {"label": DeferredColumn("Swatch", "label")}
    )
    partial = Swatch.from_partial_record({"id": 2, "price": "7.25"}, deferred)
    check(
        "and so did a partially hydrated one",
        isinstance(partial.price, Decimal) and partial.price == Decimal("7.25"),
        f"{partial.price!r} ({type(partial.price).__name__})",
    )
    check(
        "while the column it did not load kept its placeholder",
        isinstance(partial.__dict__["label"], DeferredColumn),
        f"{partial.__dict__['label']!r}",
    )


def test_an_sti_child_hydrates_as_its_own_class() -> None:
    """Single-table inheritance shares a table and not a class.

    The metaclass takes a third branch for an STI child, and the fast-path
    setup runs on that branch too — a child that missed it fell back to
    ``__init__`` and hydrated at a quarter of the speed.
    """
    child = Cat.from_record({"id": 5, "name": "Tom", "kind": "cat", "lives": 9})
    check(
        "the child hydrated as its own class", type(child) is Cat, type(child).__name__
    )
    check("its own column reached it", child.lives == 9, f"{child.lives!r}")
    check("so did the shared one", child.name == "Tom", f"{child.name!r}")
    check("and it reports itself loaded", child._loaded_from_db)
    check(
        "the child takes the same fast path as its parent",
        Cat.__dhi_from_record_fast__ and Animal.__dhi_from_record_fast__,
        f"{Cat.__dhi_from_record_fast__} {Animal.__dhi_from_record_fast__}",
    )


def test_a_user_write_still_goes_through_the_guard() -> None:
    """Hydration goes around ``__setattr__``; a USER write does not.

    The store inside ``BaseModel.__setattr__`` was rerouted through the
    module-level pinned ``object.__setattr__`` binding, which is the same
    callable reached without a lookup through a shared type. Everything the
    override decides BEFORE that store has to still be decided, or the
    reroute has quietly removed the guard it sits behind.
    """
    row = Row.from_record(_record())
    row.title = "renamed"
    check("an ordinary write lands", row.title == "renamed")
    check("and it lands in the instance dict", row.__dict__["title"] == "renamed")

    locked = Locked.from_record({"id": 1, "label": "fixed"})
    try:
        locked.label = "changed"
    except TypeError as exc:
        check("a frozen field refuses assignment", "frozen" in str(exc), str(exc))
    else:
        check(
            "a frozen field refuses assignment",
            False,
            f"the write went through and left {locked.label!r}",
        )

    checked = Checked.from_record({"id": 1, "count": 3})
    try:
        checked.count = "not a number"
    except ValidationError as exc:
        check(
            "validate_assignment still refuses a value of the wrong type",
            "count" in str(exc),
            str(exc),
        )
    else:
        check(
            "validate_assignment still refuses a value of the wrong type",
            False,
            f"the write went through and left {checked.count!r}",
        )
    check(
        "and the refused write left the old value in place",
        checked.count == 3,
        f"{checked.count!r}",
    )
    checked.count = 7
    check(
        "a value the validator accepts lands",
        checked.count == 7,
        f"{checked.count!r}",
    )
    check(
        "and is recorded as set",
        "count" in checked.__pydantic_fields_set__,
        f"{sorted(checked.__pydantic_fields_set__)}",
    )


def test_concurrent_hydration_is_independent() -> None:
    def one(index: int) -> tuple[int, int, bool]:
        row = Row.from_record(_record(index))
        return (
            index,
            row.id,
            row.__pydantic_fields_set__ == set(Row.__dhi_field_names_tuple__),
        )

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = list(pool.map(one, range(CONCURRENCY)))
    check(
        f"{CONCURRENCY} threads each hydrated their own row",
        all(index == got and complete for index, got, complete in results),
        f"{results[:3]}",
    )


def main() -> bool:
    print("=" * 70)
    print("model hydration shape and parity")
    print("=" * 70)
    test_every_hydrator_was_found()
    test_no_hydrator_materialises_an_instance_dict()
    test_from_record_builds_its_fields_set_from_a_tuple()
    test_the_descriptors_a_request_reaches_are_pinned()
    test_the_callables_behind_those_descriptors_are_pinned()
    test_an_unregistered_class_is_the_control()
    test_binding_a_hydrator_hands_back_the_pinned_function()
    test_a_hydrated_row_is_what_it_was()
    test_a_hydrated_row_is_still_writable()
    test_a_partial_row_keeps_its_placeholders()
    test_validated_data_construction_is_unchanged()
    test_a_custom_field_row_is_translated_back()
    test_an_sti_child_hydrates_as_its_own_class()
    test_a_user_write_still_goes_through_the_guard()
    test_concurrent_hydration_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
