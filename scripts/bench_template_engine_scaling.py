"""Thread scaling of the Python template engine's two render entry points.

The template engine was built so that a render touches nothing shared: every
thread owns its handle, its native config push and its output buffer, and the
scaling tests in ``test_template_concurrency.py`` assert the CURVE does not
collapse. Those tests bound a ratio; this harness records the numbers, so a
change to ``templating.py`` can be compared before and after on the same
machine, at the thread counts a production server actually runs.

Two entry points, because they scale differently by design: ``render_string``
must find the calling thread's state on every call, while ``thread_renderer``
hands the caller a closure that already holds it. Both are measured on one
realistic template (a loop, filters, a conditional) at 1, 8 and 24 threads,
median of three alternating passes per point (``_scaling.measure_scaling``),
against the machine's own no-shared-state control so a loaded host cannot be
mistaken for a regression.

Usage:
    uv run python scripts/bench_template_engine_scaling.py --label next
    uv run python scripts/bench_template_engine_scaling.py --label base --seconds 1.0

Writes ``logs/template_engine_scaling_<label>.json`` and prints the table.
Compare two labels with ``--compare base next``.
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

from hyperdjango.templating import TemplateEngine  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

SOURCE = """\
<ul>
{% for item in items %}
  <li class="{{ loop.index is divisibleby(2) and 'even' or 'odd' }}">
    {{ item.name|upper }} — {{ item.price|round(2) }}
    {% if item.tags %}[{{ item.tags|join(', ') }}]{% endif %}
  </li>
{% endfor %}
</ul>
<p>{{ items|length }} items for {{ user.name|default('guest') }}</p>
"""


def _context() -> dict[str, object]:
    return {
        "items": [
            {
                "name": f"item-{i}",
                "price": i * 1.25,
                "tags": ["a", "b"] if i % 3 else [],
            }
            for i in range(20)
        ],
        "user": {"name": "alice"},
    }


@dataclass(frozen=True, slots=True)
class EntryPointCurve:
    entry_point: str
    ops_per_sec: dict[int, float]
    ns_per_render: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[EntryPointCurve, ...]


def _curve(name: str, result: ScalingResult) -> EntryPointCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return EntryPointCurve(
        entry_point=name,
        ops_per_sec=ops,
        ns_per_render={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float) -> ScalingReport:
    engine = TemplateEngine(autoescape=True, auto_reload=False)
    engine.render_string(SOURCE, _context())  # compile, cache and pin first

    def make_general(_index: int):
        render_string = engine.render_string
        source = SOURCE
        ctx = _context()

        def work(_i: int) -> None:
            render_string(source, ctx)

        return work

    def make_owned(_index: int):
        render = engine.thread_renderer(SOURCE)
        ctx = _context()

        def work(_i: int) -> None:
            render(ctx)

        return work

    control = measure_control(THREADS, seconds)
    general = measure_scaling(make_general, THREADS, seconds, label="render_string")
    owned = measure_scaling(make_owned, THREADS, seconds, label="thread_renderer")
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=(_curve("render_string", general), _curve("thread_renderer", owned)),
    )


def _print(report: ScalingReport) -> None:
    print(f"template engine scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.entry_point}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} renders/s"
                f"  {curve.ns_per_render[n]:>8,.0f} ns/render  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"template_engine_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"template engine scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['entry_point']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} renders/s"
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
    out = LOGS / f"template_engine_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
