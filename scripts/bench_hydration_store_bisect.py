"""Which STORE a hydrated or frozen per-request object should use at width.

Two separate questions, measured in one process so the answers are comparable.

**Hydration.** ``Model.from_record`` and its two siblings build the row's
mapping first and hand the whole thing to the instance at the end. The handing
over was written as ``object_setattr(instance, "__dict__", d)`` — a CALL of the
``object.__setattr__`` wrapper descriptor. Calling that wrapper to store a
FIELD name measured 8 % of control; storing ``__dict__`` through it is a
different path inside the same wrapper (a getset data descriptor, not the
managed dict), and whether it pays the same is what ``hydrate_*`` answers
against ``instance.__dict__ = d``, which the interpreter performs with no
Python frame when the class hands ``__setattr__`` back to ``object``.

**Frozen per-request records.** ``@dataclass(frozen=True)`` refuses assignment,
so every one of those constructors was written out to call the same wrapper
once per field. The alternatives a frozen class actually has are: keep the
wrapper call; drop ``frozen`` and let the interpreter store into slots; or keep
``frozen`` without ``slots`` and store into the instance dictionary directly,
which the frozen ``__setattr__`` never sees. ``frozen_*`` prices all three over
five fields, the width of a dispatch plan or a span context.

What it measured (2026-09-22, loaded host, control 1:1.00x 8:4.33x 24:12.10x)

Hydration, ops/s at 1 and 24 threads: ``hydrate_dict_only`` 1.86 M / 3.83 M,
``hydrate_wrapper`` 1.70 M / 3.12 M, ``hydrate_interpreter`` 2.41 M / 3.05 M.
The interpreter's store is 42 % faster on one thread; at width the row copy in
front of it is the binding constraint and the two meet. That is why
``model_from_record`` read at the control with the wrapper call still in it.

Frozen records, five fields, ops/s at 1 and 24 threads:
``frozen_slots_wrapper`` 0.87 M / 16.6 M, ``frozen_slots_unfrozen``
3.22 M / 37.9 M, ``frozen_dict_wrapper`` 0.67 M / 14.0 M,
``frozen_dict_direct`` 1.41 M / 5.01 M, ``frozen_dict_bulk`` 1.44 M / 4.73 M.

Two things follow, and the second is the reason the frozen constructors in this
repository were left alone. First, the wrapper call onto a SLOTTED instance
does parallelise — 19.1x across twenty-four threads against the control's
12.1x — so the 8 %-of-control figure the attribute-write audit recorded belongs
to the managed-dict store on ``BaseModel``, not to wrapper calls in general.
What it costs is absolute: 2.3x at width, 3.7x on one thread, against the same
five fields stored by assignment. Second, a frozen class has no way to collect
that: ``@dataclass(frozen=True)`` refuses a ``__setattr__`` in the class body,
a slotted instance has no dictionary to store into, and dropping ``slots`` so
that the constructor can fill ``self.__dict__`` directly costs MORE at width
than the wrapper does (5.0 M/s against 16.6 M/s) because the fresh instance's
dictionary has to be materialised first. The only shape that wins drops
``frozen``, which is a semantic change and not a free one.

Usage:
    uv run python scripts/bench_hydration_store_bisect.py
    uv run python scripts/bench_hydration_store_bisect.py --threads 1,8,24
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import measure_control, measure_scaling  # noqa: E402

from hyperdjango.immortal import object_setattr  # noqa: E402


class PlainRow:
    """A hydration target whose ``__setattr__`` is ``object``'s own.

    That is what every unguarded model class carries: the assignment route is
    installed at class creation, so ``instance.__dict__ = d`` reaches
    ``PyObject_GenericSetAttr`` with no Python frame in between.
    """

    __setattr__ = object.__setattr__


@dataclass(frozen=True, slots=True, init=False)
class FrozenSlotsWrapper:
    """Five fields stored by calling the pinned wrapper — today's shape."""

    a: int
    b: str
    c: bool
    d: float
    e: object

    def __init__(self, a: int, b: str, c: bool, d: float, e: object) -> None:
        object_setattr(self, "a", a)
        object_setattr(self, "b", b)
        object_setattr(self, "c", c)
        object_setattr(self, "d", d)
        object_setattr(self, "e", e)


@dataclass(slots=True, init=False)
class UnfrozenSlots:
    """The same five fields with ``frozen`` dropped: the interpreter stores."""

    a: int
    b: str
    c: bool
    d: float
    e: object

    def __init__(self, a: int, b: str, c: bool, d: float, e: object) -> None:
        self.a = a
        self.b = b
        self.c = c
        self.d = d
        self.e = e


@dataclass(frozen=True, init=False)
class FrozenDictWrapper:
    """Frozen, no slots, stored by calling the wrapper."""

    a: int
    b: str
    c: bool
    d: float
    e: object

    def __init__(self, a: int, b: str, c: bool, d: float, e: object) -> None:
        object_setattr(self, "a", a)
        object_setattr(self, "b", b)
        object_setattr(self, "c", c)
        object_setattr(self, "d", d)
        object_setattr(self, "e", e)


@dataclass(frozen=True, init=False)
class FrozenDictDirect:
    """Frozen, no slots, stored into the instance dictionary directly.

    The frozen ``__setattr__`` is never reached, so the refusal a user's
    assignment gets is unchanged; the constructor's own stores are ordinary
    dictionary stores the interpreter performs.
    """

    a: int
    b: str
    c: bool
    d: float
    e: object

    def __init__(self, a: int, b: str, c: bool, d: float, e: object) -> None:
        own = self.__dict__
        own["a"] = a
        own["b"] = b
        own["c"] = c
        own["d"] = d
        own["e"] = e


@dataclass(frozen=True, init=False)
class FrozenDictBulk:
    """Frozen, no slots, one mapping built then handed over in one store."""

    a: int
    b: str
    c: bool
    d: float
    e: object

    def __init__(self, a: int, b: str, c: bool, d: float, e: object) -> None:
        self.__dict__.update((("a", a), ("b", b), ("c", c), ("d", d), ("e", e)))


def make_hydrate_wrapper(index: int) -> Callable[[int], None]:
    """``object_setattr(instance, "__dict__", d)`` — what the ORM does now."""
    row = {"id": index, "title": f"row-{index}", "score": index, "flag": True}
    cls = PlainRow
    new = object.__new__
    store = object_setattr

    def work(_i: int) -> None:
        instance = new(cls)
        store(instance, "__dict__", dict(row))

    return work


def make_hydrate_interpreter(index: int) -> Callable[[int], None]:
    """``instance.__dict__ = d`` on the same class."""
    row = {"id": index, "title": f"row-{index}", "score": index, "flag": True}
    cls = PlainRow
    new = object.__new__

    def work(_i: int) -> None:
        instance = new(cls)
        instance.__dict__ = dict(row)

    return work


def make_dict_only(index: int) -> Callable[[int], None]:
    """The row copy and the instance, with no store at all: the floor."""
    row = {"id": index, "title": f"row-{index}", "score": index, "flag": True}
    cls = PlainRow
    new = object.__new__

    def work(_i: int) -> None:
        new(cls)
        dict(row)

    return work


def _frozen_maker(cls) -> Callable[[int], Callable[[int], None]]:
    def make(index: int) -> Callable[[int], None]:
        a = index
        b = f"value-{index}"
        d = float(index)
        e = [index]
        built = cls

        def work(_i: int) -> None:
            built(a, b, True, d, e)

        return work

    return make


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("hydrate_dict_only", make_dict_only),
    ("hydrate_wrapper", make_hydrate_wrapper),
    ("hydrate_interpreter", make_hydrate_interpreter),
    ("frozen_slots_wrapper", _frozen_maker(FrozenSlotsWrapper)),
    ("frozen_slots_unfrozen", _frozen_maker(UnfrozenSlots)),
    ("frozen_dict_wrapper", _frozen_maker(FrozenDictWrapper)),
    ("frozen_dict_direct", _frozen_maker(FrozenDictDirect)),
    ("frozen_dict_bulk", _frozen_maker(FrozenDictBulk)),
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
    print("Hydration and frozen-record stores")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    for name, make in SUBJECTS:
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
