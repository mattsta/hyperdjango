"""Single-thread per-value decode cost of TIMETZ, INTERVAL and CIDR columns.

Direction only, not a scaling measurement: each query returns ``ROWS`` values
of one type through ``_db_query``, and the same query over an ``int4`` column
is the floor it is read against — the round trip, the row loop and the tuple
building are in both, so the difference divided by the row count is what one
value of the type costs the decoder.

The query needs no table: every value is a literal expanded by
``generate_series``, so the script reads nothing and writes nothing on the
database it is pointed at.

Run: DATABASE_URL=postgresql://localhost/postgres \
         uv run python scripts/bench_db_decode_native_types.py

Writes ``logs/bench_db_decode_native_types.json`` and prints the table.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import _db_close_pool, _db_configure, _db_query

from hyperdjango.native import build_mode

LOGS = Path(__file__).resolve().parent.parent / "logs"

#: Values per query: enough that the per-query round trip is a small share of
#: each measurement.
ROWS = 2000
#: Queries per timed run, and timed runs per shape (the median is reported).
ITERS = 100
RUNS = 5

#: (label, SQL expression producing one value per generated row).
SHAPES: list[tuple[str, str]] = [
    ("int4 (floor)", "g::int4"),
    ("timetz +05:30", "'12:34:56.789+05:30'::timetz"),
    ("timetz -08", "'01:02:03-08'::timetz"),
    ("timetz +00", "'23:59:59+00'::timetz"),
    ("interval", "make_interval(0, 1, 0, 2, 3, 4, 5.000006)"),
    ("cidr v4 /24", "'192.168.1.0/24'::cidr"),
    ("cidr v4 /32", "'10.1.2.3/32'::cidr"),
    ("cidr v6 /48", "'2001:db8:1::/48'::cidr"),
    ("inet v4", "'192.168.1.5'::inet"),
]


@dataclass(frozen=True, slots=True)
class ShapeResult:
    label: str
    median_query_us: float
    per_value_ns: float


def _time_shape(handle: int, expr: str) -> float:
    sql = f"SELECT {expr} FROM generate_series(1, {ROWS}) g"
    _db_query(handle, sql, [])  # warm: prepared statement, caches
    samples: list[float] = []
    for _ in range(RUNS):
        start = time.perf_counter_ns()
        for _ in range(ITERS):
            _db_query(handle, sql, [])
        samples.append((time.perf_counter_ns() - start) / ITERS)
    return statistics.median(samples)


def main() -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL names no database", file=sys.stderr)
        return 2
    LOGS.mkdir(parents=True, exist_ok=True)
    handle = _db_configure(url, 4, 10_000, 0, None, None, 0, None)
    try:
        timings = [(label, _time_shape(handle, expr)) for label, expr in SHAPES]
    finally:
        _db_close_pool(handle)
    floor_ns = timings[0][1]
    results = [
        ShapeResult(
            label=label,
            median_query_us=ns / 1000.0,
            per_value_ns=(ns - floor_ns) / ROWS,
        )
        for label, ns in timings
    ]
    print(f"native build: {build_mode}   rows/query: {ROWS}")
    print(f"{'shape':<16} {'query µs':>10} {'per value ns (over int4)':>26}")
    for r in results:
        print(f"{r.label:<16} {r.median_query_us:>10.1f} {r.per_value_ns:>26.1f}")
    out = LOGS / "bench_db_decode_native_types.json"
    out.write_text(
        json.dumps(
            {
                "build": build_mode,
                "rows": ROWS,
                "results": [asdict(r) for r in results],
            },
            indent=2,
        )
    )
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
