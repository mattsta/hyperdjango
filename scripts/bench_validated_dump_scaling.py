"""Thread-width bisect: a validated model's construction and its native dump.

A diagnostic, run by hand
(``uv run python scripts/bench_validated_dump_scaling.py [row ...]``); not a
test and not part of the scaling registry, whose rows
(``model_validated_construct``, ``model_validated_construct_dump``) the
orchestrator's sweep measures. Each row takes one piece of those two paths on
its own, so the piece that holds the whole below the machine's control is
named by measurement rather than by reading.

A model with a ``@field_validator`` is built by the Python standard ``__init__``
path, not the native one; every field is still natively described, so
``model_dump`` answers through ``dump_model_compiled``. Every row is reported
as its speedup and as a fraction of the machine's no-shared-state control
measured in the same run. The report is written to
``logs/bench_validated_dump_scaling.txt`` and its path printed.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from benchmarks.scaling.core import measure_control, measure_scaling
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango import _hyperdjango_native as _native
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.validation.core import field_validator

THREADS: tuple[int, ...] = (1, 8, 24)
SECONDS = 0.5
REPEATS = 3
REPORT = Path("logs/bench_validated_dump_scaling.txt")


class _Validated(TimestampMixin, Model):
    class Meta:
        table = "bench_validated_dump_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=80)
    score: int = 0

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        return value.strip()


class _Plain(TimestampMixin, Model):
    """The same columns with no validator: the native ultra-fast init."""

    class Meta:
        table = "bench_validated_dump_plain_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=80)
    score: int = 0


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    make_work: Callable[[int], Callable[[int], None]]


@dataclass(frozen=True, slots=True)
class Measured:
    name: str
    ops: dict[int, float]
    speedup: dict[int, float]
    of_control: dict[int, float]


def validated_construct(index: int) -> Callable[[int], None]:
    title = own_str(f" row-{index} ")
    model = _Validated

    def work(_i: int) -> None:
        model(id=7, title=title, score=3)

    return work


def validated_construct_dump(index: int) -> Callable[[int], None]:
    title = own_str(f" row-{index} ")
    model = _Validated

    def work(_i: int) -> None:
        model(id=7, title=title, score=3).model_dump()

    return work


def plain_construct_dump(index: int) -> Callable[[int], None]:
    title = own_str(f"row-{index}")
    model = _Plain

    def work(_i: int) -> None:
        model(id=7, title=title, score=3).model_dump()

    return work


def validated_dump_only(index: int) -> Callable[[int], None]:
    """``model_dump`` of one instance this thread built once and keeps."""
    instance = _Validated(id=7, title=own_str(f" row-{index} "), score=3)

    def work(_i: int) -> None:
        instance.model_dump()

    return work


def plain_dump_only(index: int) -> Callable[[int], None]:
    instance = _Plain(id=7, title=own_str(f"row-{index}"), score=3)

    def work(_i: int) -> None:
        instance.model_dump()

    return work


def native_dump_only(index: int) -> Callable[[int], None]:
    """``dump_model_compiled`` called directly: no Python ``model_dump`` frame."""
    instance = _Plain(id=7, title=own_str(f"row-{index}"), score=3)
    compiled = _Plain.__dhi_compiled_specs__
    dump = _native.dump_model_compiled

    def work(_i: int) -> None:
        dump(instance, compiled)

    return work


def native_dump_json_only(index: int) -> Callable[[int], None]:
    """``dump_model_to_json``: the same walk, reading the capsule it is given."""
    instance = _Plain(id=7, title=own_str(f"row-{index}"), score=3)
    compiled = _Plain.__dhi_compiled_specs__
    dump = _native.dump_model_to_json

    def work(_i: int) -> None:
        dump(instance, compiled)

    return work


def class_attr_by_fresh_name(index: int) -> Callable[[int], None]:
    """A class attribute looked up by a name string built per call.

    What ``PyObject_GetAttrString`` does: a new, never-interned string, so the
    type's attribute cache (keyed on interned names) cannot answer.
    """
    cls = _Plain
    parts = ("__dhi_compiled", "_specs__")

    def work(_i: int) -> None:
        # dynamic-attr: the measured subject is a lookup by a runtime-built name
        getattr(cls, "".join(parts))

    return work


def class_attr_by_interned_name(index: int) -> Callable[[int], None]:
    cls = _Plain

    def work(_i: int) -> None:
        cls.__dhi_compiled_specs__  # noqa: B018 — the read is the subject

    return work


def validated_field_validator_only(index: int) -> Callable[[int], None]:
    """The one custom validator, called as the standard path calls it."""
    title = own_str(f" row-{index} ")
    validators = _Validated.__dhi_field_validator_funcs__["title"]

    def work(_i: int) -> None:
        value = title
        for fv in validators:
            value = fv(value)

    return work


ROWS: tuple[Row, ...] = (
    Row("validated_construct", validated_construct),
    Row("validated_construct_dump", validated_construct_dump),
    Row("plain_construct_dump", plain_construct_dump),
    Row("validated_dump_only", validated_dump_only),
    Row("plain_dump_only", plain_dump_only),
    Row("native_dump_only", native_dump_only),
    Row("native_dump_json_only", native_dump_json_only),
    Row("class_attr_by_fresh_name", class_attr_by_fresh_name),
    Row("class_attr_by_interned_name", class_attr_by_interned_name),
    Row("validated_field_validator_only", validated_field_validator_only),
)


def main() -> int:
    only = set(sys.argv[1:])
    control = measure_control(THREADS, SECONDS)
    control_speedup = {n: control.speedup_at(n) for n in THREADS}
    results: list[Measured] = []
    for row in ROWS:
        if only and row.name not in only:
            continue
        result = measure_scaling(
            row.make_work, THREADS, SECONDS, label=row.name, repeats=REPEATS
        )
        speedup = {n: result.speedup_at(n) for n in THREADS}
        ops = {p.threads: p.ops_per_sec for p in result.points}
        results.append(
            Measured(
                name=row.name,
                ops=ops,
                speedup=speedup,
                of_control={n: speedup[n] / control_speedup[n] for n in THREADS},
            )
        )
    lines = [
        "control speedup: "
        + ", ".join(f"{n}t={control_speedup[n]:.2f}x" for n in THREADS),
        f"{'row':32} {'1t ops/s':>12} {'8t %ctl':>8} {'24t ops/s':>12} "
        f"{'24t x':>6} {'24t %ctl':>8}",
    ]
    for m in results:
        lines.append(
            f"{m.name:32} {m.ops[1]:>12,.0f} {m.of_control[8] * 100:>7.0f}% "
            f"{m.ops[24]:>12,.0f} {m.speedup[24]:>6.2f} {m.of_control[24] * 100:>7.0f}%"
        )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"report: {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
