"""Register the chat-template engine comparison with the unified benchmark
registry, so a template run archives and charts beside the HTTP and WebSocket
suites — one instrument, one history, one page.

Everything it measures goes into the suite: the summary view states the result,
the sweeps carry input shape, thread count and output size, and the per-template
drill-down is itself a sweep over template names. Nothing is written to a
side-channel file for a second tool to read, because a second tool is how two
views of the same run start disagreeing.

    uv run python -m benchmarks.core.runner --suite templates
    uv run python -m benchmarks.core.runner --suite templates --quick
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from measure import SCENARIOS, measure_corpus  # noqa: E402
from measure_processes import measure_process_comparison  # noqa: E402
from measure_threads import measure_scaling_comparison  # noqa: E402
from suite import build_template_suite  # noqa: E402

from benchmarks.core.registry import register  # noqa: E402


def _interpreter() -> str:
    build = "free-threaded" if not sys._is_gil_enabled() else "GIL"
    return f"CPython {platform.python_version()} ({build})"


@register(
    "templates",
    "Chat templates",
    "hyperdjango's native template engine vs Jinja2 across model chat "
    "templates, input shapes and thread counts",
)
def run_templates(
    quick: bool = False, limit: int = 0, threads: str = "", **opts
) -> dict:
    counts = (
        tuple(int(x) for x in threads.split(","))
        if threads
        else ((1, 2, 4) if quick else (1, 2, 4, 8))
    )
    corpus = measure_corpus(
        limit=limit or (40 if quick else 0),
        min_seconds=0.02 if quick else 0.05,
        repeats=2 if quick else 3,
    )
    summaries = [
        corpus.summarize(
            scenario,
            skipped=len(corpus.excluded)
            + (
                len({m.template for m in corpus.measurements})
                - len(corpus.for_scenario(scenario.key))
            ),
        )
        for scenario in SCENARIOS
    ]
    summaries = [s for s in summaries if s.templates]

    scaling = measure_scaling_comparison(
        threads=counts,
        seconds=0.4 if quick else 1.0,
        repeats=2 if quick else 3,
    )

    # Process fan-out is what a serving fleet runs, and it is also the control
    # on the thread numbers: processes share no interpreter state, so where
    # they scale further the remaining ceiling is not the engine's.
    procs = measure_process_comparison(
        workers=counts,
        seconds=0.4 if quick else 1.0,
    )

    measured = len({m.template for m in corpus.measurements})
    print(
        f"[templates] {measured} templates x {len(summaries)} shapes, "
        f"{len(corpus.measurements)} measured pairs, "
        f"{len(corpus.excluded)} templates excluded"
    )

    return build_template_suite(corpus, summaries, scaling, _interpreter(), procs)
