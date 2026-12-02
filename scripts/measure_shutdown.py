"""
How long does the interpreter take to SHUT DOWN after using the engine?

Found the hard way. A test that does 150ms of rendering work was taking 120
seconds, and the work was not the problem: each worker process finished its
cases and then sat in interpreter finalization until it was killed. Every
short-lived script in this repo pays that — `render_one.py`, `bisect_render.py`,
every gate subprocess — and it is invisible because a process that is slow to
die looks exactly like a process that is slow to work.

This separates the two. A child does a fixed amount of work and then either
returns from `main` (paying finalization) or calls `os._exit` (not paying it).
The difference between the two wall times IS the teardown cost, and attributing
it needs no profiler.

    uv run --no-sync python scripts/measure_shutdown.py
    uv run --no-sync python scripts/measure_shutdown.py --renders 100
    uv run --no-sync python scripts/measure_shutdown.py --stage import

`--stage` says how much to do before exiting, which localises the cost:

    bare      start the interpreter and exit — the floor for any script here
    import    import the native extension
    engine    build a TemplateEngine
    render    render `--renders` templates

A cost that appears at `import` is the extension's module state; one that
appears only at `render` is something a render leaves behind.

Exit code is non-zero when teardown exceeds `--max-seconds`, so this works as
a gate against the stall coming back.
"""

import argparse
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"

STAGES: tuple[str, ...] = (
    "bare",
    "import",
    "engine",
    "render",
    "hf_env",
    "hf_render",
    "both",
)


def run_child(stage: str, renders: int, hard_exit: bool) -> int:
    if stage != "bare":
        sys.path.insert(0, str(BENCH))
        import hyperdjango._hyperdjango_native  # noqa: F401,PLC0415

    if stage in ("engine", "render", "both"):
        from engine_setup import build_engine  # noqa: PLC0415

        engine = build_engine()
        if stage in ("render", "both"):
            for i in range(renders):
                # A distinct source each time so this measures rendering rather
                # than the per-thread compiled-template cache.
                engine.render_string(f"[{{{{ n }}}}]{i}", {"n": i})

    # The REFERENCE side, which the comparison harnesses run beside ours. It
    # is half of every case they measure, so leaving it out of this would
    # attribute its cost to the engine — which is exactly the mistake that made
    # `os._exit` look like a fix for a teardown problem the engine did not have.
    if stage in ("hf_env", "hf_render", "both"):
        from hf_reference import build_hf_environment  # noqa: PLC0415

        env = build_hf_environment()
        if stage in ("hf_render", "both"):
            for i in range(renders):
                env.from_string(f"[{{{{ n }}}}]{i}").render(n=i)

    if hard_exit:
        sys.stdout.flush()
        os._exit(0)
    return 0


@dataclass(frozen=True, slots=True)
class Timing:
    stage: str
    with_teardown: float
    without_teardown: float

    @property
    def teardown(self) -> float:
        return max(0.0, self.with_teardown - self.without_teardown)


def time_child(stage: str, renders: int, hard_exit: bool, repeats: int) -> float:
    """Median wall time of the child, spawn to exit."""
    samples: list[float] = []
    for _ in range(repeats):
        cmd = [
            sys.executable,
            str(HERE / "measure_shutdown.py"),
            "--child",
            "--stage",
            stage,
            "--renders",
            str(renders),
        ]
        if hard_exit:
            cmd.append("--hard-exit")
        began = time.perf_counter()
        subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )
        samples.append(time.perf_counter() - began)
    samples.sort()
    return samples[len(samples) // 2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--renders", type=int, default=50)
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="median over this many spawns, since a single process spawn is noisy",
    )
    parser.add_argument(
        "--stage",
        default=None,
        choices=STAGES,
        help="measure one stage instead of all of them",
    )
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=2.0,
        help="fail when teardown costs more than this",
    )
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--hard-exit", action="store_true")
    args = parser.parse_args()

    if args.child:
        return run_child(args.stage or "render", args.renders, args.hard_exit)

    stages = (args.stage,) if args.stage else STAGES
    print(f"{'stage':<10}{'exit()':>12}{'_exit()':>12}{'teardown':>12}")
    timings: list[Timing] = []
    for stage in stages:
        normal = time_child(stage, args.renders, False, args.repeats)
        hard = time_child(stage, args.renders, True, args.repeats)
        timing = Timing(stage, normal, hard)
        timings.append(timing)
        print(f"{stage:<10}{normal:>11.2f}s{hard:>11.2f}s{timing.teardown:>11.2f}s")

    worst = max(timings, key=lambda t: t.teardown)
    print(f"\n{'=' * 46}")
    print(f"worst teardown: {worst.teardown:.2f}s at stage '{worst.stage}'")
    if worst.teardown > args.max_seconds:
        print(
            f"FAIL: teardown {worst.teardown:.2f}s exceeds "
            f"{args.max_seconds:.2f}s — every short-lived script pays this"
        )
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
