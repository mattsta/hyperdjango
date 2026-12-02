"""
Which time operations survive more threads, and which one thread at a time?

Every model in this framework carries `TimestampMixin`, whose `save()` reads the
clock on every INSERT and every UPDATE, so a clock read sits on the hottest
write path the platform has — under a 24-thread server pool. The claim worth
testing is that the Python time paths reach libc timezone machinery (`tzset`,
`localtime_r`) which consults the `TZ` environment variable behind a
process-global lock, so they serialise workers instead of scaling with them.

That is a measurement, not an argument, and the answer is per-operation: a
monotonic counter read and a local-time conversion have nothing in common
beyond living in the same module. So this sweeps each operation across thread
counts and reports aggregate throughput. A curve that rises with threads means
that operation is fine and is NOT a target for a native replacement. A flat or
falling curve is the serialisation.

Gated on `measure_control()` from `_scaling`: a throttled or loaded machine
cannot demonstrate parallelism at all, and that is indistinguishable from
contention in the code under test unless the ceiling is measured alongside.

Two traps this avoids, both of which produce a confident wrong answer:

**Shared objects in the workload.** `_scaling` calls `make_work(index)` once
per thread; anything the returned closure reads from module scope is a
contended reference count that the harness, not the subject, is paying for.
Every op below binds its callables as closure locals.

**A shared tzinfo confounding the tz question.** `datetime.now(UTC)` passes a
singleton, so a flat curve there could be the singleton's refcount rather than
libc. The fixed-offset row hands each thread its OWN `timezone` instance, which
separates the two explanations.

Two rows exist only to separate "the libc call" from "building the object",
because the fix differs completely depending on the answer. `time.gmtime(s)`
performs the libc calendar conversion and builds no datetime; `datetime(y, m,
d, ..., tzinfo=tz)` builds the datetime and makes no libc call. Whichever of
those two collapses is the cause, and the one that scales is the ceiling a
replacement can reach.

Usage:
    uv run --no-sync python scripts/bench_time_ops.py
    uv run --no-sync python scripts/bench_time_ops.py --quick
    uv run --no-sync python scripts/bench_time_ops.py --threads 1,2,4,8
"""

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _log_timestamp_iso,
    _time_format_iso,
    _time_monotonic_ns,
    _time_realtime_ns,
    _time_utc_datetime,
)

DEFAULT_THREADS = (1, 2, 4, 8, 16, 24)
LOG_DIR = HERE.parent / "logs"


@dataclass(frozen=True, slots=True)
class TimeOp:
    """One clock operation and how to build a private copy of it per thread."""

    name: str
    # What the operation is, in terms a reader can check against the source.
    note: str
    make_work: Callable[[int], Callable[[int], None]]


@dataclass(frozen=True, slots=True)
class OpResult:
    """One operation's scaling curve plus its single-thread cost."""

    name: str
    note: str
    result: ScalingResult

    @property
    def ns_per_op(self) -> float:
        base = self.result.baseline
        return 1e9 / base if base > 0 else 0.0

    def row(self, threads: tuple[int, ...]) -> list[str]:
        cells = [self.name, f"{self.ns_per_op:.0f}"]
        for count in threads:
            point = next((p for p in self.result.points if p.threads == count), None)
            if point is None:
                cells.append("-")
                continue
            cells.append(f"{point.ops_per_sec / 1e6:.2f}")
        cells.append(f"{self.result.best_speedup:.2f}x")
        return cells


@dataclass(slots=True)
class BenchReport:
    """Everything one invocation measured, ready to serialise."""

    threads: tuple[int, ...]
    seconds: float
    repeats: int
    control: ScalingResult
    ops: list[OpResult] = field(default_factory=list)

    def to_json(self) -> dict[str, object]:
        return {
            "threads": list(self.threads),
            "seconds_per_point": self.seconds,
            "repeats": self.repeats,
            "control_speedups": {
                str(p.threads): round(self.control.speedup_at(p.threads), 3)
                for p in self.control.points
            },
            "ops": [
                {
                    "name": op.name,
                    "note": op.note,
                    "ns_per_op_1t": round(op.ns_per_op, 1),
                    "ops_per_sec": {
                        str(p.threads): round(p.ops_per_sec, 1)
                        for p in op.result.points
                    },
                    "speedup": {
                        str(p.threads): round(op.result.speedup_at(p.threads), 3)
                        for p in op.result.points
                    },
                }
                for op in self.ops
            ],
        }


# ── Per-thread workloads ─────────────────────────────────────────────────────
#
# Each factory binds its callables and its arguments as closure locals. The
# thread index selects a distinct object wherever an operation takes one, so a
# contended refcount on a shared argument can never be mistaken for contention
# inside the operation.


def _work_datetime_now_utc(_index: int) -> Callable[[int], None]:
    now = datetime.now
    tz = UTC

    def work(_i: int) -> None:
        now(tz)

    return work


def _work_datetime_now_naive(_index: int) -> Callable[[int], None]:
    now = datetime.now

    def work(_i: int) -> None:
        now()

    return work


def _work_datetime_now_offset(index: int) -> Callable[[int], None]:
    now = datetime.now
    # A distinct tzinfo per thread. `timezone(timedelta(0))` returns the UTC
    # singleton, so the offset must be non-zero AND distinct to get a private
    # object; minutes keep every thread inside the legal ±24h range.
    tz = timezone(timedelta(hours=5, minutes=index % 60))

    def work(_i: int) -> None:
        now(tz)

    return work


def _work_time_time(_index: int) -> Callable[[int], None]:
    clock = time.time

    def work(_i: int) -> None:
        clock()

    return work


def _work_time_monotonic(_index: int) -> Callable[[int], None]:
    clock = time.monotonic

    def work(_i: int) -> None:
        clock()

    return work


def _work_time_localtime(_index: int) -> Callable[[int], None]:
    localtime = time.localtime

    def work(_i: int) -> None:
        localtime()

    return work


def _work_time_gmtime(index: int) -> Callable[[int], None]:
    # Half of the discriminator. A libc calendar conversion with no datetime
    # object anywhere: if this collapses, the cost is libc, not the object.
    gmtime = time.gmtime
    stamp = 1_700_000_000.0 + index

    def work(_i: int) -> None:
        gmtime(stamp)

    return work


def _work_datetime_ctor(index: int) -> Callable[[int], None]:
    # The other half. A real tz-aware `datetime` built from civil fields with
    # no libc call at all — which is precisely the shape of the native
    # replacement, so this row is its predicted ceiling.
    build = datetime
    tz = UTC
    month = 1 + index % 12

    def work(_i: int) -> None:
        build(2026, month, 5, 14, 30, 45, 123456, tzinfo=tz)

    return work


def _work_fromtimestamp(index: int) -> Callable[[int], None]:
    from_ts = datetime.fromtimestamp
    # A distinct float per thread, so the argument is not a shared object.
    stamp = 1_700_000_000.0 + index

    def work(_i: int) -> None:
        from_ts(stamp)

    return work


def _work_fromtimestamp_utc(index: int) -> Callable[[int], None]:
    from_ts = datetime.fromtimestamp
    stamp = 1_700_000_000.0 + index
    tz = UTC

    def work(_i: int) -> None:
        from_ts(stamp, tz)

    return work


def _work_strftime(index: int) -> Callable[[int], None]:
    moment = datetime(2026, 3, 23, 14, 30, 45, 123456, tzinfo=UTC) + timedelta(
        seconds=index
    )
    fmt = "%Y-%m-%dT%H:%M:%S"
    strftime = moment.strftime

    def work(_i: int) -> None:
        strftime(fmt)

    return work


def _work_isoformat(index: int) -> Callable[[int], None]:
    moment = datetime(2026, 3, 23, 14, 30, 45, 123456, tzinfo=UTC) + timedelta(
        seconds=index
    )
    isoformat = moment.isoformat

    def work(_i: int) -> None:
        isoformat()

    return work


def _work_native_iso(_index: int) -> Callable[[int], None]:
    stamp = _log_timestamp_iso

    def work(_i: int) -> None:
        stamp()

    return work


def _work_native_utc_datetime(_index: int) -> Callable[[int], None]:
    build = _time_utc_datetime

    def work(_i: int) -> None:
        build()

    return work


def _work_native_realtime_ns(_index: int) -> Callable[[int], None]:
    clock = _time_realtime_ns

    def work(_i: int) -> None:
        clock()

    return work


def _work_native_monotonic_ns(_index: int) -> Callable[[int], None]:
    clock = _time_monotonic_ns

    def work(_i: int) -> None:
        clock()

    return work


def _work_native_format_iso(index: int) -> Callable[[int], None]:
    render = _time_format_iso
    nanos = 1_774_276_245_123_456_789 + index

    def work(_i: int) -> None:
        render(nanos)

    return work


OPS: tuple[TimeOp, ...] = (
    TimeOp(
        "datetime.now(UTC)",
        "tz-aware UTC — what TimestampMixin.save() calls per row",
        _work_datetime_now_utc,
    ),
    TimeOp(
        "datetime.now()",
        "naive local — converts through libc localtime",
        _work_datetime_now_naive,
    ),
    TimeOp(
        "datetime.now(tz+05:MM)",
        "fixed offset, a private tzinfo per thread",
        _work_datetime_now_offset,
    ),
    TimeOp("time.time()", "raw epoch seconds", _work_time_time),
    TimeOp("time.monotonic()", "raw monotonic seconds", _work_time_monotonic),
    TimeOp(
        "time.localtime()", "explicit libc local-time conversion", _work_time_localtime
    ),
    TimeOp(
        "time.gmtime(s)",
        "libc calendar conversion, NO datetime object built",
        _work_time_gmtime,
    ),
    TimeOp(
        "datetime(y,m,d,...,tz)",
        "a real aware datetime from civil fields, NO libc call",
        _work_datetime_ctor,
    ),
    TimeOp(
        "datetime.fromtimestamp(s)",
        "naive — converts through libc localtime",
        _work_fromtimestamp,
    ),
    TimeOp(
        "datetime.fromtimestamp(s, UTC)",
        "tz-aware — no local-time conversion",
        _work_fromtimestamp_utc,
    ),
    TimeOp("datetime.strftime()", "format an existing aware datetime", _work_strftime),
    TimeOp(
        "datetime.isoformat()", "format an existing aware datetime", _work_isoformat
    ),
    TimeOp(
        "_log_timestamp_iso()",
        "native — clock_gettime + civil date, no tz",
        _work_native_iso,
    ),
    TimeOp(
        "_time_utc_datetime()",
        "native replacement for datetime.now(UTC)",
        _work_native_utc_datetime,
    ),
    TimeOp("_time_realtime_ns()", "native epoch nanoseconds", _work_native_realtime_ns),
    TimeOp(
        "_time_monotonic_ns()",
        "native monotonic nanoseconds",
        _work_native_monotonic_ns,
    ),
    TimeOp(
        "_time_format_iso(ns)",
        "native replacement for isoformat() of an instant",
        _work_native_format_iso,
    ),
)


def render_table(report: BenchReport) -> str:
    """The curve as a markdown table: Mops/sec at each thread count."""
    threads = report.threads
    header = ["operation", "ns/op @1t", *[f"{n}t" for n in threads], "best"]
    rows = [op.row(threads) for op in report.ops]
    control_row = [
        "(control: pure arithmetic)",
        "-",
        *[
            f"{next(p.ops_per_sec / 1e6 for p in report.control.points if p.threads == n):.2f}"
            if any(p.threads == n for p in report.control.points)
            else "-"
            for n in threads
        ],
        f"{report.control.best_speedup:.2f}x",
    ]
    rows.append(control_row)

    widths = [
        max(len(header[i]), *(len(row[i]) for row in rows)) for i in range(len(header))
    ]
    out: list[str] = []
    out.append(
        "| " + " | ".join(h.ljust(widths[i]) for i, h in enumerate(header)) + " |"
    )
    out.append("| " + " | ".join("-" * widths[i] for i in range(len(header))) + " |")
    for row in rows:
        out.append(
            "| " + " | ".join(row[i].ljust(widths[i]) for i in range(len(row))) + " |"
        )
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--threads",
        default=",".join(str(n) for n in DEFAULT_THREADS),
        help="comma-separated thread counts to sweep",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=1.8,
        help="measured window per repeat (x3 repeats per point)",
    )
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--quick",
        action="store_true",
        help="short windows and a short sweep, for a smoke check only",
    )
    parser.add_argument(
        "--only",
        default="",
        help="substring filter over operation names",
    )
    args = parser.parse_args()

    threads = tuple(int(n) for n in args.threads.split(",") if n.strip())
    seconds = args.seconds
    repeats = args.repeats
    if args.quick:
        threads = (1, 4)
        seconds = 0.25
        repeats = 1

    ops = [op for op in OPS if args.only in op.name]

    print("=" * 78)
    print("  Time operation thread scaling")
    print(f"  threads={threads}  window={seconds}s x {repeats} repeats per point")
    print(f"  total operations measured: {len(ops)}")
    print("=" * 78)

    control = measure_control(threads=threads, seconds=seconds)
    print(
        "  machine ceiling (no shared state): "
        + "  ".join(f"{n}t={control.speedup_at(n):.2f}x" for n in threads)
    )
    print()

    report = BenchReport(
        threads=threads, seconds=seconds, repeats=repeats, control=control
    )
    for op in ops:
        result = measure_scaling(
            op.make_work,
            threads=threads,
            seconds=seconds,
            label=op.name,
            repeats=repeats,
        )
        entry = OpResult(name=op.name, note=op.note, result=result)
        report.ops.append(entry)
        print(
            f"  {op.name:<32} {entry.ns_per_op:>8.0f} ns/op@1t   "
            + "  ".join(f"{n}t={result.speedup_at(n):.2f}x" for n in threads)
        )

    table = render_table(report)
    print()
    print(table)
    print()
    for op in report.ops:
        print(f"  {op.name:<32} — {op.note}")

    LOG_DIR.mkdir(exist_ok=True)
    (LOG_DIR / "bench_time_ops.md").write_text(
        "# Time operation thread scaling\n\n"
        f"threads={threads}, window={seconds}s x {repeats} repeats per point\n\n"
        "Cells are aggregate Mops/sec across all threads; `best` is the highest\n"
        "aggregate throughput relative to one thread.\n\n"
        + table
        + "\n\n"
        + "\n".join(f"- `{op.name}` — {op.note}" for op in report.ops)
        + "\n"
    )
    (LOG_DIR / "bench_time_ops.json").write_text(
        json.dumps(report.to_json(), indent=2) + "\n"
    )
    print(f"\n  → {LOG_DIR / 'bench_time_ops.md'}")
    print(f"  → {LOG_DIR / 'bench_time_ops.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
