"""In-process cProfile of the marketplace usage report's timing work.

The ``timing_ingest_append`` scaling row (``benchmarks/scaling``) measures
one call of: validate the router's timing block (``attempt_report``), build
the fact row (``timing_row``) and append it to the shared background-only
``BatchWriter``. The spec's budget for that path is 5 µs
(``10_performance_analytics_spec.md`` §9). This profiles exactly the row's
work function on one thread, so a change to the path is sized against the
profile before it is written and proven by it after.

Stability rule (matches the sibling profilers): every run >= 5 s wall time,
at least 3 runs, median µs/op reported with the spread visible.

Outputs:
  logs/profile_timing_ingest_cprofile.prof  — pstats binary dump (last run)
  logs/profile_timing_ingest_cprofile.txt   — µs/op per run + top-30 by self
                                              and cumulative time

Run: uv run python scripts/profile_timing_ingest_cprofile.py
"""

import cProfile
import io
import pstats
import statistics
import time
from pathlib import Path

from benchmarks.scaling.workloads.analytics import make_timing_ingest_append

LOGS = Path(__file__).resolve().parent.parent / "logs"
MIN_RUN_SECONDS = 5.0
MULTI_RUN = 3
CALIBRATION_OPS = 20_000


def _ops_for_min_run() -> int:
    work = make_timing_ingest_append(0)
    start = time.perf_counter()
    for i in range(CALIBRATION_OPS):
        work(i)
    per_op = (time.perf_counter() - start) / CALIBRATION_OPS
    return max(CALIBRATION_OPS, int(MIN_RUN_SECONDS / per_op))


def main() -> None:
    LOGS.mkdir(exist_ok=True)
    ops = _ops_for_min_run()
    lines: list[str] = [f"timing_ingest_append: {ops} ops per run"]

    # Plain timing first (no profiler overhead): the µs/op the row reports.
    plain: list[float] = []
    for run in range(MULTI_RUN):
        work = make_timing_ingest_append(run)
        start = time.perf_counter()
        for i in range(ops):
            work(i)
        plain.append((time.perf_counter() - start) / ops * 1e6)
    spread = (max(plain) - min(plain)) / statistics.median(plain) * 100
    lines.append(
        "plain µs/op: "
        + ", ".join(f"{v:.2f}" for v in plain)
        + f"  median {statistics.median(plain):.2f}  spread {spread:.1f}%"
    )

    profiler = cProfile.Profile()
    work = make_timing_ingest_append(MULTI_RUN)
    profile_ops = max(CALIBRATION_OPS, ops // 4)
    profiler.enable()
    for i in range(profile_ops):
        work(i)
    profiler.disable()
    profiler.dump_stats(LOGS / "profile_timing_ingest_cprofile.prof")

    for order in ("tottime", "cumulative"):
        buffer = io.StringIO()
        stats = pstats.Stats(profiler, stream=buffer)
        stats.sort_stats(order).print_stats(30)
        lines.append(f"\n── top 30 by {order} ({profile_ops} ops) ──")
        lines.append(buffer.getvalue())

    out = LOGS / "profile_timing_ingest_cprofile.txt"
    out.write_text("\n".join(lines))
    print(lines[0])
    print(lines[1])
    print(f"report: {out}")


if __name__ == "__main__":
    main()
