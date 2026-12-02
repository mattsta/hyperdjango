#!/usr/bin/env python3
"""
Benchmark: json_loads_native (SIMD Zig) vs json.loads (Python stdlib).

Tests with various payload sizes and structures to find where SIMD
parsing provides the most benefit.

Both sides of every comparison go through `_stability.measure`, which sizes the
iteration count from a calibration burst so each run reaches the Stability
Rule's five-second floor, then takes the median of three runs and reports the
jitter. A ratio computed from a run that did not satisfy the rule is printed
with a verdict beside it rather than quoted as a result: the numbers this script
prints are the ones that end up in CLAUDE.md, and they used to come from a
single un-medianed 10,000-iteration run.

Run: uv run python scripts/bench_json_parser.py
"""

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from _stability import Measurement, Stability, measure  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_execute,
    _db_query,
    json_loads_native,
)

#: Parsing a small payload is nanoseconds of work, so the five-second floor
#: needs tens of millions of iterations. The cap keeps that bounded; the rule's
#: million-operation clause is what admits the result when the cap binds.
RULE = Stability(max_ops=20_000_000)


@dataclass(frozen=True, slots=True)
class Comparison:
    """One payload measured on both implementations."""

    name: str
    native: Measurement
    stdlib: Measurement

    @property
    def ratio(self) -> float:
        return (
            self.stdlib.median_ns / self.native.median_ns
            if self.native.median_ns
            else 0.0
        )

    @property
    def is_admissible(self) -> bool:
        return self.native.is_admissible and self.stdlib.is_admissible

    def line(self) -> str:
        verdict = "" if self.is_admissible else "   NOT ADMISSIBLE — do not quote"
        return (
            f"  {self.name:<35} "
            f"{self.native.median_ns:>8.0f} ns ±{self.native.jitter_pct:>4.1f}%  "
            f"{self.stdlib.median_ns:>8.0f} ns ±{self.stdlib.jitter_pct:>4.1f}%  "
            f"{self.ratio:>5.2f}x{verdict}"
        )


def bench(name, json_str) -> Comparison:
    """Measure json_loads_native against json.loads under the Stability Rule."""
    result = Comparison(
        name=name,
        native=measure(f"{name} native", lambda: json_loads_native(json_str), RULE),
        stdlib=measure(f"{name} stdlib", lambda: json.loads(json_str), RULE),
    )
    print(result.line())
    return result


def bench_jsonb_postgres():
    """Benchmark JSONB column reading: native parse vs string + json.loads."""
    user = os.environ.get("USER", "postgres")
    h = _db_configure(f"postgresql://{user}:@localhost:5432/hyperdjango_test", 2)

    _db_execute(h, "DROP TABLE IF EXISTS bench_jsonb", [])
    _db_execute(h, "CREATE TABLE bench_jsonb (id SERIAL PRIMARY KEY, data JSONB)", [])

    # Insert 100 rows of JSONB data
    for i in range(100):
        obj = json.dumps(
            {
                "id": i,
                "name": f"user_{i}",
                "scores": [i * 10, i * 20, i * 30],
                "active": i % 2 == 0,
            }
        )
        _db_execute(h, f"INSERT INTO bench_jsonb (data) VALUES ('{obj}'::jsonb)", [])

    # Benchmark: read all 100 rows (JSONB auto-parsed by pg.zig)
    n_reads = 1000
    start = time.perf_counter_ns()
    for _ in range(n_reads):
        rows = _db_query(h, "SELECT data FROM bench_jsonb", [])
    total_ns = (time.perf_counter_ns() - start) / n_reads

    # Verify data is already parsed
    sample = _db_query(h, "SELECT data FROM bench_jsonb LIMIT 1", [])
    data_type = type(sample[0][0]).__name__

    print(
        f"\n  JSONB 100 rows (auto-parsed to {data_type}): {total_ns:>10.0f} ns/query  ({n_reads * 100 / (total_ns * n_reads / 1e9):>8.0f} rows/sec)"
    )

    _db_execute(h, "DROP TABLE bench_jsonb", [])
    _db_close_pool(h)


def main() -> None:
    print(
        "JSON Parser Benchmark — iterations derived per payload to reach the "
        f"Stability Rule's {RULE.min_seconds:.0f}s floor, median of {RULE.runs} runs"
    )
    print(f"{'':>38} {'native':>14}   {'stdlib':>14}   {'ratio':>5}")
    print("=" * 96)

    comparisons: list[Comparison] = []

    # Small payloads
    comparisons.append(bench('tiny object {"a":1}', '{"a": 1}'))
    comparisons.append(
        bench("small object (3 keys)", '{"name": "Alice", "age": 30, "active": true}')
    )
    comparisons.append(bench("integer", "42"))
    comparisons.append(bench("float", "3.14159265358979"))
    comparisons.append(bench("short string", '"hello world"'))
    comparisons.append(bench("boolean", "true"))
    comparisons.append(bench("null", "null"))

    # Medium payloads
    comparisons.append(
        bench("medium object (10 keys)", json.dumps({f"key_{i}": i for i in range(10)}))
    )
    comparisons.append(bench("array of 10 ints", json.dumps(list(range(10)))))
    comparisons.append(
        bench("array of 10 strings", json.dumps([f"item_{i}" for i in range(10)]))
    )

    # Larger payloads
    comparisons.append(
        bench(
            "large object (50 keys)",
            json.dumps({f"key_{i}": f"value_{i}" for i in range(50)}),
        )
    )
    comparisons.append(bench("array of 100 ints", json.dumps(list(range(100)))))
    comparisons.append(
        bench("nested 3 levels", json.dumps({"a": {"b": {"c": [1, 2, 3]}}}))
    )

    # Real-world-ish
    api_response = json.dumps(
        {
            "users": [
                {
                    "id": i,
                    "name": f"User {i}",
                    "email": f"user{i}@example.com",
                    "scores": [85 + i, 90 + i, 95 + i],
                    "active": i % 2 == 0,
                }
                for i in range(10)
            ],
            "total": 10,
            "page": 1,
        }
    )
    comparisons.append(bench("API response (10 users)", api_response))

    large_api = json.dumps(
        {
            "data": [
                {"id": i, "value": f"v{i}", "meta": {"x": i, "y": i * 2}}
                for i in range(100)
            ],
        }
    )
    comparisons.append(bench("large API (100 items nested)", large_api))

    # Escape-heavy string
    comparisons.append(
        bench(
            "string with escapes", json.dumps({"msg": 'line1\nline2\ttab\r\n"quoted"'})
        )
    )

    # PostgreSQL JSONB benchmark
    bench_jsonb_postgres()

    admissible = [c for c in comparisons if c.is_admissible]
    print("=" * 96)
    if admissible:
        ratios = sorted(c.ratio for c in admissible)
        print(
            f"  Measured range across {len(admissible)} admissible payloads: "
            f"{ratios[0]:.2f}x to {ratios[-1]:.2f}x vs stdlib. Quote THIS range — "
            "a single payload's ratio is not the parser's."
        )
    rejected = [c.name for c in comparisons if not c.is_admissible]
    if rejected:
        print(f"  Not admissible (do not quote): {', '.join(rejected)}")

    print("\nDone.")


if __name__ == "__main__":
    main()
