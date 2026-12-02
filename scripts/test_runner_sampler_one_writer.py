# hyper-test: unit
"""The RSS sampler's tables are read and written by the event-loop thread only.

What was wrong
--------------
The memory tick ran ``_rss_sampler.sample`` and then the host-lanes foreign
measurement on worker threads (``asyncio.to_thread``). The foreign measurement
ended by summing ``_rss_sampler.live_total_mb()``, a generator over
``self.roots``, while the event loop tracked and untracked files — resizing
that dict. On free-threaded 3.14t the iteration raised ``RuntimeError:
dictionary changed size during iteration`` out of the sampler task and the
whole run crashed after every file had passed.

What this proves
----------------
* the memory tick dispatches to a thread only the two pure reads — the
  process table (``_rss_sampler.reader``) and ``_measure_foreign_live`` —
  and applies the snapshot and writes the totals on the loop thread;
* ``_measure_foreign_live`` reads no sampler table and writes no module
  total: it returns a number;
* ``RssSampler.apply`` applied to a snapshot taken elsewhere records peaks,
  latest values and the live total exactly as ``sample`` does.

Peak RSS: under 100 MB — source inspection and one in-memory snapshot.

Run: uv run hyper-test runner_sampler_one_writer
"""

from __future__ import annotations

import ast
import inspect
import textwrap

from hyperdjango import test_runner
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import ProcessTree, RssSampler


def _to_thread_targets(fn_src: str) -> list[str]:
    """The first argument of every ``asyncio.to_thread(...)`` call, as source."""
    targets: list[str] = []
    for node in ast.walk(ast.parse(textwrap.dedent(fn_src))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "to_thread"
            and node.args
        ):
            targets.append(ast.unparse(node.args[0]))
    return targets


def _sample_memory_source() -> str:
    """The body of the nested ``_sample_memory`` coroutine in ``_async_main``."""
    tree = ast.parse(inspect.getsource(test_runner))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_sample_memory":
            return ast.unparse(node)
    raise AssertionError("_sample_memory not found in the runner")


def check_the_tick_threads_only_pure_reads() -> None:
    targets = _to_thread_targets(_sample_memory_source())
    check(
        "the memory tick threads only the process-table read and the foreign measurement",
        sorted(targets) == ["_measure_foreign_live", "_rss_sampler.reader"],
        f"to_thread targets: {targets}",
    )


def check_the_foreign_measurement_is_pure() -> None:
    src = textwrap.dedent(inspect.getsource(test_runner._measure_foreign_live))
    names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
    check(
        "the foreign measurement reads no sampler table",
        "_rss_sampler" not in names,
        f"names: {sorted(names)}",
    )
    check(
        "and writes no module total",
        "_foreign_live_mb" not in names and "_host_peak_live_mb" not in names,
        f"names: {sorted(names)}",
    )
    tree = ProcessTree(rss_kb={1: 10_240}, parent={1: 0})
    root = test_runner._lane_root[0]
    test_runner._lane_root[0] = None
    try:
        got = test_runner._measure_foreign_live(tree)
    finally:
        test_runner._lane_root[0] = root
    check("with no lane root it measures nothing", got == 0.0, f"got {got}")


def check_apply_matches_sample() -> None:
    tree = ProcessTree(
        rss_kb={100: 51_200, 200: 102_400, 300: 20_480},
        parent={100: 1, 200: 100, 300: 1},
    )
    pulled = RssSampler(reader=lambda: tree)
    pulled.track("a", 100)
    pulled.track("b", 300)
    pulled.sample()

    pushed = RssSampler()
    pushed.track("a", 100)
    pushed.track("b", 300)
    pushed.apply(tree)

    check(
        "apply records the same peaks as sample",
        pushed.peaks == pulled.peaks,
        f"{pushed.peaks} vs {pulled.peaks}",
    )
    check(
        "and the same live total",
        abs(pushed.live_total_mb() - pulled.live_total_mb()) < 1e-9
        and abs(pushed.live_total_mb() - 170.0) < 1e-9,
        f"{pushed.live_total_mb()} vs {pulled.live_total_mb()}",
    )
    check("and keeps the snapshot", pushed.last_tree is tree)


def main() -> int:
    check_the_tick_threads_only_pure_reads()
    check_the_foreign_measurement_is_pure()
    check_apply_matches_sample()
    return finish()


if __name__ == "__main__":
    run_main(main)
