#!/usr/bin/env python3
"""Hold one registered scaling workload at width, for a native sampler.

``benchmarks.scaling run`` measures the control curve before every workload
and alternates thread counts, so a ``sample <pid>`` taken against it mostly
catches the control loop. When a row does not scale and its hot path is native,
the question is WHERE the threads wait, and that needs the workload alone,
at one width, for long enough to sample. This does exactly that: it prints its
pid and the phase boundaries, then runs ``make_work`` on N threads for S
seconds, the same per-thread closures the runner builds.

Usage:
    uv run python scripts/hold_scaling_workload.py json_dumps_datetime_heavy --threads 24 --seconds 60
    sample <pid> 30 -file logs/<name>.txt
"""

import argparse
import os
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ is repository-only, so the root goes on the path first.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.registry import workloads  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("workload", help="a registered workload name")
    parser.add_argument("--threads", type=int, default=24)
    parser.add_argument("--seconds", type=float, default=60.0)
    args = parser.parse_args()

    (workload,) = workloads(only=(args.workload,), with_database=True)
    works = [workload.make_work(index) for index in range(args.threads)]
    stop = threading.Event()
    counts = [0] * args.threads

    def drive(index: int) -> None:
        work = works[index]
        done = 0
        while not stop.is_set():
            work(done)
            done += 1
        counts[index] = done

    threads = [
        threading.Thread(target=drive, args=(i,), daemon=True)
        for i in range(args.threads)
    ]
    print(
        f"pid {os.getpid()}: holding {workload.name} on {args.threads} threads for {args.seconds}s",
        flush=True,
    )
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    time.sleep(args.seconds)
    stop.set()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - started
    total = sum(counts) * workload.ops_per_call
    print(f"{total / elapsed:,.0f} ops/s across {args.threads} threads", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
