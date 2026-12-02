"""
Threads versus processes: is the render ceiling in the process, or the machine?

Render throughput peaks at three threads and declines, while a pure-arithmetic
control on the same harness climbs to seven. Both template engines show the
identical shape despite sharing no code, so the cause is below both — but
"below both" has two very different answers:

  * something shared inside ONE interpreter (an allocator structure, a
    refcount, an interpreter-wide table), which is ours to fix or work around
  * a property of the machine (cores, memory bandwidth, cache), which is not

Independent processes share no interpreter state at all. If N processes scale
where N threads do not, the ceiling is in-process. If they plateau together,
the machine is saturated and the thread numbers were never the problem.

Each worker is a fresh interpreter rendering the same template for the same
wall-clock window, so the only difference between the two modes is what the
workers share.

Usage:
    uv run --no-sync python scripts/bench_render_processes.py
    uv run --no-sync python scripts/bench_render_processes.py --workers 1,2,4,8
"""

import argparse
import contextlib
import gc
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parent / "benchmarks" / "chat_templates" / "templates_top"

# Runs inside each child process. Kept as a module-level constant rather than a
# generated string so it is readable, greppable, and can be run by hand.
WORKER = HERE / "_render_worker.py"


@dataclass(frozen=True, slots=True)
class Point:
    workers: int
    renders: int
    seconds: float
    # Cyclic collections during the run. Only meaningful for the thread side:
    # a collection there stops every thread at once, while each process
    # collects alone. It is the leading explanation for a threads/processes
    # gap, so it is reported next to the gap rather than left to be discovered.
    collections: int = 0

    @property
    def per_sec(self) -> float:
        return self.renders / self.seconds if self.seconds > 0 else 0.0

    @property
    def renders_per_collection(self) -> float:
        if self.collections <= 0:
            return float("inf")
        return self.renders / self.collections


def run_processes(workers: int, seconds: float, template: str) -> Point:
    """N independent interpreters, each rendering for `seconds`."""
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(WORKER),
                "--seconds",
                str(seconds),
                "--template",
                template,
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(workers)
    ]
    started = time.perf_counter()
    total = 0
    for proc in procs:
        out, _ = proc.communicate()
        with contextlib.suppress(ValueError, IndexError):
            total += int(out.strip().splitlines()[-1])
    return Point(workers, total, time.perf_counter() - started)


def run_threads(workers: int, seconds: float, template: str) -> Point:
    """N threads in ONE interpreter, rendering the same way."""
    from hyperdjango._hyperdjango_native import (  # noqa: PLC0415
        _pin_object,
        _template_alias,
        _template_compile,
        _template_render,
    )

    from hyperdjango.templating import TemplateEngine  # noqa: PLC0415

    sys.path.insert(0, str(HERE))
    from _render_worker import build_context, load_source  # noqa: PLC0415

    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    engine.render_string("warm", {})
    owner = _template_compile(load_source(template), "<proc-bench>")
    _pin_object(owner)

    counts = [0] * workers
    deadline = time.monotonic() + seconds

    def worker(index: int) -> None:
        # Undefined mode, the sandbox, autoescape, the safety limits, the
        # delimiters and the loader are applied per render into THREAD-LOCAL
        # state, and get there only through the engine. The loop below calls
        # `_template_render` directly, so a worker that has not rendered
        # through the engine once holds the defaults for all of them and
        # measures a configuration nothing else here validates. Block trimming
        # is the exception: it is compiled in, and travels with the template.
        # See `scripts/test_render_thread_config.py`.
        engine.render_string("warm", {})
        handle = _template_alias(owner)
        ctx = build_context(dict(engine._globals))
        render = _template_render
        n = 0
        while time.monotonic() < deadline:
            for _ in range(50):
                render(handle, ctx)
            n += 50
        counts[index] = n

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    before = sum(stat["collections"] for stat in gc.get_stats())
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - started
    after = sum(stat["collections"] for stat in gc.get_stats())
    return Point(workers, sum(counts), elapsed, after - before)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", default="1,2,3,4,6,8")
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--template", default="Qwen_Qwen3-4B-Instruct-2507")
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="measurements per point; the spread is printed so "
        "a gap can be read against the harness's own noise",
    )
    args = parser.parse_args()
    counts = [int(x) for x in args.workers.split(",")]

    print(
        f"template={args.template}  {args.seconds}s per point  {args.repeats} repeats\n"
    )
    print(
        f"{'workers':<9}{'threads rend/s':>16}{'spread':>8}{'speedup':>9}"
        f"{'rend/gc':>10}"
        f"{'processes rend/s':>18}{'spread':>8}{'speedup':>9}"
    )

    def sample(fn, n: int) -> tuple[float, float, float]:
        """Median rate, relative spread, and renders per collection.

        The spread makes noise visible rather than assumed; the collection rate
        makes stop-the-world pauses visible in the same way.
        """
        points = [fn(n, args.seconds, args.template) for _ in range(args.repeats)]
        rates = sorted(p.per_sec for p in points)
        median = rates[len(rates) // 2]
        spread = (rates[-1] - rates[0]) / median if median else 0.0
        per_gc = sorted(p.renders_per_collection for p in points)
        return median, spread, per_gc[len(per_gc) // 2]

    def gc_column(per_gc: float) -> str:
        return "none" if per_gc == float("inf") else f"{per_gc:,.0f}"

    thread_base = 0.0
    process_base = 0.0
    for n in counts:
        t_rate, t_spread, t_gc = sample(run_threads, n)
        p_rate, p_spread, _ = sample(run_processes, n)
        if n == counts[0]:
            thread_base = t_rate
            process_base = p_rate
        t_speed = t_rate / thread_base if thread_base else 0.0
        p_speed = p_rate / process_base if process_base else 0.0
        print(
            f"{n:<9}{t_rate:>16,.0f}{t_spread:>7.1%}{t_speed:>8.2f}x"
            f"{gc_column(t_gc):>10}"
            f"{p_rate:>18,.0f}{p_spread:>7.1%}{p_speed:>8.2f}x"
        )

    print(
        "\nProcess timings INCLUDE interpreter startup, so their rates are "
        "understated;\nthe thread/process comparison is conservative in the "
        "direction that matters."
    )

    print(
        "\nProcesses scaling where threads do not means the ceiling is inside "
        "the\ninterpreter. Both plateauing together means the machine is "
        "saturated and\nthe thread numbers were never the story."
    )

    print(
        "\nrend/gc counts renders between cyclic collections on the THREAD "
        "side. Each\ncollection stops every thread at once, so a low figure "
        "here is a direct\nexplanation for a threads/processes gap — the "
        "processes each collect alone."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
