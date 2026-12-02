#!/usr/bin/env python3
"""Throughput of the in-memory task queue.

Measures, each as the median of several runs of at least MIN_RUN_SECONDS:

  memory_enqueue_execute  — TaskQueue(workers=4): enqueue N cheap tasks, wait
                            for every result. Tasks per second.
  memory_fire_forget      — enqueue into a queue that is not started. Enqueues
                            per second (the pure enqueue path).

Durable work is the job engine's, measured by its own bench
(``hyper jobs bench``).

``--base PATH`` loads ``hyperdjango/tasks.py`` from another file (for example
``git show <rev>:hyperdjango/tasks.py`` written to a scratch path) and runs the
two in-memory scenarios against it too, so a change to the queue is judged
against the code it replaced in the same process on the same host.

Writes logs/bench_task_queue_paths.json and prints a table.

Usage:
    uv run python scripts/bench_task_queue_paths.py [--base PATH]
"""

import argparse
import importlib.util
import json
import statistics
import sys
import time
from pathlib import Path
from types import ModuleType

from hyperdjango import tasks as current_tasks

LOGS = Path(__file__).resolve().parent.parent / "logs"
MIN_RUN_SECONDS = 2.0
RUNS = 5


def cheap(x: int) -> int:
    return x + 1


def _timed_runs(run_once, floor: int) -> tuple[float, int]:
    """Median ops/s over RUNS runs, each sized to reach MIN_RUN_SECONDS."""
    n = floor
    while True:
        t0 = time.perf_counter()
        run_once(n)
        took = time.perf_counter() - t0
        if took >= MIN_RUN_SECONDS or n >= 2_000_000:
            break
        n = int(n * max(2.0, MIN_RUN_SECONDS / max(took, 1e-6)))
    rates = []
    for _ in range(RUNS):
        t0 = time.perf_counter()
        run_once(n)
        rates.append(n / (time.perf_counter() - t0))
    return statistics.median(rates), n


def memory_enqueue_execute(mod: ModuleType) -> tuple[float, int]:
    def run_once(n: int) -> None:
        q = mod.TaskQueue(workers=4, max_queue_size=n + 10)
        q.start()
        handles = [q.enqueue(cheap, i) for i in range(n)]
        for h in handles:
            h.result(timeout=60)
        q.stop(drain=False)

    return _timed_runs(run_once, 5_000)


def memory_fire_forget(mod: ModuleType) -> tuple[float, int]:
    def run_once(n: int) -> None:
        q = mod.TaskQueue(workers=1, max_queue_size=n + 10)
        for i in range(n):
            q.enqueue(cheap, i)

    return _timed_runs(run_once, 20_000)


def load_base(path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location("hyperdjango_tasks_base", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="")
    args = parser.parse_args()

    results: dict[str, float] = {}
    modules: list[tuple[str, ModuleType]] = [("current", current_tasks)]
    if args.base:
        modules.append(("base", load_base(args.base)))
    for label, mod in modules:
        rate, n = memory_enqueue_execute(mod)
        results[f"{label}_memory_enqueue_execute_per_s"] = rate
        results[f"{label}_memory_enqueue_execute_n"] = float(n)
        rate, n = memory_fire_forget(mod)
        results[f"{label}_memory_fire_forget_per_s"] = rate
        results[f"{label}_memory_fire_forget_n"] = float(n)

    LOGS.mkdir(exist_ok=True)
    out = LOGS / "bench_task_queue_paths.json"
    out.write_text(json.dumps(results, indent=2, sort_keys=True))
    for key in sorted(results):
        print(f"{key:48s} {results[key]:>14,.1f}")
    print(f"→ {out}")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
