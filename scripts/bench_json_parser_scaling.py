"""Thread scaling of the native JSON parser — the platform's hottest native path.

Every request body, every JSONB cell and every WebSocket text frame is parsed by
``json_loads_native``. The parser is a security boundary as well as a hot path:
it has to refuse exactly what ``json.loads`` refuses, and each refusal it gains
is a test added to a loop that runs on 24 threads at once. A microbenchmark on
one thread cannot tell a free compare apart from one that serialises threads, so
the refusals are measured here, at the thread counts a production server runs.

Four documents, chosen so a regression lands on a named path rather than an
average: a small object (per-document overhead dominates — the end-of-input
check lives here), a 4 KiB plain-ASCII string body (the SIMD quote/backslash
scan, where the control-character class had to ride along for free), the same
body with escapes in every value (``processEscapes``, the slow path that gained
the malformed-escape refusals), and a numeric array (the digit scanner, where
the leading-zero refusal reads the first digit that is already in a register).

Each thread parses its OWN copy of the document, because a shared ``str``
argument would contend on its reference count and measure the harness rather
than the parser.

Usage:
    uv run python scripts/bench_json_parser_scaling.py --label base
    uv run python scripts/bench_json_parser_scaling.py --label after
    uv run python scripts/bench_json_parser_scaling.py --compare base after

Writes ``logs/json_parser_scaling_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402
from hyperdjango._hyperdjango_native import json_loads_native  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)


def _small_object() -> str:
    return json.dumps({"id": 4711, "name": "alice", "active": True, "score": 91.5})


def _string_body(escaped: bool) -> str:
    """~4 KiB of string values: 16 keys of 256 characters each.

    The escaped variant puts a two-character escape in every value, which forces
    the whole string through ``processEscapes`` instead of the zero-copy SIMD
    fast path — the two halves of the string parser measured apart.
    """
    unit = 'ab"cd\n' if escaped else "abcdef"
    value = (unit * 64)[:256]
    return json.dumps({f"field_{i:02d}": value for i in range(16)})


def _numeric_array() -> str:
    return json.dumps([i * 37 for i in range(512)])


DOCUMENTS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("small object", _small_object),
    ("4 KiB string body", lambda: _string_body(escaped=False)),
    ("4 KiB escaped body", lambda: _string_body(escaped=True)),
    ("512-int array", _numeric_array),
)


@dataclass(frozen=True, slots=True)
class DocumentCurve:
    document: str
    bytes_len: int
    ops_per_sec: dict[int, float]
    ns_per_parse: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[DocumentCurve, ...]


def _curve(name: str, size: int, result: ScalingResult) -> DocumentCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return DocumentCurve(
        document=name,
        bytes_len=size,
        ops_per_sec=ops,
        ns_per_parse={n: (n / v) * 1e9 if v > 0 else 0.0 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves: list[DocumentCurve] = []
    for name, build in DOCUMENTS:
        document = build()

        def make_work(_index: int, source: str = document) -> Callable[[int], None]:
            # A fresh str per thread: a shared argument object would contend on
            # its reference count and hide the parser's own behaviour.
            doc = str(source)
            parse = json_loads_native

            def work(_i: int) -> None:
                parse(doc)

            return work

        result = measure_scaling(make_work, THREADS, seconds, label=name)
        curves.append(_curve(name, len(document), result))

    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=tuple(curves),
    )


def _print(report: ScalingReport) -> None:
    print(f"json parser scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.document} ({curve.bytes_len} bytes):")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} parses/s"
                f"  {curve.ns_per_parse[n]:>8,.0f} ns/parse  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"json_parser_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"json parser scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['document']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} parses/s"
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
    out = LOGS / f"json_parser_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
