#!/usr/bin/env python3
"""
What does routing model_dump_json through the native writer actually buy?

Three shapes, because the answer depends on how much of the cost is the
intermediate dict the writer skips: a flat scalar model, one carrying
datetimes and enums (values the Python path converts twice — once into the
dict, once into JSON text), and one with a nested model.

Each is timed against the Python path driven directly, so the comparison is
between the two renderings of the same document rather than between a method
call and a hand-written loop.

Usage:
    uv run python scripts/bench_model_dump_json.py
"""

import datetime
import enum
import json
import statistics
import time
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import dump_model_to_json

from hyperdjango.validation.core import BaseModel

ITERATIONS = 50_000
ROUNDS = 5


class Tier(enum.StrEnum):
    FREE = "free"
    PRO = "pro"


class Flat(BaseModel):
    name: str
    count: int
    ratio: float
    active: bool


class Rich(BaseModel):
    name: str
    created: datetime.datetime
    tier: Tier
    score: float


class Leaf(BaseModel):
    name: str
    count: int


class Branch(BaseModel):
    label: str
    leaf: Leaf


@dataclass(frozen=True, slots=True)
class Timing:
    """One shape's measured cost on both paths, in nanoseconds per call."""

    label: str
    native_ns: float
    python_ns: float

    @property
    def speedup(self) -> float:
        return self.python_ns / self.native_ns


def _best_ns(fn, iterations: int, rounds: int) -> float:
    """Median of `rounds` timed runs, in nanoseconds per call.

    Median rather than minimum: a minimum reports the luckiest scheduling this
    machine ever gave the loop, which is not what a caller gets.
    """
    samples: list[float] = []
    for _ in range(rounds):
        start = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        samples.append((time.perf_counter_ns() - start) / iterations)
    return statistics.median(samples)


def measure(label: str, inst: BaseModel) -> Timing:
    cls = type(inst)
    compiled = cls.__dhi_compiled_specs__

    def native() -> None:
        dump_model_to_json(inst, compiled)

    def python() -> None:
        json.dumps(
            inst.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
        )

    return Timing(
        label=label,
        native_ns=_best_ns(native, ITERATIONS, ROUNDS),
        python_ns=_best_ns(python, ITERATIONS, ROUNDS),
    )


def main() -> None:
    cases = [
        ("flat scalars", Flat(name="widget", count=42, ratio=0.5, active=True)),
        (
            "datetime + enum",
            Rich(
                name="widget",
                created=datetime.datetime(2026, 3, 23, 14, 30, 45, tzinfo=datetime.UTC),
                tier=Tier.PRO,
                score=9.75,
            ),
        ),
        ("nested model", Branch(label="outer", leaf=Leaf(name="in", count=2))),
    ]
    print(f"\nmodel_dump_json: {ITERATIONS:,} iterations x {ROUNDS} rounds (median)\n")
    print(f"  {'shape':<20} {'native':>12} {'python':>12} {'speedup':>9}")
    for label, inst in cases:
        t = measure(label, inst)
        print(
            f"  {t.label:<20} {t.native_ns:>9.0f} ns {t.python_ns:>9.0f} ns "
            f"{t.speedup:>8.2f}x"
        )
    print()


if __name__ == "__main__":
    main()
