"""Thread scaling of the ways bytes can reach a base62 encoder.

``int.from_bytes`` is a CLASSMETHOD. Reaching it as ``int.from_bytes`` walks
the ``int`` type's dictionary and builds a bound method that holds the type,
and on the free-threaded build that shared touch is the cost: the scaling
registry's ``token_payload_to_int`` row measures the one line a token ran twice
going BACKWARDS with thread count, at eight per cent of the machine's control.

That is the same mechanism the response constructors ran into, and the earlier
finding there was that a plain function scales where a ``classmethod`` and a
``staticmethod` both plateau. It left an open question this harness answers:
when the callable is CPython's and cannot be rewritten as a plain function,
does BINDING it once at import recover the scaling, or is the cost in the call
itself?

Five shapes, measured in one process so the answer does not depend on two runs
of a loaded host agreeing:

``type_lookup``     ``int.from_bytes(sentinel + data, "big")`` — the defect, as
                    it was written;
``module_bound``    the same callable bound once at module level and called by
                    that name — no type-dictionary walk, one shared bound
                    method object held for the process;
``module_bound_pinned``
                    the same, with the bound method PINNED, which is the only
                    thing that can take a shared object's reference count off
                    the path;
``methodcaller``    ``operator.methodcaller("from_bytes", …)`` prepared once —
                    the third shape the plan named;
``native_bytes``    the bytes handed to the native converter, with no Python
                    integer built at all — the shape that shipped.

The first four all produce an integer and then encode it; ``native_bytes``
produces the finished base62 string, so it does strictly MORE work than the
others and is still the row to beat. ``encode_only`` prices the encode the
four share, so the difference between any of them and ``native_bytes`` can be
attributed rather than guessed at.

Usage:
    uv run python scripts/bench_bytes_to_int_shape_scaling.py
    uv run python scripts/bench_bytes_to_int_shape_scaling.py --label next
    uv run python scripts/bench_bytes_to_int_shape_scaling.py --compare base next

Writes ``logs/bytes_to_int_shape_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import json
import operator
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.native import base_encode, base_encode_bytes  # noqa: E402
from hyperdjango.public_id import ALPHANUMERIC_CHARS  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

#: The width a salted reference token's payload actually reaches: eight bytes
#: of salt and a thirty-two character reference, obfuscated. Wide enough to
#: leave the register fast path, which is where the old encoder's cost lived.
PAYLOAD_BYTES = 33

#: ``int.from_bytes`` bound once at import — one bound method object for the
#: process, which every thread's call then increfs.
_INT_FROM_BYTES = int.from_bytes

#: The same, taken out of the reference-counted set.
_INT_FROM_BYTES_PINNED = immortal(int.from_bytes)

#: The third shape: the lookup prepared once by ``operator``.
_FROM_BYTES_CALLER = immortal(operator.methodcaller("from_bytes", b"", "big"))


def _own_payload(index: int) -> bytes:
    """A payload this thread alone holds.

    A shared bytes argument puts its own reference count in every loop and
    flattens every shape alike, which would hide exactly what is being asked.
    """
    return bytes((index + i * 7 + 3) % 256 for i in range(PAYLOAD_BYTES))


def make_type_lookup(index: int) -> Callable[[int], None]:
    data = b"\x01" + _own_payload(index)
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode

    def work(_i: int) -> None:
        encode(int.from_bytes(data, "big"), alphabet)

    return work


def make_module_bound(index: int) -> Callable[[int], None]:
    data = b"\x01" + _own_payload(index)
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode

    def work(_i: int) -> None:
        encode(_INT_FROM_BYTES(data, "big"), alphabet)

    return work


def make_module_bound_pinned(index: int) -> Callable[[int], None]:
    data = b"\x01" + _own_payload(index)
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode

    def work(_i: int) -> None:
        encode(_INT_FROM_BYTES_PINNED(data, "big"), alphabet)

    return work


def make_methodcaller(index: int) -> Callable[[int], None]:
    data = b"\x01" + _own_payload(index)
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode
    # methodcaller binds the NAME and the arguments; the receiver is the type.
    caller = operator.methodcaller("from_bytes", data, "big")

    def work(_i: int) -> None:
        encode(caller(int), alphabet)

    return work


def make_native_bytes(index: int) -> Callable[[int], None]:
    data = b"\x01" + _own_payload(index)
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode_bytes

    def work(_i: int) -> None:
        encode(data, alphabet)

    return work


def make_encode_only(index: int) -> Callable[[int], None]:
    """The encode the first four share, priced on its own."""
    value = int.from_bytes(b"\x01" + _own_payload(index), "big")
    alphabet = ALPHANUMERIC_CHARS
    encode = base_encode

    def work(_i: int) -> None:
        encode(value, alphabet)

    return work


SHAPES: dict[str, Callable[[int], Callable[[int], None]]] = {
    "type_lookup": make_type_lookup,
    "module_bound": make_module_bound,
    "module_bound_pinned": make_module_bound_pinned,
    "methodcaller": make_methodcaller,
    "native_bytes": make_native_bytes,
    "encode_only": make_encode_only,
}


@dataclass(frozen=True, slots=True)
class ShapeCurve:
    shape: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[ShapeCurve, ...]


def _curve(name: str, result: ScalingResult) -> ShapeCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return ShapeCurve(
        shape=name,
        ops_per_sec=ops,
        ns_per_op={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(name, measure_scaling(maker, THREADS, seconds, label=name))
        for name, maker in SHAPES.items()
    )
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"bytes -> base62 shape scaling — {report.label}")
    print(
        "  control (no shared state): "
        + "  ".join(f"{n}:{report.control_speedup[n]:.2f}x" for n in report.threads)
    )
    for curve in report.curves:
        print(f"  {curve.shape}:")
        for n in report.threads:
            share = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} ops/s"
                f"  {curve.speedup[n]:>5.2f}x  {share:>4.0f}% of control"
            )


def _path(label: str) -> Path:
    return LOGS / f"bytes_to_int_shape_scaling_{label}.json"


def compare(before: str, after: str) -> int:
    a = json.loads(_path(before).read_text())
    b = json.loads(_path(after).read_text())
    print(f"bytes -> base62 shape scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['shape']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0 if oa else 0.0
            print(
                f"    {n:>2} threads  {oa:>12,.0f} → {ob:>12,.0f} ops/s  {delta:+6.1f}%"
            )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="base")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()

    if args.compare:
        return compare(*args.compare)

    report = measure(args.label, args.seconds)
    _print(report)
    LOGS.mkdir(parents=True, exist_ok=True)
    _path(args.label).write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {_path(args.label)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
