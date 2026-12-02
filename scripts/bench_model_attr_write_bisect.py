#!/usr/bin/env python3
"""Where ``BaseModel.__setattr__``'s thread-scaling cost sits.

``benchmarks/scaling``'s ``model_attr_write`` row is one attribute stored onto
a model instance — what ``QuerySet._populate_results`` runs once per ANNOTATION
per row of every annotated result set, and ``_apply_returned_row`` once per
column a RETURNING clause reads back. The store itself goes through the pinned
``immortal.object_setattr`` and is not the question; what the override does
BEFORE the store is, and this program says which part of it owns the ceiling by
measuring the path cut into the pieces it is made of, each against the same
control:

* ``full`` — ``instance.field = value``, the registry row's subject.
* ``annotation_write`` — ``instance.not_a_field = value``, the shape
  ``_populate_results`` uses: the name misses ``model_fields`` entirely.
* ``config_read`` — ``cls.model_config``, the first shared read.
* ``config_value_frozen`` / ``config_value_validate_assignment`` — the two
  ``get_config_value`` calls, each a module-level function reaching
  ``CONFIG_DEFAULTS`` when the class declares no config of its own.
* ``fields_contains`` — ``name in cls.model_fields``, the membership test.
* ``fields_getitem`` — ``cls.model_fields[name]``, the ``FieldInfo`` read.
* ``field_frozen_read`` — ``field_info.frozen`` on the object that comes back.
* ``validators_get`` — ``cls.__dhi_validators__.get(name)``, reached only when
  the class asks for validate-on-assignment.
* ``store`` — ``object_setattr(instance, name, value)`` alone: the pinned
  store with nothing in front of it, the floor every other arm sits on.
* ``override_replay`` — a plain function doing exactly what the override does,
  called by name. Against ``full`` it separates the cost of the work from the
  cost of the ``__setattr__`` dispatch; against the sum of the arms above it
  says whether the arms account for the whole.
* ``planned_*`` — the shape the fix proposes, prototyped here before it is
  written: one read of a per-class plan whose value is pinned, one slot read
  off it, and the store. ``planned_unpinned`` is the identical shape with the
  plan left ordinary, which is the one-variable probe that says the pin is
  what does the work rather than the restructuring.

Usage:
    uv run python scripts/bench_model_attr_write_bisect.py
    uv run python scripts/bench_model_attr_write_bisect.py --threads 1,8,24

Measured peak RSS: 120 MB (one interpreter, no fixtures, no database).
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.immortal import immortal, object_setattr  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.validation.core.config import get_config_value  # noqa: E402


class WriteRow(TimestampMixin, Model):
    """A six-column model, the width of a small API resource."""

    class Meta:
        table = "bench_attr_write_rows"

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
    instance = WriteRow.from_record(_record())
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


def make_annotation_write(_index: int) -> Callable[[int], None]:
    """A name that is not a field — what an annotated result set stores."""
    instance = WriteRow.from_record(_record())
    value = own_str("an annotation value")

    def work(_i: int) -> None:
        instance.row_rank = value

    return work


def make_config_read(_index: int) -> Callable[[int], None]:
    model = WriteRow

    def work(_i: int) -> None:
        model.model_config  # noqa: B018 — reaching it IS the measurement

    return work


def make_config_value_frozen(_index: int) -> Callable[[int], None]:
    model = WriteRow

    def work(_i: int) -> None:
        get_config_value(model.model_config, "frozen", False)

    return work


def make_config_value_validate_assignment(_index: int) -> Callable[[int], None]:
    model = WriteRow

    def work(_i: int) -> None:
        get_config_value(model.model_config, "validate_assignment", False)

    return work


def make_fields_contains(_index: int) -> Callable[[int], None]:
    model = WriteRow
    name = own_str("title")

    def work(_i: int) -> None:
        name in model.model_fields  # noqa: B015 — the test IS the measurement

    return work


def make_fields_getitem(_index: int) -> Callable[[int], None]:
    model = WriteRow
    name = own_str("title")

    def work(_i: int) -> None:
        model.model_fields[name]

    return work


def make_field_frozen_read(_index: int) -> Callable[[int], None]:
    field_info = WriteRow.model_fields["title"]

    def work(_i: int) -> None:
        field_info.frozen  # noqa: B018 — reaching it IS the measurement

    return work


def make_validators_get(_index: int) -> Callable[[int], None]:
    model = WriteRow
    name = own_str("title")

    def work(_i: int) -> None:
        model.__dhi_validators__.get(name)

    return work


def make_store(_index: int) -> Callable[[int], None]:
    """The store alone: the pinned ``object.__setattr__`` and nothing else."""
    instance = WriteRow.from_record(_record())
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        object_setattr(instance, name, value)

    return work


def make_store_annotation_name(_index: int) -> Callable[[int], None]:
    """The same store under a name the class declares nothing for.

    ``object.__setattr__`` asks the TYPE for a data descriptor before it
    touches the instance, and a model declares a ``FieldInfo`` under every
    field name. Against ``store`` this arm says whether what that lookup finds
    is what the store is paying for.
    """
    instance = WriteRow.from_record(_record())
    name = own_str("row_rank")
    value = own_str("a new title")

    def work(_i: int) -> None:
        object_setattr(instance, name, value)

    return work


class _PlainRow:
    """A class declaring nothing, left ordinary, for the store's floor."""


class _PlainRowPinned:
    """The same empty class with the class and its MRO pinned."""


immortal(_PlainRowPinned)
immortal(_PlainRowPinned.__mro__)


def make_store_plain_instance(_index: int) -> Callable[[int], None]:
    """The store onto an instance of a class with an empty body."""
    instance = _PlainRow()
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        object_setattr(instance, name, value)

    return work


def make_store_plain_instance_pinned(_index: int) -> Callable[[int], None]:
    """The same store with the class and its MRO pinned — the one variable."""
    instance = _PlainRowPinned()
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        object_setattr(instance, name, value)

    return work


def make_store_inline_values(_index: int) -> Callable[[int], None]:
    """The store onto a model instance that was never given a ``__dict__``.

    ``from_record`` assigns a plain dictionary, which materialises the
    instance's mapping; a constructed instance keeps the inline values the
    type's shared keys describe. Against ``store`` this arm says which of the
    two the store is paying for.
    """
    instance = object.__new__(WriteRow)
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        object_setattr(instance, name, value)

    return work


def make_attr_store_plain(_index: int) -> Callable[[int], None]:
    """``instance.name = value`` on a class that overrides nothing.

    The interpreter's own ``STORE_ATTR``, reaching ``tp_setattro`` directly
    rather than through the ``object.__setattr__`` wrapper. Against
    ``store_plain_instance_pinned`` it says what the wrapper call costs.
    """
    instance = _PlainRowPinned()
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


class _ObjectSlotRow:
    """A class that hands ``__setattr__`` back to ``object``.

    Assigning ``object.__setattr__`` into a class body is not the same thing as
    CALLING it: the interpreter resolves the wrapper descriptor back to the
    slot function it wraps, so ``tp_setattro`` becomes ``PyObject_GenericSetAttr``
    itself and a ``STORE_ATTR`` reaches it with no Python call at all. This arm
    is the measurement that the resolution happens.
    """

    __setattr__ = object.__setattr__


def make_attr_store_object_slot(_index: int) -> Callable[[int], None]:
    instance = _ObjectSlotRow()
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


def make_dict_setitem(_index: int) -> Callable[[int], None]:
    """The instance dictionary written directly — the absolute floor."""
    instance = WriteRow.from_record(_record())
    mapping = instance.__dict__
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        mapping[name] = value

    return work


def _replay(instance: object, name: str, value: object) -> None:
    """Exactly what the override does today, as a plain function."""
    cls = type(instance)
    config = cls.model_config
    if get_config_value(config, "frozen", False):
        raise TypeError(f"{cls.__name__} is frozen")
    if name in cls.model_fields:
        field_info = cls.model_fields[name]
        if field_info.frozen:
            raise TypeError(f"Field '{name}' is frozen")
        if get_config_value(config, "validate_assignment", False):
            validator = cls.__dhi_validators__.get(name)
            if validator:
                value = validator(value)
    object_setattr(instance, name, value)


def make_override_replay(_index: int) -> Callable[[int], None]:
    instance = WriteRow.from_record(_record())
    name = own_str("title")
    value = own_str("a new title")

    def work(_i: int) -> None:
        _replay(instance, name, value)

    return work


@dataclass(frozen=True, slots=True)
class _ProtoGuard:
    """What one guarded name costs the prototype: the slow path's record."""

    frozen: bool
    validator: Callable[[Any], Any] | None


@dataclass(frozen=True, slots=True)
class _ProtoPlan:
    """The per-class record the proposed override reads, prototyped."""

    unguarded: bool
    model_frozen: bool
    class_name: str
    guards: dict[str, _ProtoGuard]


_PLAN_PINNED = immortal(
    _ProtoPlan(unguarded=True, model_frozen=False, class_name="WriteRow", guards={})
)
_PLAN_ORDINARY = _ProtoPlan(
    unguarded=True, model_frozen=False, class_name="WriteRow", guards={}
)


class _PlannedPinned:
    """A stand-in class carrying the pinned plan, with the proposed override."""

    __dhi_attr_write_plan__ = _PLAN_PINNED

    def __setattr__(self, name: str, value: object) -> None:
        plan = type(self).__dhi_attr_write_plan__
        if plan.unguarded:
            object_setattr(self, name, value)
            return
        raise AssertionError("prototype carries no guarded names")


class _PlannedOrdinary:
    """The identical shape with the plan left ordinary — the one variable."""

    __dhi_attr_write_plan__ = _PLAN_ORDINARY

    def __setattr__(self, name: str, value: object) -> None:
        plan = type(self).__dhi_attr_write_plan__
        if plan.unguarded:
            object_setattr(self, name, value)
            return
        raise AssertionError("prototype carries no guarded names")


immortal(_PlannedPinned)
immortal(_PlannedPinned.__mro__)
immortal(_PLAN_PINNED.guards)


def make_planned_pinned(_index: int) -> Callable[[int], None]:
    instance = _PlannedPinned()
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


def make_planned_unpinned(_index: int) -> Callable[[int], None]:
    instance = _PlannedOrdinary()
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("full", make_full),
    ("annotation_write", make_annotation_write),
    ("override_replay", make_override_replay),
    ("config_read", make_config_read),
    ("config_value_frozen", make_config_value_frozen),
    ("config_value_validate_assignment", make_config_value_validate_assignment),
    ("fields_contains", make_fields_contains),
    ("fields_getitem", make_fields_getitem),
    ("field_frozen_read", make_field_frozen_read),
    ("validators_get", make_validators_get),
    ("store", make_store),
    ("store_annotation_name", make_store_annotation_name),
    ("store_plain_instance", make_store_plain_instance),
    ("store_plain_instance_pinned", make_store_plain_instance_pinned),
    ("store_inline_values", make_store_inline_values),
    ("attr_store_plain", make_attr_store_plain),
    ("attr_store_object_slot", make_attr_store_object_slot),
    ("dict_setitem", make_dict_setitem),
    ("planned_pinned", make_planned_pinned),
    ("planned_unpinned", make_planned_unpinned),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated arm names; the default runs every arm",
    )
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())
    wanted = {part for part in args.only.split(",") if part.strip()}
    subjects = tuple(item for item in SUBJECTS if not wanted or item[0] in wanted)
    if wanted and not subjects:
        raise SystemExit(f"no arm matches {sorted(wanted)}")

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("BaseModel.__setattr__ — where the cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )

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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
