#!/usr/bin/env python3
"""cProfile of the gateway's in-process relay path (the ``gw_stream_relay``
scaling workload's call), top functions by self time.

Usage:
    uv run python scripts/profile_gateway_relay_cprofile.py [calls]

Writes the report to ``logs/profile_gateway_relay.txt`` and prints its path.
"""

import cProfile
import pstats
import sys
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.scaling.workloads.gateway import make_gw_stream_relay  # noqa: E402

TOP = 25


def main() -> None:
    calls = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    work = make_gw_stream_relay(0)
    for i in range(50):
        work(i)
    profiler = cProfile.Profile()
    profiler.enable()
    for i in range(calls):
        work(i)
    profiler.disable()
    out = StringIO()
    stats = pstats.Stats(profiler, stream=out)
    stats.sort_stats("tottime").print_stats(TOP)
    target = Path("logs") / "profile_gateway_relay.txt"
    target.parent.mkdir(exist_ok=True)
    target.write_text(out.getvalue())
    print(f"→ {target.resolve()}")


if __name__ == "__main__":
    main()
