"""Bisect what a metric write touches, at 1/8/24 threads.

Each row is one construct of a hot-path metric write, measured with
``benchmarks.scaling.core.measure_scaling`` against the same run's control, so
the rows compare with each other and with the ledger's ``metric_*`` rows.

The facade rows go through the public classes in
``hyperdjango.telemetry.metrics`` exactly as a module-level metric is written
on a request path; the ``ffi_*`` rows call the native entry point directly
with the handle bound as a local, so the difference between a facade row and
its ffi row is the Python facade (the enabled check, the method call, the
handle read) and the ffi row alone is the native write.

``py_method_noop``            a pinned slots-dataclass method that returns: the facade floor
``counter_inc_disabled``      ``Counter.inc()`` with telemetry off
``counter_vec_inc_disabled``  ``CounterVec.inc_tuple()`` with telemetry off
``counter_inc``               ``Counter.inc()``
``counter_vec_inc_tuple``     ``CounterVec.inc_tuple()`` on an existing label set
``gauge_set``                 ``Gauge.set()`` — every thread writes the one cell
``gauge_inc``                 ``Gauge.inc()``
``histogram_observe``         ``Histogram.observe()``
``histogram_vec_observe``     ``HistogramVec.observe_tuple()`` on an existing label set
``ffi_counter_inc``           ``_metric_counter_inc(handle, 1)``
``ffi_counter_vec_inc``       ``_metric_counter_vec_inc(handle, labels, 1)``
``ffi_histogram_observe``     ``_metric_histogram_observe(handle, value)``

Usage: ``uv run python scripts/bench_metric_shards_bisect.py [--label L] [row ...]``.
Output: ``logs/bench_metric_shards_bisect[_L].txt``.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _metric_counter_inc,
    _metric_counter_vec_inc,
    _metric_histogram_observe,
)

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from hyperdjango.immortal import immortal, pin_class  # noqa: E402
from hyperdjango.telemetry import metrics  # noqa: E402

THREADS = (1, 8, 24)
SECONDS = 0.6
REPEATS = 3

_COUNTER = metrics.Counter("bench_metric_shards_counter_total", "bench")
_COUNTER_VEC = metrics.CounterVec(
    "bench_metric_shards_vec_total", "bench", label_names=("backend", "op")
)
_GAUGE = metrics.Gauge("bench_metric_shards_gauge", "bench")
_HIST = metrics.Histogram("bench_metric_shards_seconds", "bench")
_HIST_VEC = metrics.HistogramVec(
    "bench_metric_shards_vec_seconds", "bench", label_names=("method",)
)
_LABELS = immortal(("locmem", "get"))
_HIST_LABELS = immortal(("GET",))


@dataclass(slots=True)
class _Noop:
    name: str

    def inc(self, amount: int = 1) -> None:
        return


pin_class(_Noop)
_NOOP = immortal(_Noop("noop"))


def make_noop(_index: int) -> Callable[[int], None]:
    subject = _NOOP

    def work(_i: int) -> None:
        subject.inc()

    return work


def make_counter_inc(_index: int) -> Callable[[int], None]:
    subject = _COUNTER

    def work(_i: int) -> None:
        subject.inc()

    return work


def make_counter_vec_inc(_index: int) -> Callable[[int], None]:
    subject = _COUNTER_VEC
    labels = _LABELS

    def work(_i: int) -> None:
        subject.inc_tuple(labels)

    return work


def make_gauge_set(index: int) -> Callable[[int], None]:
    subject = _GAUGE
    value = index + 1

    def work(_i: int) -> None:
        subject.set(value)

    return work


def make_gauge_inc(_index: int) -> Callable[[int], None]:
    subject = _GAUGE

    def work(_i: int) -> None:
        subject.inc()

    return work


def make_histogram_observe(_index: int) -> Callable[[int], None]:
    subject = _HIST

    def work(_i: int) -> None:
        subject.observe(0.003)

    return work


def make_histogram_vec_observe(_index: int) -> Callable[[int], None]:
    subject = _HIST_VEC
    labels = _HIST_LABELS

    def work(_i: int) -> None:
        subject.observe_tuple(labels, 0.003)

    return work


def make_ffi_counter_inc(_index: int) -> Callable[[int], None]:
    handle = _COUNTER._handle
    inc = _metric_counter_inc

    def work(_i: int) -> None:
        inc(handle, 1)

    return work


def make_ffi_counter_vec_inc(_index: int) -> Callable[[int], None]:
    handle = _COUNTER_VEC._handle
    inc = _metric_counter_vec_inc
    labels = _LABELS

    def work(_i: int) -> None:
        inc(handle, labels, 1)

    return work


def make_ffi_histogram_observe(_index: int) -> Callable[[int], None]:
    handle = _HIST._handle
    observe = _metric_histogram_observe

    def work(_i: int) -> None:
        observe(handle, 0.003)

    return work


#: (row, make_work, telemetry enabled while measured)
ROWS: tuple[tuple[str, Callable[[int], Callable[[int], None]], bool], ...] = (
    ("py_method_noop", make_noop, False),
    ("counter_inc_disabled", make_counter_inc, False),
    ("counter_vec_inc_disabled", make_counter_vec_inc, False),
    ("counter_inc", make_counter_inc, True),
    ("counter_vec_inc_tuple", make_counter_vec_inc, True),
    ("gauge_set", make_gauge_set, True),
    ("gauge_inc", make_gauge_inc, True),
    ("histogram_observe", make_histogram_observe, True),
    ("histogram_vec_observe", make_histogram_vec_observe, True),
    ("ffi_counter_inc", make_ffi_counter_inc, True),
    ("ffi_counter_vec_inc", make_ffi_counter_vec_inc, True),
    ("ffi_histogram_observe", make_ffi_histogram_observe, True),
)


def main() -> int:
    args = sys.argv[1:]
    label = ""
    if len(args) >= 2 and args[0] == "--label":
        label = args[1]
        args = args[2:]
    only = set(args)
    lines: list[str] = []
    control = measure_control(THREADS, SECONDS)
    lines.append(
        "control: " + "  ".join(f"{n}:{control.speedup_at(n):.2f}x" for n in THREADS)
    )
    print(lines[-1], flush=True)
    for name, make, enabled in ROWS:
        if only and name not in only:
            continue
        if enabled:
            metrics.enable()
        else:
            metrics.disable()
        try:
            result = measure_scaling(make, THREADS, SECONDS, name, REPEATS)
        finally:
            metrics.disable()
        cells = []
        for n in THREADS:
            frac = result.speedup_at(n) / control.speedup_at(n)
            ops = next(p.ops_per_sec for p in result.points if p.threads == n)
            cells.append(f"{n}:{ops:>12,.0f} {frac:>5.0%}")
        lines.append(f"{name:<26} " + "  ".join(cells))
        print(lines[-1], flush=True)
    suffix = f"_{label}" if label else ""
    out = Path(f"logs/bench_metric_shards_bisect{suffix}.txt")
    out.write_text("\n".join(lines) + "\n")
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
