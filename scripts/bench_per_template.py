"""
Is EVERY template faster than Jinja2, or only the average?

`bench_stages.py` reports one render figure and one compile figure for the
corpus. An average hides the template that is slower, and the template that is
slower is the one a user will report. This measures each template on its own
and ranks them by ratio, so "faster than Jinja2" becomes a claim about every
one of them rather than about their mean.

    uv run --no-sync python scripts/bench_per_template.py
    uv run --no-sync python scripts/bench_per_template.py --min-ratio 1.0
    uv run --no-sync python scripts/bench_per_template.py --limit 40

Correctness is a GATE, not a column: a template whose two engines disagree is
excluded and counted, because a faster engine that renders a different prompt
is not faster at the job. The same rule `bench_chat_templates.py` applies to
the corpus as a whole is applied per template here.

Iterations are calibrated per template so every measurement spans at least
`--min-seconds`, and each is the median of `--repeats` runs with the spread
printed — a corpus template renders in tens of microseconds and a fixed
iteration count would measure timer noise on the fast ones and take minutes on
the slow ones.

Exit code is non-zero when any template is slower than Jinja2 by more than
`--min-ratio`, so this works as the gate for D7 and D8 in the project goals.
"""

import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from hyperdjango._hyperdjango_native import _template_compile, _template_render

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
CORPUS = BENCH / "templates_top"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template as compile_hf  # noqa: E402
from hf_reference import render as render_hf  # noqa: E402
from probe_compat import context_for  # noqa: E402

# Tried in order until one renders in BOTH engines. No single input is accepted
# by every template, and benchmarking a template on an input it rejects measures
# the raise path rather than the render path.
#
# Ordinary conversations first, so a template that takes one is timed on
# representative work rather than on an edge case. The list-content and
# empty-system entries are last and exist so that templates which accept
# NOTHING else are still measured — two of the corpus read
# `content[0]["text"]` unconditionally and were reported unmeasurable.
FIXTURES: tuple[str, ...] = (
    "plain_1",
    "plain_alt_8",
    "simple",
    "multiturn_8",
    "tools",
    "tools_all_list_content",
    "multimodal",
    "empty_system_with_tools",
)


@dataclass(frozen=True, slots=True)
class Timing:
    """One measurement: median seconds per operation, and the spread."""

    seconds: float
    spread: float

    @property
    def micros(self) -> float:
        return self.seconds * 1e6


@dataclass(frozen=True, slots=True)
class Row:
    """One template, both engines, both stages."""

    name: str
    fixture: str
    hd_render: Timing
    hf_render: Timing
    hd_compile: Timing
    hf_compile: Timing

    @property
    def render_ratio(self) -> float:
        return (
            self.hf_render.seconds / self.hd_render.seconds
            if self.hd_render.seconds
            else 0.0
        )

    @property
    def compile_ratio(self) -> float:
        return (
            self.hf_compile.seconds / self.hd_compile.seconds
            if self.hd_compile.seconds
            else 0.0
        )


def time_op(op, min_seconds: float, repeats: int) -> Timing:
    """Median seconds per call, over `repeats` calibrated runs.

    Calibrated rather than fixed: these operations span two orders of magnitude
    across the corpus, and one iteration count cannot serve both ends without
    either measuring timer noise or taking minutes.
    """
    op()  # warm: first call populates lazily-built state
    started = perf_counter()
    op()
    single = max(perf_counter() - started, 1e-9)
    iterations = max(int(min_seconds / single), 1)

    samples: list[float] = []
    for _ in range(repeats):
        started = perf_counter()
        for _ in range(iterations):
            op()
        samples.append((perf_counter() - started) / iterations)
    samples.sort()
    median = samples[len(samples) // 2]
    spread = (samples[-1] - samples[0]) / median if median else 0.0
    return Timing(median, spread)


# One engine per WORKER PROCESS, built on first use. An engine is not
# picklable and must not be, so it is not sent — each process builds its own,
# once, and every template that process measures reuses it.
_ENGINE = None


def _worker_engine():
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = build_engine()
        _ENGINE.render_string("warm", {})
    return _ENGINE


def measure_one(
    path_str: str, min_seconds: float, repeats: int
) -> tuple[Row | None, str]:
    """Time one template in THIS process. The unit of parallel work.

    Module-level and taking only picklable arguments, because it crosses a
    process boundary. Separate processes rather than threads: this is a
    measurement, and two measurements in one interpreter share an allocator, a
    collector and a set of per-thread caches that each perturbs the other's
    timings. Separate interpreters share none of it.
    """
    return measure(Path(path_str), _worker_engine(), min_seconds, repeats)


def measure(
    path: Path, engine, min_seconds: float, repeats: int
) -> tuple[Row | None, str]:
    """Time one template, or say why it could not be timed."""
    source = path.read_text(encoding="utf-8")
    try:
        hf_template = compile_hf(source)
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        return None, f"reference will not compile: {type(exc).__name__}"

    for fixture_name in FIXTURES:
        fixture_ctx = dict(context_for(fixture_by_name(fixture_name)))
        ours_ctx = dict(engine._globals)
        ours_ctx.update(fixture_ctx)
        try:
            expected = render_hf(hf_template, **dict(fixture_ctx))
            capsule = _template_compile(source, str(path))
            got = _template_render(capsule, dict(ours_ctx))
        except Exception:  # noqa: BLE001 - try the next fixture
            continue
        actual = got.decode("utf-8") if isinstance(got, bytes) else got
        if actual != expected:
            # Correctness is a gate. A faster engine that renders a different
            # prompt is not faster at the job, it is doing a different job.
            return None, f"outputs differ on {fixture_name}"

        return Row(
            name=path.stem,
            fixture=fixture_name,
            hd_render=time_op(
                lambda: _template_render(capsule, dict(ours_ctx)), min_seconds, repeats
            ),
            hf_render=time_op(
                lambda: render_hf(hf_template, **dict(fixture_ctx)),
                min_seconds,
                repeats,
            ),
            hd_compile=time_op(
                lambda: _template_compile(source, str(path)), min_seconds, repeats
            ),
            hf_compile=time_op(lambda: compile_hf(source), min_seconds, repeats),
        ), ""
    return None, "no fixture both engines accept"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit", type=int, default=0, help="measure only the first N templates"
    )
    parser.add_argument(
        "--worst", type=int, default=12, help="how many slowest templates to list"
    )
    parser.add_argument(
        "--min-seconds",
        type=float,
        default=0.05,
        help="minimum span of one measurement",
    )
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, (os.cpu_count() or 4) - 2),
        help="templates measured at once. Ratios survive the "
        "contention because both sides of each are timed "
        "on the same worker; `--workers 1` serialises for "
        "absolute microseconds",
    )
    parser.add_argument(
        "--min-ratio",
        type=float,
        default=0.0,
        help="fail when any template's ratio falls below this",
    )
    args = parser.parse_args()

    paths = sorted(CORPUS.glob("*.jinja"))
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print(f"no templates in {CORPUS}")
        return 1

    # One PROCESS per worker, one template at a time within each.
    #
    # Every figure here is a RATIO — this engine against the reference on the
    # same template, timed back to back in the same process. Contention moves
    # both sides of a ratio together, so the ranking and the ratios survive it;
    # the absolute microseconds are then "under load" and are the secondary
    # number. Serially, 586 templates × 4 timed operations × 3 repeats × a 50 ms
    # floor is six minutes of wall clock, and a check that takes six minutes is
    # a check that gets skipped.
    #
    # Processes rather than threads because this is a MEASUREMENT: two
    # measurements in one interpreter share an allocator, a collector and a set
    # of per-thread caches, and each perturbs the other. What must not be split
    # is one template's four timings — they are compared to each other, so they
    # run back to back in one process with nothing interleaved.
    rows: list[Row] = []
    skipped: list[tuple[str, str]] = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(measure_one, str(path), args.min_seconds, args.repeats): path
            for path in paths
        }
        results = {futures[f]: f.result() for f in as_completed(futures)}
    # Re-sorted into corpus order so the report is byte-identical however the
    # work was scheduled — a report that depends on scheduling cannot be
    # diffed against the last one.
    for path in paths:
        row, why = results[path]
        if row is None:
            skipped.append((path.stem, why))
        else:
            rows.append(row)

    if not rows:
        print("nothing could be measured")
        return 1

    print(f"{len(rows)} templates measured, {len(skipped)} skipped\n")
    print(
        f"{'template':<44}{'render us':>11}{'vs HF':>9}{'compile us':>12}{'vs HF':>9}"
    )
    for row in sorted(rows, key=lambda r: r.render_ratio)[: args.worst]:
        print(
            f"{row.name[:42]:<44}{row.hd_render.micros:>11.1f}"
            f"{row.render_ratio:>8.2f}x{row.hd_compile.micros:>12.1f}"
            f"{row.compile_ratio:>8.1f}x"
        )

    slowest_render = min(rows, key=lambda r: r.render_ratio)
    slowest_compile = min(rows, key=lambda r: r.compile_ratio)
    render_ratios = sorted(r.render_ratio for r in rows)
    compile_ratios = sorted(r.compile_ratio for r in rows)

    print(f"\n{'=' * 85}")
    print(
        f"render   worst {slowest_render.render_ratio:.2f}x "
        f"({slowest_render.name[:40]}), median "
        f"{render_ratios[len(render_ratios) // 2]:.2f}x"
    )
    print(
        f"compile  worst {slowest_compile.compile_ratio:.1f}x "
        f"({slowest_compile.name[:40]}), median "
        f"{compile_ratios[len(compile_ratios) // 2]:.1f}x"
    )

    behind = [r for r in rows if r.render_ratio < 1.0 or r.compile_ratio < 1.0]
    if behind:
        print(f"\n{len(behind)} template(s) SLOWER than Jinja2 in some stage:")
        for row in behind[:8]:
            print(
                f"  {row.name[:44]:<46}render {row.render_ratio:.2f}x  "
                f"compile {row.compile_ratio:.1f}x"
            )
    else:
        print("\nEvery measured template is faster than Jinja2 in both stages.")

    if skipped:
        print(f"\nskipped ({len(skipped)}):")
        for name, why in skipped[:6]:
            print(f"  {name[:44]:<46}{why}")

    worst_ratio = min(slowest_render.render_ratio, slowest_compile.compile_ratio)
    if worst_ratio < args.min_ratio:
        print(
            f"\nFAIL: worst ratio {worst_ratio:.2f}x below the required "
            f"{args.min_ratio:.2f}x"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
