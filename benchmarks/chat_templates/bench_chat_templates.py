"""
Latency and throughput: HuggingFace chat-template rendering vs the
HyperDjango native engine.

CORRECTNESS IS A GATE, NOT A COLUMN. A template is benchmarked only if both
engines produce byte-identical output for every fixture. A faster engine that
renders a prompt differently is not faster at the job -- it is doing a
different job -- so mismatches are reported as BLOCKED and excluded from the
timings rather than being quietly averaged in.

Two corpora are measured:

  real/*        the four downloaded model templates. Currently all BLOCKED --
                see `feature_matrix.py` for the specific constructs missing.
  synthetic/*   a chat template of realistic shape (system/user/assistant/tool
                turns, tool definitions, multimodal content parts, macros,
                namespace state) built from ONLY the constructs both engines
                support. This is what makes a head-to-head number available
                today; it is not a substitute for the real ones.

Both engines get an identical, pre-built context, and both are measured with
their template already compiled and cached -- serving re-renders a hot
template thousands of times, so compile cost is reported separately rather
than amortised into the per-render number.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bench_chat_templates.py
    uv run --no-sync python benchmarks/chat_templates/bench_chat_templates.py --seconds 3
"""

import argparse
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, perf_counter

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conversations import FIXTURES, Fixture  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template, render, verify_against_clone  # noqa: E402
from probe_compat import context_for  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402

REAL_DIR = HERE / "templates"
SYNTHETIC_DIR = HERE / "templates_synthetic"


@dataclass(slots=True)
class Timing:
    """Per-render latency and throughput for one engine on one workload."""

    engine: str
    renders: int
    seconds: float
    p50_us: float
    p99_us: float

    @property
    def per_second(self) -> float:
        return self.renders / self.seconds


@dataclass(slots=True)
class Comparison:
    template: str
    fixture: str
    status: str  # OK | BLOCKED
    output_bytes: int = 0
    hf: Timing | None = None
    hd: Timing | None = None
    reason: str = ""

    @property
    def speedup(self) -> float:
        if not self.hf or not self.hd or not self.hf.per_second:
            return 0.0
        return self.hd.per_second / self.hf.per_second


@dataclass(slots=True)
class Report:
    comparisons: list[Comparison] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ScaleCurve:
    """Cost of N renders from a COLD start, for several N.

    Serving has two regimes and they have different winners. The first render
    of a template pays lexing, parsing and cache population; every render after
    it should pay none of that. Reporting only steady-state throughput hides a
    slow compiler, and reporting only first-render latency hides a slow
    renderer -- so both are measured, and the per-render cost at each N shows
    exactly where the compile cost stops mattering.

    Each row is measured from a genuinely cold cache, otherwise N=1 would just
    be measuring a warm render.
    """

    engine: str
    first_render_us: float
    per_render_us: dict[int, float] = field(default_factory=dict)


def _measure_scale(
    label: str, cold_setup, render, counts: tuple[int, ...]
) -> ScaleCurve:
    """`cold_setup()` returns a freshly-compiled callable; `render(t)` runs once.

    The setup is re-run for every N so no run inherits another's warm cache.
    """
    target = cold_setup()
    t0 = perf_counter()
    render(target)
    first_us = (perf_counter() - t0) * 1e6

    per: dict[int, float] = {}
    for n in counts:
        target = cold_setup()
        t0 = perf_counter()
        for _ in range(n):
            render(target)
        per[n] = (perf_counter() - t0) * 1e6 / n
    return ScaleCurve(engine=label, first_render_us=first_us, per_render_us=per)


def _measure(label: str, fn, seconds: float) -> Timing:
    """Run `fn` for `seconds`, returning throughput plus p50/p99 latency.

    Latency is sampled per individual call rather than derived from the batch
    average, so a long tail (a GC pause, a cache miss) is visible instead of
    being smoothed away.
    """
    fn()  # warm: first call compiles/populates caches in either engine
    samples: list[float] = []
    renders = 0
    start = perf_counter()
    deadline = monotonic() + seconds
    while True:
        for _ in range(32):
            t0 = perf_counter()
            fn()
            samples.append((perf_counter() - t0) * 1e6)
        renders += 32
        if monotonic() >= deadline:
            break
    elapsed = perf_counter() - start
    samples.sort()
    return Timing(
        engine=label,
        renders=renders,
        seconds=elapsed,
        p50_us=samples[len(samples) // 2],
        p99_us=samples[min(len(samples) - 1, int(len(samples) * 0.99))],
    )


def compare(
    engine: TemplateEngine, path: Path, fixture: Fixture, seconds: float
) -> Comparison:
    source = path.read_text(encoding="utf-8")
    ctx = context_for(fixture)
    name = path.stem

    try:
        hf_template = compile_template(source)
        expected = render(hf_template, **ctx)
    except Exception as exc:
        return Comparison(
            name, fixture.name, "BLOCKED", reason=f"reference: {exc}"[:120]
        )

    try:
        actual = engine.render_string(source, ctx)
    except Exception as exc:
        return Comparison(
            name,
            fixture.name,
            "BLOCKED",
            reason=f"hyperdjango: {type(exc).__name__}: {str(exc)[:80]}",
        )

    if actual != expected:
        return Comparison(
            name,
            fixture.name,
            "BLOCKED",
            reason=f"output differs ({len(expected)} vs {len(actual)} bytes)",
        )

    return Comparison(
        template=name,
        fixture=fixture.name,
        status="OK",
        output_bytes=len(expected),
        hf=_measure("huggingface", lambda: render(hf_template, **ctx), seconds),
        hd=_measure("hyperdjango", lambda: engine.render_string(source, ctx), seconds),
    )


# Cold-start curve points. 1 is "time to first template"; 50_000 is the
# steady-state a serving process actually lives in.
SCALE_COUNTS: tuple[int, ...] = (5, 500, 5_000, 50_000)


class _HFCachingRenderer:
    """HuggingFace's production shape: compile once, then render from cache.

    Mirrors `TemplateEngine.render_string`, which looks the source up in a
    compiled-template LRU and compiles on a miss. Without this the two sides
    are not doing the same work on their first call.
    """

    __slots__ = ("_source", "_template")

    def __init__(self, source: str) -> None:
        self._source = source
        self._template = None

    def render(self, **ctx: object) -> str:
        if self._template is None:
            self._template = compile_template(self._source)
        return render(self._template, **ctx)


def scale_curves(
    engine: TemplateEngine, path: Path, fixture: Fixture
) -> tuple[ScaleCurve, ScaleCurve] | None:
    """Cold-start scaling for both engines, or None if the gate fails."""
    source = path.read_text(encoding="utf-8")
    ctx = context_for(fixture)
    try:
        expected = render(compile_template(source), **ctx)
        if engine.render_string(source, ctx) != expected:
            return None
    except Exception:
        return None

    # BOTH sides must be cold in the SAME sense or the comparison is
    # meaningless. An earlier version had HuggingFace's cold_setup compile the
    # template and HyperDjango's merely construct an engine -- so HF's
    # "time to first render" excluded its ~8 ms compile while ours included
    # ours, and the resulting "we are slower to first render" was an artefact
    # of the harness, not a property of the engines.
    #
    # Now each side sets up only its ENGINE, and the render call is
    # compile-if-needed-then-render. That is what both do in production:
    # HuggingFace lru_caches `_compile_jinja_template`, HyperDjango keys its
    # compiled-template LRU on the source.
    hf = _measure_scale(
        "huggingface",
        cold_setup=lambda: _HFCachingRenderer(source),
        render=lambda r: r.render(**ctx),
        counts=SCALE_COUNTS,
    )
    # HyperDjango: the compiled-template LRU is keyed on source, so a genuinely
    # cold start needs a fresh engine instance.
    hd = _measure_scale(
        "hyperdjango",
        cold_setup=lambda: build_engine(),
        render=lambda e: e.render_string(source, ctx),
        counts=SCALE_COUNTS,
    )
    return hf, hd


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=2.0, help="per engine per row")
    parser.add_argument("--transformers-src", default="")
    parser.add_argument(
        "--no-scale", action="store_true", help="skip cold-start curves"
    )
    args = parser.parse_args()

    verification = verify_against_clone(args.transformers_src)
    print(f"-> HF reference: {verification.describe()}")

    # autoescape off: chat templates emit raw control tokens like <|im_start|>,
    # and HTML-escaping them would corrupt every output.
    engine = build_engine()
    report = Report()

    corpora = [
        ("real", sorted(REAL_DIR.glob("*.jinja"))),
        ("synthetic", sorted(SYNTHETIC_DIR.glob("*.jinja"))),
    ]

    for corpus, paths in corpora:
        if not paths:
            continue
        print(f"\n{'=' * 78}\n{corpus}\n{'=' * 78}")
        for path in paths:
            for fixture in FIXTURES:
                c = compare(engine, path, fixture, args.seconds)
                report.comparisons.append(c)
                if c.status == "BLOCKED":
                    report.blocked.append(f"{c.template}/{c.fixture}: {c.reason}")
                    continue
                print(
                    f"{path.stem}/{fixture.name}  ({c.output_bytes} B out)\n"
                    f"    huggingface  {c.hf.per_second:>9,.0f}/s   "
                    f"p50 {c.hf.p50_us:>7.1f}us  p99 {c.hf.p99_us:>7.1f}us\n"
                    f"    hyperdjango  {c.hd.per_second:>9,.0f}/s   "
                    f"p50 {c.hd.p50_us:>7.1f}us  p99 {c.hd.p99_us:>7.1f}us\n"
                    f"    speedup      {c.speedup:>9.2f}x"
                )

    # Cold-start curves on one representative row per corpus. Running every
    # row would multiply a 50,000-render measurement by the fixture count for
    # no extra signal -- the curve shape is a property of the engine, not of
    # which conversation is rendered.
    if not args.no_scale:
        for corpus, paths in corpora:
            for path in paths:
                for fixture in FIXTURES:
                    curves = scale_curves(engine, path, fixture)
                    if curves is None:
                        continue
                    hf_c, hd_c = curves
                    print(
                        f"\n{'-' * 78}\ncold-start scaling: {path.stem}/{fixture.name}"
                    )
                    print(
                        f"  time to first render   "
                        f"huggingface {hf_c.first_render_us:>9.1f}us   "
                        f"hyperdjango {hd_c.first_render_us:>9.1f}us"
                    )
                    print(
                        f"  {'renders':>9}  {'HF us/render':>14}  {'HD us/render':>14}  {'speedup':>8}"
                    )
                    for n in SCALE_COUNTS:
                        h = hf_c.per_render_us[n]
                        d = hd_c.per_render_us[n]
                        print(
                            f"  {n:>9,}  {h:>14.2f}  {d:>14.2f}  {h / d if d else 0:>7.2f}x"
                        )
                    break  # one representative fixture per template
                break  # one representative template per corpus

    ok = [c for c in report.comparisons if c.status == "OK"]
    print(f"\n{'=' * 78}")
    if ok:
        speedups = [c.speedup for c in ok]
        print(
            f"benchmarked {len(ok)} rows   "
            f"speedup min {min(speedups):.2f}x  "
            f"median {statistics.median(speedups):.2f}x  "
            f"max {max(speedups):.2f}x"
        )
    else:
        print("benchmarked 0 rows -- every template failed the correctness gate")

    if report.blocked:
        print(f"\nBLOCKED ({len(report.blocked)}), excluded from timings:")
        shown: set[str] = set()
        for entry in report.blocked:
            reason = entry.split(": ", 1)[-1]
            if reason in shown:
                continue
            shown.add(reason)
            print(f"  {entry}")
        print("\n  Run feature_matrix.py to see which constructs are missing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
