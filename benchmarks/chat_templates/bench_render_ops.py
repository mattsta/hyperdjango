"""
Per-CONSTRUCT render cost: which node types are slow, not just "render".

`bench_stages.py` says render is our narrowest stage (~1.3x vs Jinja2 while
compile is ~178x). That is a number, not a target. This decomposes the render
path by construct so a goal can name the node type, the current cost, and the
gap -- and the follow-up run can prove the gap closed.

Method: each row renders ONE construct repeated `--repeat` times inside a
template, minus a baseline template of the same shape with the construct
removed. The subtraction cancels per-render fixed cost (buffer setup, context
dict handling, the FFI hop) so what remains is the MARGINAL cost of that node
type. Reporting the raw per-render figure instead would bury a 40 ns node
under ~20 us of fixed overhead.

Both engines are driven warm and compiled, because this measures the render
loop, not the parser -- compile is already 178x ahead and is not the target.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bench_render_ops.py
    uv run --no-sync python benchmarks/chat_templates/bench_render_ops.py --repeat 200
"""

import argparse
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import string

from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)


@dataclass(slots=True, frozen=True)
class Op:
    """One construct, and the same template with it removed.

    `body` is repeated `--repeat` times; `baseline` is repeated identically so
    the subtraction leaves only this construct's cost. Where a construct needs
    setup (a namespace, a macro), `prelude` is rendered once in both.
    """

    group: str
    name: str
    body: str
    baseline: str = ""
    prelude: str = ""
    note: str = ""


# Smallest per-occurrence marginal this method can claim. Below this a
# subtraction of two multi-microsecond medians is reporting its own jitter.
MIN_RESOLUTION_NS = 2.0

CTX: dict[str, object] = {
    "s": "hello world",
    "n": 42,
    "d": {"role": "user", "content": "text", "n": 1},
    "items": list(range(8)),
    "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
}

OPS: tuple[Op, ...] = (
    Op("text", "static text", "abcdefghij", ""),
    Op("var", "simple variable", "{{ s }}", "x"),
    Op("var", "integer variable", "{{ n }}", "x"),
    Op("var", "dict attribute", "{{ d.role }}", "x"),
    Op("var", "dict subscript", "{{ d['role'] }}", "x"),
    Op("var", "nested attribute", "{{ msgs[0].role }}", "x"),
    Op(
        "filter",
        "upper",
        "{{ s | upper }}",
        "{{ s }}",
        note="marginal over the same variable with no filter",
    ),
    Op("filter", "trim", "{{ s | trim }}", "{{ s }}"),
    Op("filter", "length", "{{ items | length }}", "{{ n }}"),
    Op("filter", "join", "{{ items | join(',') }}", "{{ n }}"),
    Op("filter", "tojson", "{{ d | tojson }}", "{{ n }}"),
    Op(
        "filter",
        "two chained",
        "{{ s | trim | upper }}",
        "{{ s | upper }}",
        note="marginal cost of ONE extra link in a filter chain",
    ),
    Op("cond", "if taken", "{% if n %}y{% endif %}", "y"),
    Op("cond", "if not taken", "{% if not n %}y{% endif %}", ""),
    Op("cond", "inline ternary", "{{ 'a' if n else 'b' }}", "a"),
    Op("cond", "comparison", "{% if n > 1 %}y{% endif %}", "y"),
    Op(
        "loop",
        "for 8 ints",
        "{% for i in items %}{{ i }}{% endfor %}",
        string.octdigits,
    ),
    Op(
        "loop",
        "for 8 dicts",
        "{% for m in msgs %}{{ m.role }}{% endfor %}",
        "useruseruseruseruseruseruseruser",
    ),
    Op(
        "loop",
        "for with loop.last",
        "{% for m in msgs %}{{ loop.last }}{% endfor %}",
        "{% for m in msgs %}{{ m.role }}{% endfor %}",
        note="marginal cost of touching the loop object",
    ),
    Op(
        "loop",
        "for with filter clause",
        "{% for i in items if i > 2 %}{{ i }}{% endfor %}",
        "{% for i in items %}{{ i }}{% endfor %}",
    ),
    Op(
        "macro",
        "macro call",
        "{{ m(s) }}",
        "{{ s }}",
        prelude="{% macro m(v) %}{{ v }}{% endmacro %}",
    ),
    Op(
        "ns",
        "namespace read",
        "{{ ns.v }}",
        "x",
        prelude="{% set ns = namespace(v='x') %}",
    ),
    Op(
        "ns",
        "namespace write",
        "{% set ns.v = n %}",
        "",
        prelude="{% set ns = namespace(v=0) %}",
    ),
    Op("set", "set scalar", "{% set q = n %}", ""),
    Op("concat", "tilde concat", "{{ 'a' ~ s }}", "{{ s }}"),
    Op("concat", "plus concat", "{{ 'a' + s }}", "{{ s }}"),
)


@dataclass(slots=True)
class OpResult:
    op: Op
    hd_ns: float
    hf_ns: float
    # Marginal ALLOCATIONS this construct costs, same subtraction as the
    # timings. Names the construct responsible when a real template allocates.
    hd_allocs: float = 0.0
    # Smallest marginal cost this run could distinguish from noise, in ns per
    # occurrence. A subtraction of two similar measurements cannot resolve a
    # difference below the run-to-run spread of the measurements themselves.
    resolution_ns: float = 0.0

    @property
    def hd_resolved(self) -> bool:
        """Whether OUR marginal cost rose above the noise floor."""
        return self.hd_ns > self.resolution_ns

    @property
    def hf_resolved(self) -> bool:
        return self.hf_ns > self.resolution_ns

    @property
    def outclassed(self) -> bool:
        """Ours is measurable and Jinja2's is not — the worst case there is.

        No ratio exists (the denominator is noise), but that is not a reason to
        drop the row: it means the construct costs us something and costs
        Jinja2 nothing this run could detect, which is strictly worse than any
        finite ratio on the list. Reporting it as merely "unresolved" hid
        `length` — 50ns against an unmeasurable Jinja2 — from the very list
        that decides what to work on.
        """
        return self.hd_resolved and not self.hf_resolved

    @property
    def resolved(self) -> bool:
        """Whether BOTH engines' marginal costs rose above the noise floor.

        A construct whose marginal cost is below the resolution is not "free"
        and not "infinitely slower" — it is unmeasured. Reporting it as a
        number produces exactly the nonsense this guards against: clamping a
        noise-negative subtraction to zero yielded `static text 1ns vs 0ns =
        0.00x`, which then sorted to the top of the "optimise these first"
        list ahead of constructs with real, large gaps.
        """
        return self.hd_ns > self.resolution_ns and self.hf_ns > self.resolution_ns

    @property
    def ratio(self) -> float:
        """HF / HD. Above 1.0 means we are faster on this construct.

        Zero when unresolved, and callers must check `resolved` before using
        it — a ratio computed from noise is worse than no ratio.
        """
        if not self.resolved:
            return 0.0
        return self.hf_ns / self.hd_ns


def _median_us(fn, iterations: int) -> float:
    fn()
    samples = []
    for _ in range(iterations):
        t0 = perf_counter()
        fn()
        samples.append((perf_counter() - t0) * 1e6)
    samples.sort()
    return samples[len(samples) // 2]


def measure_op(op: Op, repeat: int, iterations: int) -> OpResult | None:
    body_src = op.prelude + op.body * repeat
    base_src = op.prelude + op.baseline * repeat

    env = build_hf_environment()
    engine = build_engine()
    ctx = dict(engine._globals)
    ctx.update(CTX)

    # Correctness gate per construct: a node type we render differently is not
    # a node type worth optimising yet.
    try:
        hf_body = env.from_string(body_src)
        if engine.render_string(body_src, dict(CTX)) != hf_body.render(**CTX):
            return None
        hf_base = env.from_string(base_src)
        if engine.render_string(base_src, dict(CTX)) != hf_base.render(**CTX):
            return None
    except Exception:
        return None

    cap_body = _template_compile(body_src, "<op>")
    cap_base = _template_compile(base_src, "<op>")

    # Measure the noise floor the same way the result is measured: the same
    # template against itself. Whatever this subtraction yields is pure
    # measurement spread, and a marginal cost smaller than it cannot be
    # claimed.
    hd_noise = abs(
        _median_us(lambda: _template_render(cap_base, ctx), iterations)
        - _median_us(lambda: _template_render(cap_base, ctx), iterations)
    )
    hf_noise = abs(
        _median_us(lambda: hf_base.render(**CTX), iterations)
        - _median_us(lambda: hf_base.render(**CTX), iterations)
    )
    # A floor of at least MIN_RESOLUTION_NS per occurrence. Measured noise can
    # come out near zero by luck, and then a sub-nanosecond marginal "resolves"
    # and gets ranked — `static text 0ns vs 0ns = 0.01x` topped the optimise
    # list that way. No per-occurrence cost below a couple of nanoseconds is
    # credible from a subtraction of two multi-microsecond measurements.
    resolution_ns = max(max(hd_noise, hf_noise) * 1000.0 / repeat, MIN_RESOLUTION_NS)

    hd = _median_us(lambda: _template_render(cap_body, ctx), iterations) - _median_us(
        lambda: _template_render(cap_base, ctx), iterations
    )
    hf = _median_us(lambda: hf_body.render(**CTX), iterations) - _median_us(
        lambda: hf_base.render(**CTX), iterations
    )

    # Marginal allocations, by the same body-minus-baseline subtraction.
    def allocs_for(cap) -> float:
        _template_render(cap, ctx)
        _template_alloc_reset()
        for _ in range(20):
            _template_render(cap, ctx)
        allocs, _f, _b, _fb, _live, _peak = _template_alloc_stats()
        return allocs / 20.0

    marginal_allocs = (allocs_for(cap_body) - allocs_for(cap_base)) / repeat

    # Convert the whole repeated block to a per-occurrence figure. Negative
    # subtractions are kept as-is rather than clamped to zero: a negative means
    # the measurement did not resolve, and clamping disguises that as "free".
    return OpResult(
        op,
        hd * 1000.0 / repeat,
        hf * 1000.0 / repeat,
        max(marginal_allocs, 0.0),
        resolution_ns,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repeat",
        type=int,
        default=100,
        help="occurrences of the construct per template",
    )
    parser.add_argument("--iterations", type=int, default=150)
    parser.add_argument(
        "--passes",
        type=int,
        default=3,
        help="independent measurement passes over every "
        "construct; the reported figure is the MEDIAN "
        "across them. One pass ranks these at 6-12ns "
        "against a noise floor of similar size, and the "
        "order of the 'optimise these first' list moved "
        "between runs — which made it a list of whichever "
        "construct happened to be unlucky",
    )
    args = parser.parse_args()

    print(
        f"marginal render cost per construct, {args.repeat} occurrences, "
        f"{args.iterations} iterations\n"
    )
    print(f"{'construct':<30}{'HD ns':>10}{'HF ns':>10}{'ratio':>9}")

    results: list[OpResult] = []
    group = ""
    for op in OPS:
        # Independent passes, median taken per field. Interleaving the passes
        # across constructs rather than repeating one construct back to back
        # is deliberate: a thermal or scheduling excursion then lands on every
        # construct's pass rather than on one construct's whole measurement.
        passes = [
            measure_op(op, args.repeat, args.iterations)
            for _ in range(max(1, args.passes))
        ]
        done = [p for p in passes if p is not None]
        if not done:
            print(f"  {op.name:<28}  SKIP (output differs)")
            continue
        got = OpResult(
            op,
            statistics.median(p.hd_ns for p in done),
            statistics.median(p.hf_ns for p in done),
            statistics.median(p.hd_allocs for p in done),
            statistics.median(p.resolution_ns for p in done),
        )
        spread = (
            max(p.ratio for p in done) - min(p.ratio for p in done)
            if len(done) > 1
            else 0.0
        )
        results.append(got)
        if op.group != group:
            group = op.group
            print(f"\n[{group}]")
        if got.resolved:
            flag = "  <-- SLOWER" if got.ratio < 1.0 else ""
            ratio_text = f"{got.ratio:>8.2f}x"
        else:
            # Below the noise floor for this run. Reported as such rather than
            # as a number, because the number would be nonsense: clamping a
            # negative subtraction produced `static text 1ns vs 0ns = 0.00x`,
            # which then sorted ABOVE constructs with real, large gaps in the
            # "optimise these first" list.
            flag = f"  (unresolved, floor {got.resolution_ns:.0f}ns)"
            ratio_text = f"{'—':>9}"
        if got.hd_allocs > 0.01:
            flag = f"  ALLOCS {got.hd_allocs:.2f}" + flag
        if spread > 0.15:
            # A construct whose ratio moved by more than this across passes
            # is not ranked reliably, and acting on its position would be
            # acting on noise.
            flag = f"  +-{spread:.2f} spread" + flag
        print(f"{op.name:<30}{got.hd_ns:>10.0f}{got.hf_ns:>10.0f}{ratio_text}{flag}")

    if not results:
        print("nothing measured")
        return 1

    # Only resolved rows can be ranked. An unresolved construct is not fast and
    # not slow — it is below what this run could measure — and including it
    # would put noise at the top of a list whose whole purpose is to say what
    # to work on next.
    ranked = [r for r in results if r.resolved]
    unresolved = [r for r in results if not r.resolved]
    if not ranked:
        print("\nnothing resolved above the noise floor; raise --repeat")
        return 1

    ratios = sorted(r.ratio for r in ranked)
    print(f"\n{'=' * 62}")
    print(
        f"{len(ranked)} constructs resolved   ratio min {ratios[0]:.2f}x  "
        f"median {statistics.median(ratios):.2f}x  max {ratios[-1]:.2f}x"
    )
    if unresolved:
        print(
            f"{len(unresolved)} below the noise floor, not ranked: "
            + ", ".join(r.op.name for r in unresolved)
        )
    outclassed = [r for r in results if r.outclassed]
    if outclassed:
        print(
            f"\nWORST: {len(outclassed)} construct(s) cost us something and cost "
            "Jinja2 nothing measurable:"
        )
        for r in sorted(outclassed, key=lambda x: -x.hd_ns):
            print(
                f"  {r.op.name:<28}{r.hd_ns:>8.0f}ns vs below the "
                f"{r.resolution_ns:.0f}ns floor"
            )

    losers = [r for r in ranked if r.ratio < 1.0]
    if losers:
        print(
            f"\nSLOWER than Jinja2 on {len(losers)} construct(s) — optimise these first:"
        )
        for r in sorted(losers, key=lambda x: x.ratio):
            print(
                f"  {r.op.name:<28}{r.hd_ns:>8.0f}ns vs {r.hf_ns:>8.0f}ns"
                f"   {r.ratio:.2f}x"
            )
    elif not outclassed:
        print("\nFaster than Jinja2 on every measured construct.")
    weakest = sorted(ranked, key=lambda r: r.ratio)[:5]
    print("\nWeakest 5 (smallest lead = best return on optimisation):")
    for r in weakest:
        print(
            f"  {r.op.name:<28}{r.hd_ns:>8.0f}ns vs {r.hf_ns:>8.0f}ns   {r.ratio:.2f}x"
        )

    allocating = [r for r in results if r.hd_allocs > 0.01]
    if allocating:
        print("\nConstructs that ALLOCATE per occurrence (target for the pool work):")
        for r in sorted(allocating, key=lambda x: -x.hd_allocs):
            print(f"  {r.op.name:<28}{r.hd_allocs:>7.2f} allocs each")
    else:
        print("\nNo measured construct allocates per occurrence.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
