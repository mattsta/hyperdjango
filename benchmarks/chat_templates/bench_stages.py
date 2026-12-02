"""
Per-STAGE benchmark: where the time actually goes, for both engines.

The end-to-end number ("1.9x warm") is the right headline and the wrong tool
for optimisation work -- it cannot tell you whether a slow cold start is
lexing, parsing, index building, or cache serialisation. This measures each
stage in isolation so a performance goal can name a stage, a number, and a
target, and the follow-up run can prove the target was hit.

Stages measured, per template, for both engines:

  compile     source text -> executable template. Paid once per process per
              template. This is where our cold-start deficit lives.
  render      executable template + context -> string. Paid per request.
              This is where serving actually spends its time.
  serialize   compiled template -> cache bytes  (HyperDjango only)
  deserialize cache bytes -> compiled template  (HyperDjango only)

The native FFI is driven DIRECTLY (`_template_compile` / `_template_render`)
rather than through TemplateEngine, so the numbers are the engine's own cost
with no Python-side caching, config resolution or telemetry in the way. The
HuggingFace side is driven the same way: `env.from_string` for compile,
`template.render` for render.

Serialize/deserialize matter because they are the LEVER on cold start: a
deserialize that beats a compile turns the first-render deficit into a
first-render win, without touching the parser at all. Measuring them next to
compile is what makes that trade visible.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bench_stages.py
    uv run --no-sync python benchmarks/chat_templates/bench_stages.py --iterations 400
    uv run --no-sync python benchmarks/chat_templates/bench_stages.py --top 10

Writes logs/bench_stages.json and logs/bench_stages.txt.
"""

import argparse
import json
import statistics
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from time import perf_counter

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)
from probe_compat import context_for  # noqa: E402

LOGS = Path(__file__).resolve().parent.parent.parent / "logs"


@dataclass(slots=True)
class StageTiming:
    """Median and tail for one stage on one template."""

    median_us: float
    p95_us: float
    iterations: int


@dataclass(slots=True)
class TemplateStages:
    template: str
    source_bytes: int
    output_bytes: int
    hd_compile: StageTiming
    hd_render: StageTiming
    hf_compile: StageTiming
    hf_render: StageTiming
    hd_serialize: StageTiming | None = None
    hd_deserialize: StageTiming | None = None
    # The Python wrapper, measured separately from the engine it wraps.
    # `render_string` is what applications actually call; the gap between it
    # and the raw `_template_render` is pure wrapper tax, and an end-to-end
    # number cannot separate the two.
    hd_render_string: StageTiming | None = None
    hd_engine_construct: StageTiming | None = None

    @property
    def wrapper_tax_us(self) -> float:
        if self.hd_render_string is None:
            return 0.0
        return self.hd_render_string.median_us - self.hd_render.median_us

    @property
    def compile_ratio(self) -> float:
        """HF / HD — above 1.0 means we are faster."""
        return self.hf_compile.median_us / self.hd_compile.median_us

    @property
    def render_ratio(self) -> float:
        return self.hf_render.median_us / self.hd_render.median_us

    @property
    def breakeven_renders(self) -> float:
        """How many renders before our total beats HuggingFace's total.

        compile_deficit / render_saving. Negative or infinite when we already
        win at the first render, which is the goal for the cold path.
        """
        deficit = self.hd_compile.median_us - self.hf_compile.median_us
        saving = self.hf_render.median_us - self.hd_render.median_us
        if deficit <= 0:
            return 0.0
        if saving <= 0:
            return float("inf")
        return deficit / saving


def _time(fn, iterations: int) -> StageTiming:
    """Median + p95 of `fn` over `iterations` calls.

    Median rather than mean because a single allocator hiccup should not move
    the number a goal is measured against; p95 is reported alongside so a fix
    that improves the median while worsening the tail is visible rather than
    hidden.
    """
    fn()  # warm any lazily-initialised state
    samples: list[float] = []
    for _ in range(iterations):
        t0 = perf_counter()
        fn()
        samples.append((perf_counter() - t0) * 1e6)
    samples.sort()
    return StageTiming(
        median_us=samples[len(samples) // 2],
        p95_us=samples[min(len(samples) - 1, int(len(samples) * 0.95))],
        iterations=iterations,
    )


def measure(
    path: Path, ctx: dict[str, object], iterations: int
) -> TemplateStages | None:
    source = path.read_text(encoding="utf-8")
    env = build_hf_environment()

    # Correctness gate: an engine that renders something different is not
    # comparable, however fast it is.
    try:
        hf_template = env.from_string(source)
        expected = hf_template.render(**ctx)
    except Exception:
        return None
    engine = build_engine()
    try:
        if engine.render_string(source, dict(ctx)) != expected:
            return None
    except Exception:
        return None

    capsule = _template_compile(source, "<bench>")
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)

    stages = TemplateStages(
        template=path.stem,
        source_bytes=len(source.encode("utf-8")),
        output_bytes=len(expected),
        hd_compile=_time(lambda: _template_compile(source, "<bench>"), iterations),
        hd_render=_time(lambda: _template_render(capsule, render_ctx), iterations),
        hf_compile=_time(lambda: env.from_string(source), iterations),
        hf_render=_time(lambda: hf_template.render(**ctx), iterations),
    )

    # The supported entry point, warm, versus the raw FFI above. The gap is
    # what an application pays for caching, config resolution and the globals
    # merge on EVERY render.
    stages.hd_render_string = _time(
        lambda: engine.render_string(source, dict(ctx)), iterations
    )
    stages.hd_engine_construct = _time(build_engine, min(iterations, 40))

    # Bytecode cache round-trip — only meaningful if the engine produced bytes.
    blob = _template_serialize(capsule, source)
    if blob:
        stages.hd_serialize = _time(
            lambda: _template_serialize(capsule, source), iterations
        )
        source_hash = 0
        probe = _template_deserialize(blob, source_hash)
        if probe is not None:
            stages.hd_deserialize = _time(
                lambda: _template_deserialize(blob, source_hash), iterations
            )
    return stages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(HERE / "templates_top"))
    parser.add_argument("--fixture", default="multiturn_8")
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--top", type=int, default=12, help="worst N to list")
    args = parser.parse_args()

    ctx = context_for(fixture_by_name(args.fixture))
    paths = sorted(Path(args.dir).glob("*.jinja"))
    if not paths:
        print(f"No templates in {args.dir}")
        return 1

    print(
        f"Measuring {len(paths)} templates, fixture={args.fixture}, "
        f"{args.iterations} iterations per stage\n"
    )

    results: list[TemplateStages] = []
    for path in paths:
        # Flushed per template: this driver exercises the native API directly,
        # so a crash leaves the last printed name as the culprit.
        print(f"  ... {path.stem}", flush=True)
        got = measure(path, ctx, args.iterations)
        if got is not None:
            results.append(got)

    if not results:
        print("No template passed the correctness gate — nothing to measure.")
        return 1

    def agg(pick) -> tuple[float, float, float]:
        vals = sorted(pick(r) for r in results)
        return (vals[0], statistics.median(vals), vals[-1])

    print(f"{len(results)} templates measured\n")
    print(f"{'stage':<24}{'HD median':>12}{'HF median':>12}{'ratio':>9}")
    hd_c = statistics.median([r.hd_compile.median_us for r in results])
    hf_c = statistics.median([r.hf_compile.median_us for r in results])
    hd_r = statistics.median([r.hd_render.median_us for r in results])
    hf_r = statistics.median([r.hf_render.median_us for r in results])
    print(f"{'compile':<24}{hd_c:>11.1f}u{hf_c:>11.1f}u{hf_c / hd_c:>8.2f}x")
    print(f"{'render':<24}{hd_r:>11.1f}u{hf_r:>11.1f}u{hf_r / hd_r:>8.2f}x")

    ser = [r.hd_serialize.median_us for r in results if r.hd_serialize]
    des = [r.hd_deserialize.median_us for r in results if r.hd_deserialize]
    if ser:
        print(f"{'serialize (HD only)':<24}{statistics.median(ser):>11.1f}u")
    if des:
        d = statistics.median(des)
        print(
            f"{'deserialize (HD only)':<24}{d:>11.1f}u"
            f"{'':>12}{hd_c / d:>7.2f}x vs our own compile"
        )

    # Where the end-to-end deficit actually lives. Measuring the engine alone
    # says we win at compile; measuring what applications CALL says otherwise,
    # and the difference is the wrapper.
    rs = [r.hd_render_string.median_us for r in results if r.hd_render_string]
    ec = [r.hd_engine_construct.median_us for r in results if r.hd_engine_construct]
    if rs:
        tax = statistics.median(
            [r.wrapper_tax_us for r in results if r.hd_render_string]
        )
        print(
            f"\n{'render_string (wrapper)':<24}{statistics.median(rs):>11.1f}u"
            f"{hf_r:>11.1f}u{hf_r / statistics.median(rs):>8.2f}x"
        )
        print(
            f"  wrapper tax over raw render: {tax:>8.1f}us "
            f"({tax / statistics.median(rs) * 100:.0f}% of every render)"
        )
    if ec:
        print(
            f"{'TemplateEngine()':<24}{statistics.median(ec):>11.1f}u  (once per engine)"
        )

    lo, mid, hi = agg(lambda r: r.breakeven_renders)
    finite = [
        r.breakeven_renders for r in results if r.breakeven_renders != float("inf")
    ]
    print(
        f"\nbreak-even renders (compile deficit / render saving): "
        f"min {lo:.1f}  median {mid:.1f}  max {hi:.1f}"
    )
    already = sum(1 for r in results if r.breakeven_renders == 0.0)
    never = len(results) - len(finite)
    print(f"  {already} templates win at the FIRST render; {never} never catch up")

    print(f"\nWorst {args.top} by compile ratio (our slowest relative to HF):")
    print(f"{'template':<46}{'src B':>7}{'HD us':>9}{'HF us':>9}{'ratio':>8}{'b/e':>8}")
    for r in sorted(results, key=lambda x: x.compile_ratio)[: args.top]:
        be = r.breakeven_renders
        be_s = "never" if be == float("inf") else f"{be:.0f}"
        print(
            f"{r.template[:45]:<46}{r.source_bytes:>7}"
            f"{r.hd_compile.median_us:>9.1f}{r.hf_compile.median_us:>9.1f}"
            f"{r.compile_ratio:>7.2f}x{be_s:>8}"
        )

    LOGS.mkdir(exist_ok=True)
    payload = {
        "fixture": args.fixture,
        "iterations": args.iterations,
        "templates": [asdict(r) for r in results],
    }
    (LOGS / "bench_stages.json").write_text(json.dumps(payload, indent=2))
    lines = [
        f"per-stage template benchmark, fixture={args.fixture}",
        f"{len(results)} templates, {args.iterations} iterations",
        "",
        f"{'template':<46}{'compile_hd':>11}{'compile_hf':>11}{'render_hd':>10}{'render_hf':>10}",
    ]
    for r in sorted(results, key=lambda x: x.template):
        lines.append(
            f"{r.template[:45]:<46}{r.hd_compile.median_us:>11.1f}"
            f"{r.hf_compile.median_us:>11.1f}{r.hd_render.median_us:>10.1f}"
            f"{r.hf_render.median_us:>10.1f}"
        )
    (LOGS / "bench_stages.txt").write_text("\n".join(lines) + "\n")
    print(f"\n-> {LOGS / 'bench_stages.json'}\n-> {LOGS / 'bench_stages.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
