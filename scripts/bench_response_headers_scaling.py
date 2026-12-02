"""Thread scaling of building and serializing a ``Response`` with headers.

``Response.headers`` folds every header name to its wire spelling on write,
so the two serializers stopped re-deriving that rule. The single-thread cost
of each shape is in ``bench_response_headers.py``; this measures the same
shapes under the thread counts a server runs — 1, 8 and 24 — so a change to
the header map is judged on its concurrent behaviour too: every thread builds
and serializes its own responses, and the only thing that could stop it
scaling is a shared read the map added (an interned-name table, a class-level
cache) that takes a lock or a reference count on the free-threaded build.

Three shapes: a minimal JSON response, a text response with the seven headers
the middleware stack writes, and native serialization of an eight-header
response (each thread serializes its own). Median of three alternating
passes per point (``_scaling.measure_scaling``), against the machine's
no-shared-state control.

Usage:
    uv run python scripts/bench_response_headers_scaling.py --label next
    uv run python scripts/bench_response_headers_scaling.py --compare base next

Writes ``logs/response_headers_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.app import _serialize_extra_headers  # noqa: E402
from hyperdjango.response import Response  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)


def _eight_header_response() -> Response:
    response = Response.text("pong")
    headers = response.headers
    headers["x-request-id"] = "0123456789abcdef0123456789abcdef"
    headers["x-frame-options"] = "DENY"
    headers["x-content-type-options"] = "nosniff"
    headers["cache-control"] = "max-age=60"
    headers["vary"] = "Accept-Encoding"
    headers["content-encoding"] = "gzip"
    headers["content-length"] = "35"
    return response


def make_json_minimal(_index: int):
    def work(_i: int) -> None:
        Response.json({"ok": True})

    return work


def make_middleware_stack(_index: int):
    def work(_i: int) -> None:
        response = Response.text("pong")
        headers = response.headers
        headers.setdefault("x-request-id", "0123456789abcdef0123456789abcdef")
        headers["X-Frame-Options"] = "DENY"
        headers["x-content-type-options"] = "nosniff"
        headers["Cache-Control"] = "max-age=60"
        headers["vary"] = "Accept-Encoding"
        headers["content-encoding"] = "gzip"
        headers["content-length"] = "35"

    return work


def make_native_serialize(_index: int):
    subject = _eight_header_response()  # this thread's own response
    serialize = _serialize_extra_headers

    def work(_i: int) -> None:
        serialize(subject)

    return work


SHAPES = {
    "json_minimal": make_json_minimal,
    "middleware_stack": make_middleware_stack,
    "native_serialize": make_native_serialize,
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
    print(f"response headers scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.shape}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>8,.0f} ns/op  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"response_headers_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"response headers scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['shape']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"response_headers_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
