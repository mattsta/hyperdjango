#!/usr/bin/env python3
"""Paired arms: a per-call closure cell against the same work without one.

Run: uv run python scripts/bench_super_cells_arms.py

Why paired, in one session
--------------------------
A scaling row measured before a change and again after it is read against the
machine's control, and the control moves with whatever else the host is doing —
between two runs of the registry sweep here the control went from 8.5x to 11.4x
at twenty-four threads and every untouched row's absolute rate doubled. A
fraction-of-control taken from two sessions cannot attribute that, so the
question "did removing the cells do anything" is asked instead by running BOTH
shapes in ONE session, alternating, against one control.

The arms
--------
``sti_cells``    a single-table queryset class built the way the metaclass used
                 to build it: the class statement runs inside a function, so
                 its methods close over the discriminator column and the row
                 type, and the base is reached through a zero-argument
                 ``super()`` — three shared cells per call.
``sti_pinned``   the shipped shape: one subclass per model carrying the column,
                 the row type, the ready-made template and the ready-made cache
                 key in its class dict, read off ``type(self)``, base named.
``save_super``   a session mixin whose ``save`` reaches its base through
                 ``super()`` — one shared cell per write.
``save_bound``   the shipped shape: the base resolved once at class creation
                 into a private slot on the composing class.

Each arm builds its own per-thread objects inside ``make_work``, so nothing is
shared between threads except what the arm is about.
"""

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from benchmarks.scaling.core import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field  # noqa: E402
from hyperdjango.query import QuerySet  # noqa: E402
from hyperdjango.signing import SignedSessionMixin, SigningKey  # noqa: E402
from hyperdjango.sqlident import qi  # noqa: E402
from hyperdjango.where import WhereNode  # noqa: E402

THREADS: tuple[int, ...] = (1, 8, 24)
SECONDS: float = 1.0
SECRET = "super-cells-arms-secret-0123456789abcdef"


# ── The single-table queryset, in both shapes ────────────────────────────────


class ArmVehicle(TimestampMixin):
    class Meta:
        table = "bench_super_cells_vehicles"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="vehicle")
    name: str = Field(default="")


class ArmCar(ArmVehicle):
    class Meta:
        sti = True
        sti_type = "car"

    doors: int = Field(default=4)


def _cell_queryset_class(sti_column: str, sti_type: str) -> type:
    """The class the metaclass used to build, verbatim.

    Declared inside a function on purpose: that is what puts the discriminator
    into closure cells, and the zero-argument ``super()`` puts the class there
    beside them.
    """

    class _CellSTIQuerySet(QuerySet):
        def _build_where_tree(self, table_alias=None, join_aliases=None):
            root = super()._build_where_tree(table_alias, join_aliases)
            root.children.append(
                WhereNode(
                    template=f"{qi(sti_column)} = {{}}",
                    bind_values=[sti_type],
                )
            )
            return root

        def _mixin_cache_key(self):
            return ("sti", sti_column, sti_type) + super()._mixin_cache_key()

        def _collect_mixin_params(self, params):
            super()._collect_mixin_params(params)
            params.append(sti_type)

    return _CellSTIQuerySet


#: Built once, as the metaclass built it once per model class.
_CELL_QUERYSET_CLASS = _cell_queryset_class("type", "car")


def make_sti_cells(_index: int) -> Callable[[int], None]:
    queryset = _CELL_QUERYSET_CLASS(ArmCar).filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_sti_pinned(_index: int) -> Callable[[int], None]:
    queryset = ArmCar.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


# ── The session write, in both shapes ────────────────────────────────────────


class _StubbedWriteBase(TimestampMixin):
    """A base whose save writes nothing: the hop is the subject, not the row."""

    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        return self


class _CellSessionMixin(_StubbedWriteBase):
    """The mixin as it was: the base reached through a zero-argument super()."""

    class Meta:
        abstract = True

    token: str | None = Field(default=None)

    async def save(self, db=None, *, update_fields=None, _using=None):
        return await super().save(db=db, update_fields=update_fields, _using=_using)


class _CellSessionRow(_CellSessionMixin, _StubbedWriteBase):
    class Meta:
        table = "bench_super_cells_session_cell"

    id: int = Field(primary_key=True, auto=True)


class _BoundSessionRow(SignedSessionMixin, _StubbedWriteBase):
    class Meta:
        table = "bench_super_cells_session_bound"

    class TokenConfig:
        keys = [SigningKey(secret=SECRET, version=1)]

    id: int = Field(primary_key=True, auto=True)


def _drive(coro) -> None:
    """Drive a coroutine that completes on its first step, with no loop."""
    try:
        coro.send(None)
    except StopIteration:
        return
    raise AssertionError("the stubbed save suspended")


def make_save_super(_index: int) -> Callable[[int], None]:
    row = _CellSessionRow(id=1 + _index)
    row.token = "".join(["b", f"ench-token-{_index}"])
    save = row.save

    def work(_i: int) -> None:
        _drive(save())

    return work


def make_save_bound(_index: int) -> Callable[[int], None]:
    row = _BoundSessionRow(id=1 + _index)
    row._loaded_from_db = True
    row.token = "".join(["b", f"ench-token-{_index}"])
    save = row.save

    def work(_i: int) -> None:
        _drive(save())

    return work


def make_plain_where_tree(_index: int) -> Callable[[int], None]:
    """The base alone: the same call on a model with no discriminator.

    What is left under the overlay, so the two single-table arms can be read
    against the floor they sit on rather than against the machine's control.
    """
    queryset = ArmVehicle.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_sti_overlay(_index: int) -> Callable[[int], None]:
    """The overlay alone: the class reads and the node the child appends."""
    queryset_class = type(ArmCar.objects)
    root = ArmVehicle.objects.filter()._build_where_tree()
    children = root.children

    def work(_i: int) -> None:
        children.append(
            WhereNode(
                template=queryset_class._sti_where_template,
                bind_values=[queryset_class._sti_type],
            )
        )
        children.clear()

    return work


ARMS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("sti_cells", make_sti_cells),
    ("sti_pinned", make_sti_pinned),
    ("plain_where_tree", make_plain_where_tree),
    ("sti_overlay", make_sti_overlay),
    ("save_super", make_save_super),
    ("save_bound", make_save_bound),
)


def _report(control: ScalingResult, results: dict[str, ScalingResult]) -> None:
    base = {point.threads: point.ops_per_sec for point in control.points}
    print(
        "control (no shared state): "
        + "  ".join(
            f"{p.threads}:{p.ops_per_sec / base[THREADS[0]]:.2f}x"
            for p in control.points
        )
    )
    for name, result in results.items():
        print(f"  {name}")
        first = result.points[0].ops_per_sec
        for point in result.points:
            share = point.ops_per_sec / base[point.threads] * 100.0
            print(
                f"    {point.threads:>3} threads  {point.ops_per_sec:>14,.0f} ops/s"
                f"  {point.ops_per_sec / first:>6.2f}x  {share:>6.1f}% of control"
            )


def main() -> int:
    # Prove the arms are the shapes they claim to be before timing them.
    cell_code = _CELL_QUERYSET_CLASS.__dict__["_build_where_tree"].__code__
    assert cell_code.co_freevars, "the cell arm must carry free variables"
    pinned_code = type(ArmCar.objects).__mro__[1].__dict__["_build_where_tree"].__code__
    assert pinned_code.co_freevars == (), "the pinned arm must carry none"
    assert "__class__" in _CellSessionMixin.__dict__["save"].__code__.co_freevars
    assert "__class__" not in SignedSessionMixin.__dict__["save"].__code__.co_freevars

    # Both shapes must answer the same thing, or the timing means nothing.
    cell_tree = _CELL_QUERYSET_CLASS(ArmCar).filter()._build_where_tree()
    pinned_tree = ArmCar.objects.filter()._build_where_tree()
    assert cell_tree.children[-1].template == pinned_tree.children[-1].template
    assert cell_tree.children[-1].bind_values == pinned_tree.children[-1].bind_values
    asyncio.run(_CellSessionRow(id=99).save())
    asyncio.run(_BoundSessionRow(id=99).save())

    control = measure_control(THREADS, SECONDS)
    results = {
        name: measure_scaling(make, THREADS, SECONDS, label=name) for name, make in ARMS
    }
    _report(control, results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
