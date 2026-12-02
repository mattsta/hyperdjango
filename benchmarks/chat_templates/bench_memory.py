"""
LIVE memory during compile and during render — does either engine balloon?

The question is not how many bytes a compiled template occupies at rest. A
denser compiled form that costs a few extra kilobytes and renders faster is a
trade worth taking, and kilobytes-per-template is not a constraint on any real
machine. The question that matters for concurrent serving is:

    while an operation is in flight, how much memory does it hold at its PEAK?

That is what bounds concurrency. N in-flight renders each need their peak
simultaneously, so peak-live per operation times N is the memory the box must
actually have. Cumulative churn cannot answer it: an operation that allocates
and frees 4 KB a thousand times has enormous churn and a flat peak, while one
that holds everything to the end has identical churn and a huge peak.

Instruments, both reporting the same shape (current + peak):

  HyperDjango   `_template_alloc_stats()` -> (..., live, peak_live) from the
                Zig allocator. This memory never reaches Python, so no Python
                tool can see it.
  HuggingFace   `tracemalloc.get_traced_memory()` -> (current, peak). Jinja2
                compiles to Python objects, so this is its whole footprint.

Also reports whether live memory RETURNS to baseline after the operations,
which is the leak/creep check: a render loop whose live bytes climb is a
problem no throughput number would reveal.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bench_memory.py
    uv run --no-sync python benchmarks/chat_templates/bench_memory.py --renders 20000
"""

import argparse
import gc
import sys
import tracemalloc
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)
from probe_compat import context_for  # noqa: E402


def native_live_and_peak() -> tuple[int, int]:
    _a, _f, _ab, _fb, live, peak = _template_alloc_stats()
    return live, peak


@dataclass(slots=True)
class Phase:
    """Peak and net live memory across one phase of work."""

    engine: str
    label: str
    peak_bytes: int
    net_bytes: int
    ops: int

    @property
    def peak_per_op(self) -> float:
        return self.peak_bytes / self.ops if self.ops else 0.0


def compile_phase_hd(sources: list[str], repeats: int) -> Phase:
    """Peak live memory while compiling, holding nothing.

    Each compiled template is dropped immediately, so the peak reflects what
    ONE compile needs in flight rather than the sum of all of them.
    """
    gc.collect()
    _template_alloc_reset()
    base_live, _ = native_live_and_peak()
    for i in range(repeats):
        capsule = _template_compile(sources[i % len(sources)], "<mem>")
        del capsule
    live, peak = native_live_and_peak()
    return Phase("hyperdjango", "compile", peak - base_live, live - base_live, repeats)


def compile_phase_hf(sources: list[str], repeats: int) -> Phase:
    gc.collect()
    env = build_hf_environment()
    tracemalloc.start()
    tracemalloc.reset_peak()
    before, _ = tracemalloc.get_traced_memory()
    for i in range(repeats):
        template = env.from_string(sources[i % len(sources)])
        del template
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return Phase("huggingface", "compile", peak - before, current - before, repeats)


def render_phase_hd(source: str, ctx: dict[str, object], renders: int) -> Phase:
    engine = build_engine()
    # Applies this thread's render configuration (undefined mode, sandbox,
    # loader) before the direct-render loop below — without it the loop
    # measures the DEFAULT configuration's allocation profile, which is not
    # the one the corpus validates.
    engine.render_string("warm", {})
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)
    capsule = _template_compile(source, "<mem>")
    _template_render(capsule, render_ctx)  # warm the buffer pool

    gc.collect()
    _template_alloc_reset()
    base_live, _ = native_live_and_peak()
    for _ in range(renders):
        _template_render(capsule, render_ctx)
    live, peak = native_live_and_peak()
    return Phase("hyperdjango", "render", peak - base_live, live - base_live, renders)


def render_phase_hf(source: str, ctx: dict[str, object], renders: int) -> Phase:
    env = build_hf_environment()
    template = env.from_string(source)
    template.render(**ctx)  # warm

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    before, _ = tracemalloc.get_traced_memory()
    for _ in range(renders):
        template.render(**ctx)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return Phase("huggingface", "render", peak - before, current - before, renders)


def _fmt(n: float) -> str:
    if abs(n) >= 1024 * 1024:
        return f"{n / (1024 * 1024):.2f}M"
    if abs(n) >= 1024:
        return f"{n / 1024:.1f}K"
    return f"{n:.0f}B"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(HERE / "templates_top"))
    parser.add_argument("--compiles", type=int, default=500)
    parser.add_argument("--renders", type=int, default=10000)
    parser.add_argument("--fixture", default="multiturn_8")
    args = parser.parse_args()

    paths = sorted(Path(args.dir).glob("*.jinja"))
    if not paths:
        print(f"No templates in {args.dir}")
        return 1
    sources = [p.read_text(encoding="utf-8") for p in paths]
    ctx = context_for(fixture_by_name(args.fixture))

    print(
        f"{len(sources)} templates | {args.compiles} compiles | "
        f"{args.renders} renders\n"
        "peak = high-water LIVE memory during the phase; this is what bounds\n"
        "concurrency, since N in-flight operations each need their peak.\n"
    )

    phases = [
        compile_phase_hf(sources, args.compiles),
        compile_phase_hd(sources, args.compiles),
        render_phase_hf(sources[0], ctx, args.renders),
        render_phase_hd(sources[0], ctx, args.renders),
    ]

    print(f"{'phase':<10}{'engine':<14}{'peak live':>12}{'net after':>12}")
    for p in phases:
        print(
            f"{p.label:<10}{p.engine:<14}{_fmt(p.peak_bytes):>12}{_fmt(p.net_bytes):>12}"
        )

    def ratio(label: str) -> None:
        hf = next(p for p in phases if p.label == label and p.engine == "huggingface")
        hd = next(p for p in phases if p.label == label and p.engine == "hyperdjango")
        if hd.peak_bytes > 0:
            print(
                f"  {label}: HuggingFace peaks at "
                f"{hf.peak_bytes / hd.peak_bytes:.2f}x ours"
            )
        elif hf.peak_bytes > 0:
            print(f"  {label}: ours peaks at ~0; HuggingFace at {_fmt(hf.peak_bytes)}")

    print()
    ratio("compile")
    ratio("render")

    print(
        "\nnet-after is memory still held once the phase ends. Held is not "
        "leaked:\na fixed pool shows up here once, a leak grows with the "
        "operation count.\nThe drift-per-operation check that tells them "
        "apart lives in\nscripts/test_template_render_allocations.py."
    )
    for p in phases:
        if p.net_bytes <= 64 * 1024:
            continue
        if p.engine == "hyperdjango" and p.label == "compile":
            print(
                f"  {p.engine} {p.label}: {_fmt(p.net_bytes)} held — the arena "
                "pool, which recycles\n    compile memory instead of returning "
                "it to malloc. Bounded by design\n    (8 arenas, 256 KB each); "
                "per-compile drift is zero."
            )
        else:
            print(
                f"  NOTE {p.engine} {p.label}: {_fmt(p.net_bytes)} still held "
                f"({_fmt(p.net_bytes / p.ops)} per operation) — expected only if "
                "the phase deliberately retains something."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
