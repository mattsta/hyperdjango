"""The perf ramp: does each of the platform's hot paths get faster with threads?

The platform serves on twenty-four native threads with the GIL off, so the
question that decides whether a change is acceptable is not "how fast is one
call" but "what does aggregate throughput do when the other twenty-three
threads arrive". Those two questions have different answers often enough that
answering the first and assuming the second has produced real regressions here:
a header map that measured fine on one thread and −83 % on twenty-four, and a
query-cache change that looked like a correctness win and cost −89 %.

This package makes that measurement standing infrastructure rather than a
harness someone writes when they remember to:

``core``       the measurement itself — one workload per thread, a calibrated
               batch, alternating sweep directions, medians. Was
               ``scripts/_scaling.py``, which still re-exports it.
``registry``   :class:`~benchmarks.scaling.registry.ScalingWorkload` and the
               one registry they all land in. A workload names the module it
               covers, so the gate can require that every per-request path in
               the platform has one.
``workloads``  one module per area, each registering the smallest slice of a
               real path that can be driven in-process.
``runner``     runs them all at 1/8/24 threads against the machine's own
               control, in rounds, and writes a typed :class:`ScalingRun` JSON.
``compare``    two runs, read across rounds against a base-vs-base noise floor.
               Exits non-zero only when a point lost in EVERY round.
``ledger``     the committed record: ``LEDGER.md`` and ``ledger.json``, every
               workload's verdict, and the deep-dive queue — the paths known
               not to scale, which is the list architecture work is drawn from.

Run it::

    uv run python -m benchmarks.scaling run --label next
    uv run python -m benchmarks.scaling compare base next --floor base_a base_b
    uv run python -m benchmarks.scaling ledger --from logs/scaling/next.json

``uv run hyper bench-scale …`` is the same three commands.
"""

from benchmarks.scaling.core import (
    ScalingPoint,
    ScalingResult,
    at_thread_end,
    measure_control,
    measure_scaling,
    run_once,
)
from benchmarks.scaling.registry import (
    MakeWork,
    ScalingWorkload,
    areas,
    load_all,
    register,
    workloads,
)

__all__ = [
    "MakeWork",
    "ScalingPoint",
    "ScalingResult",
    "ScalingWorkload",
    "areas",
    "at_thread_end",
    "load_all",
    "measure_control",
    "measure_scaling",
    "register",
    "run_once",
    "workloads",
]
