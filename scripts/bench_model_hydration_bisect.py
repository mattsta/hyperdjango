#!/usr/bin/env python3
"""Where ``Model.from_record``'s remaining thread-scaling cost sits.

``benchmarks/scaling``'s ``model_from_record`` row is one hydrated instance —
what every row of every result set costs before an application sees it. When
that row sits short of the machine's own control, this program says WHICH part
of the hydration is holding it there, by measuring the path cut into the pieces
it is made of, each against the same control:

* ``full`` — ``from_record`` itself, the registry row's subject.
* ``object_new`` — ``object.__new__(cls)``, the instance and nothing in it.
* ``dict_copy_row`` — ``dict(record)``, the one C-level copy of the row.
* ``dict_assign`` — building the instance and giving it a mapping, which is
  the shape the hydration uses instead of materialising ``__dict__`` and
  filling that. ``dict_materialize`` is the shape it used to use.
* ``fields_set_from_tuple`` — ``set(cls.__dhi_field_names_tuple__)``, the
  per-row ``__pydantic_fields_set__``; ``fields_set_from_frozenset`` is the
  same set built the way it used to be, off the shared frozenset.
* ``class_flag_read`` — the one class attribute the method branches on.
* ``meta_custom_columns`` — ``cls._meta.custom_field_columns``, the gate every
  row passes through on its way out.
* ``enum_items_read`` — the coercion table, read per row.

Usage:
    uv run python scripts/bench_model_hydration_bisect.py
    uv run python scripts/bench_model_hydration_bisect.py --threads 1,8,24

Measured peak RSS: 120 MB (one interpreter, no fixtures, no database).
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.native import _immortalize  # noqa: E402


class HydrationRow(TimestampMixin, Model):
    """A six-column model, the width of a small API resource."""

    class Meta:
        table = "bench_hydration_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


def _record() -> dict[str, object]:
    """One row, built out of this thread's own strings."""
    return {
        "id": 7,
        "title": own_str("row-7"),
        "body": own_str("a body long enough to be a real column value"),
        "score": 3,
        "ratio": 0.5,
        "flag": True,
    }


def make_full(_index: int) -> Callable[[int], None]:
    record = _record()
    model = HydrationRow

    def work(_i: int) -> None:
        model.from_record(dict(record))

    return work


def make_object_new(_index: int) -> Callable[[int], None]:
    model = HydrationRow
    new = object.__new__

    def work(_i: int) -> None:
        new(model)

    return work


def make_classmethod_bind(_index: int) -> Callable[[int], None]:
    """``cls.from_record`` — reaching the classmethod, without calling it.

    ``pin_class`` deliberately leaves functions and the descriptors that wrap
    them ordinary, on the grounds that a module-level function is
    deferred-refcounted and not the residue. A CLASSMETHOD is reached through
    a descriptor object that is not, and every hydrated row reaches one. This
    row is the measurement that says whether that matters.
    """
    model = HydrationRow

    def work(_i: int) -> None:
        model.from_record  # noqa: B018 — reaching it IS the measurement

    return work


def make_dict_copy_row(_index: int) -> Callable[[int], None]:
    record = _record()

    def work(_i: int) -> None:
        dict(record)

    return work


def make_dict_assign(_index: int) -> Callable[[int], None]:
    """Build the mapping, then give it to a fresh instance."""
    record = _record()
    model = HydrationRow
    new = object.__new__

    def work(_i: int) -> None:
        instance = new(model)
        instance.__dict__ = dict(record)

    return work


def make_dict_assign_object_setattr(_index: int) -> Callable[[int], None]:
    """The same assignment through ``object.__setattr__``.

    ``BaseModel`` overrides ``__setattr__`` to honour frozen fields and
    validate-on-assignment, and that override reads ``model_config`` and
    ``model_fields`` — two shared dicts — before it stores anything. A
    hydration is not an assignment a user made, so it goes around the
    override; this row against ``dict_assign`` is what that is worth.
    """
    record = _record()
    model = HydrationRow
    new = object.__new__
    store = object.__setattr__

    def work(_i: int) -> None:
        store(new(model), "__dict__", dict(record))

    return work


def make_dict_materialize(_index: int) -> Callable[[int], None]:
    """Ask a fresh instance for its ``__dict__`` and fill that instead.

    The shape the hydration used to have. A materialised managed dictionary
    takes a reference on the shared keys object the CLASS owns, which is one
    word every thread holding an instance of the model shares.
    """
    record = _record()
    model = HydrationRow
    new = object.__new__

    def work(_i: int) -> None:
        instance = new(model)
        instance.__dict__.update(record)

    return work


def make_fields_set_from_tuple(_index: int) -> Callable[[int], None]:
    model = HydrationRow

    def work(_i: int) -> None:
        set(model.__dhi_field_names_tuple__)

    return work


def make_fields_set_from_frozenset(_index: int) -> Callable[[int], None]:
    """The same set built off the shared frozenset — what it used to read."""
    model = HydrationRow

    def work(_i: int) -> None:
        set(model.__dhi_field_names_set__)

    return work


def make_class_flag_read(_index: int) -> Callable[[int], None]:
    model = HydrationRow

    def work(_i: int) -> None:
        model.__dhi_from_record_fast__

    return work


def make_meta_custom_columns(_index: int) -> Callable[[int], None]:
    model = HydrationRow

    def work(_i: int) -> None:
        model._meta.custom_field_columns

    return work


def make_enum_items_read(_index: int) -> Callable[[int], None]:
    model = HydrationRow

    def work(_i: int) -> None:
        model.__dhi_enum_coercer_items__

    return work


def make_hoisted_call(_index: int) -> Callable[[int], None]:
    """The call with the bound method hoisted, the way a result set does it.

    ``QuerySet._populate_results`` reaches ``from_record`` once and calls it
    per row. Against ``full``, which reaches it per call the way
    ``Model.from_record(row)`` in application code does, this row separates
    what the BIND costs from what the hydration costs.
    """
    record = _record()
    hydrate = HydrationRow.from_record

    def work(_i: int) -> None:
        hydrate(dict(record))

    return work


def make_setattr_field_write(_index: int) -> Callable[[int], None]:
    """``instance.field = value`` — the route a USER write takes.

    ``from_record`` goes around ``BaseModel.__setattr__`` because a hydration
    is not an assignment anybody made, but plenty of per-request writes do go
    through it: ``_apply_returned_row`` stores every column a RETURNING clause
    read back, and middleware assigns onto model instances. The override reads
    the class's config and field tables and then stores through
    ``object.__setattr__`` — reached by name, through the class, on every
    call.
    """
    instance = HydrationRow.from_record(_record())
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


def make_setattr_annotation_write(_index: int) -> Callable[[int], None]:
    """``setattr(instance, alias, value)`` for a name that is not a field.

    What ``QuerySet._populate_results`` does once per ANNOTATION per row of
    every annotated result set. The name misses ``model_fields``, so the whole
    cost is the config read and the store.
    """
    instance = HydrationRow.from_record(_record())
    value = own_str("an annotation value")

    def work(_i: int) -> None:
        instance.row_rank = value

    return work


def _pin_descriptor_targets() -> None:
    """Pin the callables the descriptors on ``Model`` wrap.

    ``pin_descriptors`` pins the ``classmethod`` object itself, which is what
    an attribute lookup finds. Binding it goes one step further: it builds a
    bound method that STORES the wrapped function, and a store is a real
    reference on an object every thread shares. The arms after this one say
    whether that store is what ``classmethod_bind`` is paying for.

    Irreversible — an immortal object is never freed — so every arm measured
    without it runs first.
    """
    for klass in HydrationRow.__mro__:
        for value in klass.__dict__.values():
            if isinstance(value, (classmethod, staticmethod)):
                _immortalize(value.__func__)


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("full", make_full),
    ("hoisted_call", make_hoisted_call),
    ("object_new", make_object_new),
    ("classmethod_bind", make_classmethod_bind),
    ("dict_copy_row", make_dict_copy_row),
    ("dict_assign", make_dict_assign),
    ("dict_assign_object_setattr", make_dict_assign_object_setattr),
    ("dict_materialize", make_dict_materialize),
    ("fields_set_from_tuple", make_fields_set_from_tuple),
    ("fields_set_from_frozenset", make_fields_set_from_frozenset),
    ("class_flag_read", make_class_flag_read),
    ("meta_custom_columns", make_meta_custom_columns),
    ("enum_items_read", make_enum_items_read),
    ("setattr_field_write", make_setattr_field_write),
    ("setattr_annotation_write", make_setattr_annotation_write),
)

#: Measured after :func:`_pin_descriptor_targets`, which cannot be undone.
PINNED_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("classmethod_bind_func_pinned", make_classmethod_bind),
    ("full_func_pinned", make_full),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("Model.from_record — where the remaining cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )

    def report(subjects) -> None:
        for name, make in subjects:
            result = measure_scaling(make, threads=threads, seconds=args.seconds)
            print(f"\n{name}")
            for point in result.points:
                speedup = result.speedup_at(point.threads)
                fraction = speedup / control[point.threads]
                print(
                    f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} "
                    f"ops/s  {speedup:>6.2f}x  {fraction:>6.0%} of control"
                )

    report(SUBJECTS)
    print("\n--- with the wrapped callables pinned (irreversible) ---")
    _pin_descriptor_targets()
    report(PINNED_SUBJECTS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
