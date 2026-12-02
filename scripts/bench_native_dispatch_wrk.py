"""Wire-speed A/B of the native server's two handler protocols.

The native server can dispatch a Python handler two ways.

The ENHANCED protocol is what every ``HyperApp`` route uses. Zig builds the
method, path, body, query string, header dict, typed path params, peer address
and multipart parts, hands them to a wrapper that constructs a ``Request``, runs
the middleware chain, resolves exceptions through the app's handlers, stamps the
request id, and returns a response tuple.

The FAST protocol takes none of that. ``simple_sync_noargs`` calls the handler
with no arguments at all; ``simple_sync`` assembles a positional argument vector
from the path and query string. There is no ``Request``, no middleware, no
exception resolution, no request id — and the handler must return the response
tuple itself, ``(status, content_type, body, extra_headers)``.

This measures the distance between them, so a decision about whether to route
framework handlers onto the fast protocol rests on a number rather than an
intuition. It deliberately measures the CEILING: the fast handlers here do the
least a handler can do, and the enhanced ones do the least a framework route
can do (no middleware installed at all), so the gap reported is the largest one
the fast protocol could ever recover.

Runs A/B/A/B rather than all of A then all of B: a machine under variable load
drifts over the length of a run, and alternating puts that drift into the spread
of each series instead of into the difference between them. Every series reports
its own per-round values and spread; a difference smaller than the spread is not
a difference.

Not part of the test suite — this is a measurement tool. Run it directly:

    uv run python scripts/bench_native_dispatch_wrk.py
"""

from __future__ import annotations

import json
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import WrkConfig, run_wrk  # noqa: E402

from hyperdjango.testkit.e2e import AppRunner  # noqa: E402

LOGS = Path(__file__).resolve().parent.parent / "logs"
PORT = 18711
APP_SPEC = "scripts.bench_native_dispatch_wrk:app"
ROUNDS = 3


# ── The app under measurement ────────────────────────────────────────────────
# Imported by the AppRunner subprocess, so it is built at module scope.

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402

app = HyperApp(title="native-dispatch-bench")

BODY = b"pong"


@app.get("/enhanced/noargs")
async def enhanced_noargs(request):
    """The enhanced protocol doing the least a framework route can do."""
    return Response.text("pong")


@app.get("/enhanced/param/{n}")
async def enhanced_param(request, n: int):
    """The enhanced protocol with one typed path parameter."""
    return Response.text(f"n={n}")


def _fast_noargs():
    return (200, "text/plain", BODY, None)


def _fast_param(n):
    return (200, "text/plain", f"n={n}".encode(), None)


@app.on_startup
def _register_fast_routes():
    """Register the fast-protocol twins directly against the native server.

    They are not ``HyperApp`` routes and cannot be: the protocol has no place
    for a Request and demands a response tuple back.
    """
    native._server_add_route_fast(
        "GET", "/fast/noargs", _fast_noargs, "simple_sync_noargs", "", _fast_noargs
    )
    native._server_add_route_fast(
        "GET", "/fast/param/{n}", _fast_param, "simple_sync", "n:int", _fast_param
    )


# ── Measurement ──────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Series:
    """Every round's throughput for one endpoint, and what they add up to."""

    label: str
    path: str
    rps: list[float] = field(default_factory=list)

    @property
    def median(self) -> float:
        return statistics.median(self.rps) if self.rps else 0.0

    @property
    def spread_pct(self) -> float:
        """Half the peak-to-trough range, as a percentage of the median."""
        if not self.rps or self.median == 0.0:
            return 0.0
        return (max(self.rps) - min(self.rps)) / self.median * 100 / 2

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "path": self.path,
            "median_rps": round(self.median, 1),
            "per_round_rps": [round(v, 1) for v in self.rps],
            "spread_pct": round(self.spread_pct, 2),
        }


@dataclass(slots=True)
class Comparison:
    """One enhanced series against its fast-protocol twin."""

    name: str
    enhanced: Series
    fast: Series

    @property
    def gain_pct(self) -> float:
        if self.enhanced.median == 0.0:
            return 0.0
        return (self.fast.median - self.enhanced.median) / self.enhanced.median * 100

    @property
    def inside_spread(self) -> bool:
        """Whether the difference is smaller than the noise it sits in."""
        return abs(self.gain_pct) <= self.enhanced.spread_pct + self.fast.spread_pct

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "enhanced": self.enhanced.to_dict(),
            "fast": self.fast.to_dict(),
            "fast_gain_pct": round(self.gain_pct, 2),
            "inside_spread": self.inside_spread,
        }


def measure(runner: AppRunner, config: WrkConfig) -> list[Comparison]:
    pairs = [
        (
            "no arguments",
            Series("enhanced /enhanced/noargs", "/enhanced/noargs"),
            Series("fast     /fast/noargs", "/fast/noargs"),
        ),
        (
            "one typed path parameter",
            Series("enhanced /enhanced/param/7", "/enhanced/param/7"),
            Series("fast     /fast/param/7", "/fast/param/7"),
        ),
    ]

    # Warm every endpoint before scoring: first-touch costs (thread-local event
    # loops, prepared response paths) belong to nobody's series.
    for _name, a, b in pairs:
        for s in (a, b):
            run_wrk(runner.url(s.path), config)

    for round_index in range(ROUNDS):
        print(f"\n  round {round_index + 1} of {ROUNDS}")
        for _name, a, b in pairs:
            # A then B inside the round, so drift across the run lands in each
            # series' spread rather than in the gap between them.
            for s in (a, b):
                sample = run_wrk(runner.url(s.path), config)
                s.rps.append(sample.rps)
                print(f"    {s.label:<32} {sample.rps:>10,.0f} rps")

    return [Comparison(name, a, b) for name, a, b in pairs]


def report(comparisons: list[Comparison], config: WrkConfig) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)

    lines = [
        "=" * 78,
        "  Native dispatch: enhanced protocol vs fast protocol",
        f"  wrk -t{config.threads} -c{config.connections} -d{config.duration}, "
        f"{ROUNDS} alternating rounds",
        "=" * 78,
        "",
    ]
    for cmp_ in comparisons:
        lines.append(f"{cmp_.name}")
        for s in (cmp_.enhanced, cmp_.fast):
            lines.append(
                f"  {s.label:<32} median {s.median:>10,.0f} rps  "
                f"spread ±{s.spread_pct:.1f}%  "
                f"rounds {[f'{v:,.0f}' for v in s.rps]}"
            )
        verdict = "INSIDE the spread" if cmp_.inside_spread else "outside the spread"
        lines.append(f"  fast protocol: {cmp_.gain_pct:+.1f}% — {verdict}")
        lines.append("")

    text = "\n".join(lines)
    print("\n" + text)

    (LOGS / "bench_native_dispatch_wrk.txt").write_text(text)
    (LOGS / "bench_native_dispatch_wrk.json").write_text(
        json.dumps(
            {
                "wrk_threads": config.threads,
                "wrk_connections": config.connections,
                "wrk_duration": config.duration,
                "rounds": ROUNDS,
                "comparisons": [c.to_dict() for c in comparisons],
            },
            indent=2,
        )
    )
    print(f"  JSON: {LOGS / 'bench_native_dispatch_wrk.json'}")
    print(f"  TXT:  {LOGS / 'bench_native_dispatch_wrk.txt'}")


def main() -> int:
    config = WrkConfig(duration="6s", threads=4, connections=32)
    runner = AppRunner(module_app=APP_SPEC, port=PORT)
    runner.start()
    try:
        comparisons = measure(runner, config)
    finally:
        runner.stop()
    report(comparisons, config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
