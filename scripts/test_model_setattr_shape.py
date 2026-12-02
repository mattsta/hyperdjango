#!/usr/bin/env python3
"""A model that guards nothing does not go through a guard to store a value.

# hyper-test: unit

Run: uv run hyper-test model_setattr_shape

What was wrong
--------------
``BaseModel.__setattr__`` is not a rare path. ``QuerySet._populate_results``
stores one attribute through it per ANNOTATION per row of every annotated
result set, and ``_apply_returned_row`` one per column an ``UPDATE ...
RETURNING`` reads back. It ran at 1.24 M writes/s across twenty-four threads
against a no-shared-state control of 5.67x — six per cent of this machine, and
slower at twenty-four threads than at eight.

Two things were wrong and only the second one was where it looked.

The visible one: the override re-derived per write what the class statement had
already settled. It read ``cls.model_config``, called ``get_config_value``
twice, tested the name against ``cls.model_fields``, indexed that dict, and
read ``frozen`` off the ``FieldInfo`` that came back — six reads of tables
every thread in the process shares, to answer a question that cannot change
after the class is compiled.

The one the bisect found: the store at the end. ``object.__setattr__`` is a
wrapper descriptor, and CALLING one does not parallelise —
``scripts/bench_model_attr_write_bisect.py`` measures the identical store four
ways at twenty-four threads: written as ``instance.field = value`` on a class
that overrides nothing, 127 M/s at 5.1x; on a class that hands ``__setattr__``
back to ``object``, 125 M/s at 6.5x; called as ``object.__setattr__(instance,
name, value)``, 4.4–11 M/s at 0.5–4.0x. The class, its MRO, the config table,
the field table and the ``FieldInfo`` under the name being written are all
pinned, and none of it moves the called shape. Writing the instance's mapping
directly runs at 124 M/s, so it is not the store — it is the call.

What this proves
----------------
The shape. ``__setattr__`` and ``__delattr__`` read one pinned per-class record
and nothing else: no ``model_config``, no ``model_fields``, no
``__dhi_validators__``, no ``get_config_value``. And a class that guards
nothing does not reach them at all — its own class dictionary holds
``object.__setattr__``, which the interpreter resolves back to the slot
function it wraps, so a plain assignment reaches ``PyObject_GenericSetAttr``
with no Python frame in between. A class that DOES guard something keeps the
override.

The pins, for a model and for a plain schema alike: the plan, the guard table,
``model_config``, ``model_fields`` and every ``FieldInfo`` in it, the compiled
validators, the class and its MRO.

And the answers, because none of this may change one: a valid write stores, an
invalid one under ``validate_assignment`` raises and leaves the old value, a
frozen model refuses assignment and deletion, a frozen field refuses
assignment while its neighbours accept it, a name that is not a field is stored
without ceremony, ``__pydantic_fields_set__`` still records what was assigned,
and a user's own ``__setattr__`` is never displaced. Twenty-four threads
writing to their own instances stay independent. A subclass declared long after
import gets its tables and its route when its class statement runs, and so does
a class whose fields only resolve at ``model_rebuild``.

Reverting the route installation fails the route checks by name; restoring the
config and field reads to the override fails the shape checks.

Measured peak RSS: 62 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.config import ConfigDict
from hyperdjango.validation.core.model import BaseModel
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

#: How many threads write at once. The platform serves on this many.
CONCURRENCY: int = 24

#: Writes each thread makes in the concurrency check. Small on purpose: the
#: check is about independence, not throughput, and the file states its memory.
WRITES_PER_THREAD: int = 500

MODEL_SOURCE = (
    Path(__file__).resolve().parent.parent
    / "hyperdjango"
    / "validation"
    / "core"
    / "model.py"
)

#: Names the override is not allowed to read per write any more. Each one was a
#: table shared by every thread in the process.
FORBIDDEN_READS: tuple[str, ...] = (
    "model_config",
    "model_fields",
    "__dhi_validators__",
)


class PlainRow(TimestampMixin, Model):
    """An ORM model that guards nothing — the overwhelming common case."""

    class Meta:
        table = "setattr_shape_plain_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    score: int = Field(default=0)


class FrozenFieldRow(TimestampMixin, Model):
    """A model with one frozen field and one ordinary one."""

    class Meta:
        table = "setattr_shape_frozen_field_rows"

    id: int = Field(primary_key=True)
    slug: str = Field(max_length=40, frozen=True)
    title: str = Field(max_length=80, default="")


class PlainSchema(BaseModel):
    """A plain schema — no ORM, no table, the other half of "every class"."""

    name: str
    count: int = 0


class FrozenSchema(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str


class ValidatedSchema(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    name: str
    count: int = 0


class OwnWriterSchema(BaseModel):
    """A schema whose author wrote the writer. It is never displaced."""

    name: str

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, "writes_seen", 1 + self.__dict__.get("writes_seen", 0))
        object.__setattr__(self, name, value)


def _function_body(name: str) -> ast.FunctionDef:
    """The source of one method of ``BaseModel``, as a syntax tree."""
    tree = ast.parse(MODEL_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "BaseModel":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == name:
                    return item
    raise AssertionError(f"BaseModel.{name} not found in {MODEL_SOURCE}")


def test_the_guard_reads_one_record_and_nothing_else() -> None:
    """Neither writer may reach a shared class table per call."""
    for method in ("__setattr__", "__delattr__"):
        body = _function_body(method)
        attrs = {
            node.attr for node in ast.walk(body) if isinstance(node, ast.Attribute)
        }
        for forbidden in FORBIDDEN_READS:
            check(
                f"{method} does not read {forbidden}",
                forbidden not in attrs,
                f"reads {sorted(attrs)}",
            )
        calls = {
            node.func.id
            for node in ast.walk(body)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        check(
            f"{method} does not call get_config_value",
            "get_config_value" not in calls,
            f"calls {sorted(calls)}",
        )
        check(
            f"{method} reads the per-class plan",
            "__dhi_attr_write_plan__" in attrs,
            f"reads {sorted(attrs)}",
        )


def test_a_class_that_guards_nothing_has_no_override() -> None:
    """The route is the fix: an unguarded class hands writing back to object."""
    for cls in (PlainRow, PlainSchema):
        check(
            f"{cls.__name__} stores through object.__setattr__",
            cls.__dict__.get("__setattr__") is object.__setattr__,
            f"{cls.__dict__.get('__setattr__')!r}",
        )
        check(
            f"{cls.__name__} deletes through object.__delattr__",
            cls.__dict__.get("__delattr__") is object.__delattr__,
            f"{cls.__dict__.get('__delattr__')!r}",
        )
        check(
            f"{cls.__name__} reports itself unguarded",
            cls.__dhi_attr_write_plan__.unguarded,
            "plan says guarded",
        )


def test_a_class_that_guards_something_keeps_the_override() -> None:
    guarded = (FrozenFieldRow, FrozenSchema, ValidatedSchema)
    for cls in guarded:
        writer = cls.__dict__.get("__setattr__")
        check(
            f"{cls.__name__} keeps the guarding writer",
            writer is BaseModel.__setattr__,
            f"{writer!r}",
        )
        check(
            f"{cls.__name__} reports itself guarded",
            not cls.__dhi_attr_write_plan__.unguarded,
            "plan says unguarded",
        )
    check(
        "a frozen model also keeps the guarding deleter",
        FrozenSchema.__dict__.get("__delattr__") is BaseModel.__delattr__,
        f"{FrozenSchema.__dict__.get('__delattr__')!r}",
    )
    check(
        "a model frozen only in one FIELD still deletes through object",
        FrozenFieldRow.__dict__.get("__delattr__") is object.__delattr__,
        f"{FrozenFieldRow.__dict__.get('__delattr__')!r}",
    )


def test_a_hand_written_writer_is_never_displaced() -> None:
    check(
        "a user's __setattr__ stays on the class",
        OwnWriterSchema.__dict__["__setattr__"].__qualname__.startswith(
            "OwnWriterSchema"
        ),
        f"{OwnWriterSchema.__dict__['__setattr__']!r}",
    )
    instance = OwnWriterSchema(name="a")
    instance.name = "b"
    instance.name = "c"
    check("a user's __setattr__ still runs", instance.name == "c", instance.name)
    check(
        "a user's __setattr__ saw every write",
        instance.__dict__["writes_seen"] == 2,
        instance.__dict__.get("writes_seen"),
    )


def test_the_per_class_tables_are_pinned() -> None:
    """A model and a plain schema alike: every table a write could reach."""
    for cls in (PlainRow, PlainSchema, ValidatedSchema, FrozenFieldRow):
        name = cls.__name__
        plan = cls.__dhi_attr_write_plan__
        check(f"{name}: the plan is immortal", is_immortal(plan), repr(plan))
        check(
            f"{name}: the guard table is immortal",
            is_immortal(plan.guards),
            repr(plan.guards),
        )
        for field_name, guard in plan.guards.items():
            check(
                f"{name}: the guard for {field_name} is immortal",
                is_immortal(guard),
                repr(guard),
            )
            check(
                f"{name}: the guard key {field_name} is immortal",
                is_immortal(field_name),
                field_name,
            )
        check(
            f"{name}: model_fields is immortal",
            is_immortal(cls.model_fields),
            repr(cls.model_fields),
        )
        for field_name, info in cls.model_fields.items():
            check(
                f"{name}: the FieldInfo for {field_name} is immortal",
                is_immortal(info),
                repr(info),
            )
        check(
            f"{name}: the compiled validators are immortal",
            is_immortal(cls.__dhi_validators__),
            repr(cls.__dhi_validators__),
        )
        check(f"{name}: the class is immortal", is_immortal(cls), name)
        check(f"{name}: the MRO is immortal", is_immortal(cls.__mro__), name)
        if cls.model_config is not None:
            check(
                f"{name}: model_config is immortal",
                is_immortal(cls.model_config),
                repr(cls.model_config),
            )


def test_a_class_declared_after_import_gets_its_tables() -> None:
    """The metaclass decides at the class statement, not at first write."""

    class LateSchema(BaseModel):
        name: str
        count: int = 0

    class LateGuarded(BaseModel):
        model_config = ConfigDict(validate_assignment=True)

        name: str

    check(
        "a late unguarded class routes to object",
        LateSchema.__dict__.get("__setattr__") is object.__setattr__,
        f"{LateSchema.__dict__.get('__setattr__')!r}",
    )
    check(
        "a late unguarded class has a pinned plan",
        is_immortal(LateSchema.__dhi_attr_write_plan__),
        "not pinned",
    )
    check(
        "a late unguarded class has pinned field tables",
        is_immortal(LateSchema.model_fields)
        and all(is_immortal(i) for i in LateSchema.model_fields.values()),
        "not pinned",
    )
    check(
        "a late guarded class keeps the override",
        LateGuarded.__dict__.get("__setattr__") is BaseModel.__setattr__,
        f"{LateGuarded.__dict__.get('__setattr__')!r}",
    )
    late = LateSchema(name="x")
    late.count = 9
    check("a late class still stores", late.count == 9, late.count)


def test_a_rebuilt_class_gets_its_route_again() -> None:
    """``model_rebuild`` recompiles the tables, so it re-decides the route."""

    class Deferred(BaseModel):
        model_config = ConfigDict(validate_assignment=True)

        name: str

    check(
        "before the rebuild the class is guarded",
        Deferred.__dict__.get("__setattr__") is BaseModel.__setattr__,
        f"{Deferred.__dict__.get('__setattr__')!r}",
    )
    Deferred.model_config = ConfigDict()
    Deferred.model_rebuild(force=True)
    check(
        "after a rebuild that drops the guard the route is object's",
        Deferred.__dict__.get("__setattr__") is object.__setattr__,
        f"{Deferred.__dict__.get('__setattr__')!r}",
    )
    instance = Deferred(name="a")
    instance.name = "b"
    check("a rebuilt class still stores", instance.name == "b", instance.name)


def test_an_ordinary_write_stores_what_it_was_given() -> None:
    row = PlainRow(id=1, title="first")
    row.title = "second"
    row.score = 7
    check("an ordinary field write stores", row.title == "second", row.title)
    check("a second ordinary field write stores", row.score == 7, row.score)
    # What _populate_results does once per annotation per row.
    row.row_rank = 3
    check("a name that is not a field stores", row.row_rank == 3, row.row_rank)


def test_a_frozen_model_refuses_assignment_and_deletion() -> None:
    frozen = FrozenSchema(name="a")
    raised = ""
    try:
        frozen.name = "b"
    except TypeError as exc:
        raised = str(exc)
    check("a frozen model refuses assignment", "frozen" in raised, raised or "accepted")
    check("a frozen model names itself", "FrozenSchema" in raised, raised)
    check("a frozen model kept its value", frozen.name == "a", frozen.name)

    raised = ""
    try:
        del frozen.name
    except TypeError as exc:
        raised = str(exc)
    check("a frozen model refuses deletion", "frozen" in raised, raised or "accepted")


def test_a_frozen_field_refuses_only_itself() -> None:
    row = FrozenFieldRow(id=1, slug="s", title="t")
    raised = ""
    try:
        row.slug = "other"
    except TypeError as exc:
        raised = str(exc)
    check("a frozen field refuses assignment", "frozen" in raised, raised or "accepted")
    check("a frozen field names itself", "slug" in raised, raised)
    check("a frozen field kept its value", row.slug == "s", row.slug)
    row.title = "changed"
    check("a neighbouring field still accepts", row.title == "changed", row.title)
    del row.title
    check(
        "a model frozen only in a field still deletes",
        "title" not in row.__dict__,
        sorted(row.__dict__),
    )


def test_validate_assignment_still_validates_and_records() -> None:
    validated = ValidatedSchema(name="a")
    validated.count = 5
    check("a valid assignment stores", validated.count == 5, validated.count)
    check(
        "a valid assignment is recorded in fields_set",
        "count" in validated.__pydantic_fields_set__,
        sorted(validated.__pydantic_fields_set__),
    )
    raised = ""
    try:
        validated.count = "not a number"
    except (ValidationError, ValidationErrors) as exc:
        raised = str(exc)
    check(
        "an invalid assignment is refused",
        raised != "",
        "accepted",
    )
    check(
        "an invalid assignment left the old value",
        validated.count == 5,
        validated.count,
    )
    # A name outside the field table is stored without validation, exactly as
    # it was before: validate_assignment is about FIELDS.
    validated.annotation = "free"
    check(
        "a non-field name is stored under validate_assignment",
        validated.annotation == "free",
        validated.annotation,
    )


def test_hydration_is_unchanged() -> None:
    """``from_record`` writes the mapping, which no route may have altered."""
    row = PlainRow.from_record(
        {
            "id": 4,
            "title": "hydrated",
            "score": 2,
            "created_at": None,
            "updated_at": None,
        }
    )
    check("a hydrated row carries its columns", row.title == "hydrated", row.title)
    check("a hydrated row is loaded from the db", row._loaded_from_db, "not marked")
    row.title = "written after"
    check(
        "a hydrated row is still writable",
        row.title == "written after",
        row.title,
    )


def test_concurrent_writers_stay_independent() -> None:
    """Twenty-four threads, each on its own instances, guarded and not."""

    def run(index: int) -> tuple[int, int]:
        plain = PlainRow(id=index, title="t")
        validated = ValidatedSchema(name=f"n{index}")
        for step in range(WRITES_PER_THREAD):
            plain.score = index * 1000 + step
            validated.count = index * 1000 + step
        return plain.score, validated.count

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = list(pool.map(run, range(CONCURRENCY)))

    expected = [
        (index * 1000 + WRITES_PER_THREAD - 1, index * 1000 + WRITES_PER_THREAD - 1)
        for index in range(CONCURRENCY)
    ]
    check(
        f"{CONCURRENCY} threads each kept their own last value",
        results == expected,
        f"{results[:3]} …",
    )


def main() -> bool:
    print("=" * 70)
    print("model attribute-write shape and parity")
    print("=" * 70)
    test_the_guard_reads_one_record_and_nothing_else()
    test_a_class_that_guards_nothing_has_no_override()
    test_a_class_that_guards_something_keeps_the_override()
    test_a_hand_written_writer_is_never_displaced()
    test_the_per_class_tables_are_pinned()
    test_a_class_declared_after_import_gets_its_tables()
    test_a_rebuilt_class_gets_its_route_again()
    test_an_ordinary_write_stores_what_it_was_given()
    test_a_frozen_model_refuses_assignment_and_deletion()
    test_a_frozen_field_refuses_only_itself()
    test_validate_assignment_still_validates_and_records()
    test_hydration_is_unchanged()
    test_concurrent_writers_stay_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
