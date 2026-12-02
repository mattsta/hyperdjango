"""
Microbench for the per-query observation path (`_record_query_stats`).

Every query method takes a fast path that skips this entirely when no
consumer is active, so this measures what a deployment with telemetry ON
pays per query — the cost that must stay in the noise when the observation
path gains work (a statement-kind label, a slow-query counter).

Modes:

    disabled          telemetry off: the whole body is branch-and-return
    enabled_short     a short SELECT, the shape most queries have
    enabled_long      a 2 KB pretty-printed SELECT, worst case for any
                      per-call parsing of the statement text
    enabled_write     an INSERT, so a second statement kind is exercised
    kind_only         just the statement-kind derivation, isolated

Each mode runs 200k iterations x median-of-5. Writes structured output to
`logs/bench_query_stats_recording.json` so two runs can be diffed.

Run:
    uv run python scripts/bench_query_stats_recording.py
"""

import json
import statistics
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from hyperdjango.database import _query_kind, _record_query_stats
from hyperdjango.telemetry import disable, enable

ITERATIONS = 200_000
RUNS = 5

SHORT_SELECT = "SELECT id, title FROM books WHERE author_id = $1 LIMIT 20"
LONG_SELECT = (
    "\n    SELECT\n"
    + "".join(f"        b.col_{i},\n" for i in range(60))
    + "        b.id\n    FROM books b\n    WHERE b.author_id = $1\n"
)
INSERT = "INSERT INTO books (title, author_id) VALUES ($1, $2) RETURNING id"


@dataclass(slots=True)
class ModeResult:
    """One measured mode: the median of RUNS timings, in nanoseconds per op."""

    name: str
    ns_per_op: float
    runs_ns_per_op: list[float]


def _time_record(sql: str) -> float:
    record = _record_query_stats
    monotonic = time.monotonic_ns
    start_ns = monotonic()
    t0 = time.perf_counter_ns()
    for _ in range(ITERATIONS):
        record(sql, start_ns)
    return (time.perf_counter_ns() - t0) / ITERATIONS


def _time_kind(sql: str) -> float:
    kind = _query_kind
    t0 = time.perf_counter_ns()
    for _ in range(ITERATIONS):
        kind(sql)
    return (time.perf_counter_ns() - t0) / ITERATIONS


def _measure(name: str, fn, arg) -> ModeResult:
    runs = [fn(arg) for _ in range(RUNS)]
    return ModeResult(name=name, ns_per_op=statistics.median(runs), runs_ns_per_op=runs)


def main() -> int:
    results: list[ModeResult] = []

    disable()
    results.append(_measure("disabled", _time_record, SHORT_SELECT))

    enable()
    try:
        results.append(_measure("enabled_short", _time_record, SHORT_SELECT))
        results.append(_measure("enabled_long", _time_record, LONG_SELECT))
        results.append(_measure("enabled_write", _time_record, INSERT))
        results.append(_measure("kind_only", _time_kind, SHORT_SELECT))
    finally:
        disable()

    print(f"{'mode':<16} {'ns/op':>10}")
    for r in results:
        print(f"{r.name:<16} {r.ns_per_op:>10.1f}")

    out = Path("logs/bench_query_stats_recording.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "iterations": ITERATIONS,
                "runs": RUNS,
                "modes": [asdict(r) for r in results],
            },
            indent=2,
        )
    )
    print(f"\n→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
