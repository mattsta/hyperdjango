"""
One process rendering flat out, for the process fan-out measurement.

Independent processes share no interpreter state at all — no allocator, no
reference counts, no per-thread caches. Threads share all of it, and under
free-threaded CPython the difference between the two is the difference between
"HyperDjango does not scale" and "this interpreter has a ceiling". Measuring
both is the only way to say which.

Runs EITHER engine, on the same templates and the same input shape, so the two
sides of the comparison differ in the engine and nothing else.

Each worker times its own window and reports the count with the elapsed
seconds. Interpreter startup, engine construction and template compilation all
happen before the clock starts, because a fan-out figure that includes N
interpreter startups measures process creation, not rendering.

    python -m benchmarks.chat_templates._proc_worker \
        --engine hyperdjango --shape multiturn_8 --templates a,b --seconds 2
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_compile,
    _template_render,
)
from measure_threads import deep_private  # noqa: E402
from probe_compat import context_for  # noqa: E402

CORPUS = HERE / "templates_top"

BATCH = 50


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("hyperdjango", "jinja2"), required=True)
    parser.add_argument(
        "--shape", required=True, help="fixture name from conversations.py"
    )
    parser.add_argument(
        "--templates", required=True, help="comma-separated template stems"
    )
    parser.add_argument("--seconds", type=float, default=2.0)
    args = parser.parse_args()

    names = [n for n in args.templates.split(",") if n]
    sources = [(CORPUS / f"{n}.jinja").read_text(encoding="utf-8") for n in names]
    ctx = context_for(fixture_by_name(args.shape))

    if args.engine == "hyperdjango":
        engine = build_engine()
        # The warm render installs this process's render configuration; the
        # loop below calls the native entry point directly and would otherwise
        # run with the defaults.
        engine.render_string("warm", {})
        render_ctx = deep_private(dict(engine._globals) | dict(ctx))
        handles = [_template_compile(s, "<proc>") for s in sources]
        for handle in handles:
            _template_render(handle, render_ctx)

        def render(i: int) -> None:
            _template_render(handles[i], render_ctx)
    else:
        env = build_hf_environment()
        templates = [env.from_string(s) for s in sources]
        local_ctx = deep_private(dict(ctx))
        for tmpl in templates:
            tmpl.render(**local_ctx)

        def render(i: int) -> None:
            templates[i].render(**local_ctx)

    count = len(sources)
    index = 0
    renders = 0
    # The clock starts AFTER every allocation this worker will make.
    started = time.perf_counter()
    deadline = started + args.seconds
    while time.perf_counter() < deadline:
        for _ in range(BATCH):
            render(index % count)
            index += 1
        renders += BATCH
    elapsed = time.perf_counter() - started

    # Count and window, so the parent sums throughput rather than dividing a
    # total by a wall-clock that includes every worker's startup.
    print(f"{renders} {elapsed:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
