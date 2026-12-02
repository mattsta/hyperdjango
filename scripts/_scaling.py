"""The thread-scaling measurement core, re-exported from its package home.

The implementation moved to ``benchmarks/scaling/core.py`` when the one-off
harnesses that used it grew a registry, a runner and a committed ledger: a
measurement discipline that has to answer "did anything get worse" across a
release belongs beside the workloads it runs, not in the scripts directory
next to the programs that happen to call it.

This module stays because a dozen ``scripts/test_*.py`` and ``scripts/bench_*``
programs import ``_scaling`` after putting ``scripts/`` on ``sys.path``, and
splitting the harness in two so those could keep their spelling would be the
opposite of the point. There is one implementation; this is a name for it.

New code should import from the package::

    from benchmarks.scaling.core import measure_control, measure_scaling

or, better, register a workload (``benchmarks/scaling/workloads/``) so the
runner measures it every release and the ledger records whether it scales.
"""

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    # The benchmarks package is not installed — it ships only in a source
    # checkout — so a program run as `python scripts/x.py` (whose sys.path[0]
    # is scripts/) needs the repository root before this import resolves.
    sys.path.insert(0, _ROOT)

from benchmarks.scaling.core import (  # noqa: E402  (after the sys.path fix)
    ScalingPoint,
    ScalingResult,
    measure_control,
    measure_scaling,
    run_once,
)

__all__ = [
    "ScalingPoint",
    "ScalingResult",
    "measure_control",
    "measure_scaling",
    "run_once",
]
