"""In-process cProfile of the order book's three measured paths.

The scaling workloads ``book_fold_batch``, ``book_depth_read`` and ``book_cross_rejudge``
(:mod:`benchmarks.scaling.workloads.book`) say how the paths scale; this
says WHERE a single thread spends its time on them, so a change to the
book's rendering or its fold is sized against a profile before it is
written, and re-profiled after (the platform's profile-driven rule).

Each workload is driven on this thread for at least ``MIN_RUN_SECONDS``
(the same per-thread fixture the scaling harness builds), and the top 25
functions by self time are written out.

Outputs:
  logs/profile_book_cprofile.txt  — per workload: calls, µs per call, top 25

Run: uv run python scripts/profile_book_cprofile.py
     uv run python scripts/profile_book_cprofile.py book_depth_read
"""

import cProfile
import io
import pstats
import sys
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from benchmarks.scaling.workloads.book import (  # noqa: E402
    make_book_cross_rejudge,
    make_book_depth_read,
    make_book_fold_batch,
)

MIN_RUN_SECONDS = 5.0
TOP = 25
OUT = ROOT / "logs" / "profile_book_cprofile.txt"

WORKLOADS: dict[str, Callable[[int], Callable[[int], None]]] = {
    "book_fold_batch": make_book_fold_batch,
    "book_depth_read": make_book_depth_read,
    "book_cross_rejudge": make_book_cross_rejudge,
}


def profile(name: str) -> str:
    work = WORKLOADS[name](0)
    work(0)
    calls = 0
    profiler = cProfile.Profile()
    start = perf_counter()
    profiler.enable()
    while perf_counter() - start < MIN_RUN_SECONDS:
        work(calls)
        calls += 1
    profiler.disable()
    elapsed = perf_counter() - start
    text = io.StringIO()
    pstats.Stats(profiler, stream=text).sort_stats("tottime").print_stats(TOP)
    return (
        f"== {name}: {calls} calls in {elapsed:.2f} s, "
        f"{elapsed / calls * 1e6:.1f} µs per call (profiled) ==\n{text.getvalue()}"
    )


def main() -> None:
    wanted = sys.argv[1:] or list(WORKLOADS)
    OUT.parent.mkdir(exist_ok=True)
    report = "\n".join(profile(name) for name in wanted)
    OUT.write_text(report)
    print(f"→ {OUT}")


if __name__ == "__main__":
    main()
