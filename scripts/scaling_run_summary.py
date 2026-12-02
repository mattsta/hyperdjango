#!/usr/bin/env python3
"""Print one scaling run as a compact table, including its collection counts.

``benchmarks.scaling`` prints rates and speedups when it measures. This reads a
written run back and puts the numbers that explain a curve beside it — the
fraction of the control captured, and how many cyclic collections happened
during each point.

The collection count is here because on a free-threaded build every cyclic
collection stops the world: one thread collects and the rest park until it
finishes. That cost is invisible on one thread and grows with the thread
count, so "operations between collections" is the first thing to check when a
workload that allocates scales worse than one that does not — and it is
otherwise buried in the JSON.

Usage:
    uv run python scripts/scaling_run_summary.py release_2d17647
    uv run python scripts/scaling_run_summary.py logs/scaling/next.json
"""

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.runner import load  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label", help="a run label, or a path to its JSON")
    args = parser.parse_args()

    run = load(args.label)
    widest = max(run.threads)
    print(
        f"{run.label} @ {run.commit[:12]}  {run.native_build}  {run.host}  "
        f"{run.measured_at}  load {run.load_average:.2f}"
    )
    control = "  ".join(f"{n}:{v:.2f}x" for n, v in sorted(run.control_speedup.items()))
    print(f"control: {control}")
    header = (
        f"{'workload':<30}{'1t ops/s':>14}{f'{widest}t ops/s':>14}"
        f"{f'{widest}t':>8}{'% ctl':>7}{'colls':>8}{'ops/coll':>12}"
    )
    print(header)
    print("-" * len(header))
    for curve in sorted(
        run.curves, key=lambda c: c.fraction_of_control.get(widest, 0.0)
    ):
        if curve.error:
            print(f"{curve.name:<30}  NOT MEASURED — {curve.error}")
            continue
        collections = curve.collections.get(widest, 0)
        # Operations the workload got through between collections. Infinite
        # (printed as a dash) is best: nothing stopped the world at all.
        per_collection = (
            f"{curve.ops_per_sec[widest] * run.seconds / collections:,.0f}"
            if collections > 0
            else "—"
        )
        print(
            f"{curve.name:<30}"
            f"{curve.ops_per_sec[run.threads[0]]:>14,.0f}"
            f"{curve.ops_per_sec[widest]:>14,.0f}"
            f"{curve.speedup[widest]:>7.2f}x"
            f"{curve.fraction_of_control[widest] * 100:>6.0f}%"
            f"{collections:>8,}"
            f"{per_collection:>12}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
