#!/usr/bin/env python3
"""
How much does bulk_create_validated's construction step actually cost?

`bulk_create_validated` claimed "5-10x" while validating every row twice: once
in the SIMD batch validator and again inside `Model.__init__`. This benchmark
measures the construction step alone — no database — so the multiple reported
in the docstring is a number someone can reproduce rather than a slogan.

Four shapes over the SAME list of dicts:

    init_loop        [Model(**d) for d in data]              (no batch pass)
    batch_then_init  validate_model_batch + Model(**d)       (the old shape)
    batch_then_fast  validate_model_batch + from_validated_data (the new shape)
    batch_only       validate_model_batch alone              (the floor)

The model shape is stated explicitly because it decides the answer: which
fields are native-eligible determines how much `__init__` costs, and that set
changes as more types gain native constraint specs. This model is the ordinary
ORM shape — auto pk, str, enum, int with a db_default, expression db_default,
plus TimestampMixin's two datetime columns.

Usage:
    uv run --no-sync python scripts/bench_bulk_create.py
    uv run --no-sync python scripts/bench_bulk_create.py --rows 5000 --repeats 7
"""

import argparse
import enum
import json
import pathlib
import statistics
import time
from dataclasses import asdict, dataclass

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Model
from hyperdjango.validation.core.batch import validate_model_batch


class Tier(enum.StrEnum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class BenchAccount(TimestampMixin, Model):
    """The ordinary ORM shape: auto pk, str, enum, db_default int + expression."""

    class Meta:
        table = "bench_bulk_accounts"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    tier: Tier = Field(default=Tier.FREE)
    credits: int = Field(db_default=100)
    joined_at: object = Field(db_default=DatabaseDefault("now()"))


@dataclass(frozen=True, slots=True)
class ShapeResult:
    """One construction shape's timing over `repeats` windows."""

    name: str
    rows: int
    median_s: float
    best_s: float
    per_row_us: float


@dataclass(frozen=True, slots=True)
class BenchReport:
    """The full run: every shape plus the multiples that matter."""

    rows: int
    repeats: int
    model: str
    full_native: bool
    bulk_construct_fast: bool
    shapes: list[ShapeResult]
    speedup_vs_old: float
    speedup_vs_init_loop: float


def _make_rows(n: int) -> list[dict[str, object]]:
    tiers = ("free", "pro", "enterprise")
    return [{"name": f"acct-{i}", "tier": tiers[i % 3]} for i in range(n)]


def _time(fn, repeats: int) -> tuple[float, float]:
    samples: list[float] = []
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples), min(samples)


def _shape(name: str, fn, rows: int, repeats: int) -> ShapeResult:
    median_s, best_s = _time(fn, repeats)
    return ShapeResult(
        name=name,
        rows=rows,
        median_s=median_s,
        best_s=best_s,
        per_row_us=median_s / rows * 1e6,
    )


def run(rows: int, repeats: int) -> BenchReport:
    data = _make_rows(rows)
    model = BenchAccount

    def init_loop() -> None:
        for d in data:
            model(**d)

    def batch_then_init() -> None:
        errors = validate_model_batch(data, model)
        for i, err in enumerate(errors):
            if err is None:
                model(**data[i])

    def batch_then_fast() -> None:
        errors = validate_model_batch(data, model)
        construct = model.from_validated_data
        for i, err in enumerate(errors):
            if err is None:
                construct(data[i])

    def batch_only() -> None:
        validate_model_batch(data, model)

    # Warm the compiled specs and the per-class plans.
    init_loop()
    batch_then_fast()

    shapes = [
        _shape("init_loop", init_loop, rows, repeats),
        _shape("batch_then_init", batch_then_init, rows, repeats),
        _shape("batch_then_fast", batch_then_fast, rows, repeats),
        _shape("batch_only", batch_only, rows, repeats),
    ]
    by_name = {s.name: s for s in shapes}
    new = by_name["batch_then_fast"].median_s
    return BenchReport(
        rows=rows,
        repeats=repeats,
        model=f"{model.__module__}.{model.__qualname__}",
        full_native=model.__dhi_full_native__,
        bulk_construct_fast=model.__dhi_bulk_construct_fast__,
        shapes=shapes,
        speedup_vs_old=by_name["batch_then_init"].median_s / new,
        speedup_vs_init_loop=by_name["init_loop"].median_s / new,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2000)
    parser.add_argument("--repeats", type=int, default=9)
    parser.add_argument(
        "--json-out",
        default="logs/bench_bulk_create.json",
        help="where to write the machine-readable report",
    )
    args = parser.parse_args()

    report = run(args.rows, args.repeats)

    print(
        f"\nbulk_create_validated construction — {report.rows} rows, "
        f"median of {report.repeats}"
    )
    print(f"model: {report.model}")
    print(f"  __dhi_full_native__          = {report.full_native}")
    print(f"  __dhi_bulk_construct_fast__  = {report.bulk_construct_fast}")
    print("=" * 66)
    print(f"{'shape':<18}{'median ms':>12}{'best ms':>12}{'us/row':>12}")
    for s in report.shapes:
        print(
            f"{s.name:<18}{s.median_s * 1e3:>12.3f}"
            f"{s.best_s * 1e3:>12.3f}{s.per_row_us:>12.3f}"
        )
    print("=" * 66)
    print(f"vs previous shape (batch + __init__): {report.speedup_vs_old:.2f}x")
    print(f"vs plain __init__ loop:               {report.speedup_vs_init_loop:.2f}x")

    out = pathlib.Path(args.json_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(asdict(report), indent=2))
    print(f"\n→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
