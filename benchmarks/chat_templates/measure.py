"""
Measure the template engine against Jinja2, per template and per input shape.

The corpus benchmarks that already exist each answer one question: is every
template faster (`bench_per_template`), does a template scale across threads
(`bench_template_scaling_matrix`), what does concurrency look like
(`bench_concurrent`). Each writes its own file in its own shape, so nothing can
show the aggregate and the drill-down together, and no one of them can answer
"where does the advantage come from" — which is a question about INPUT, not
about templates.

This measures one grid instead: every corpus template, across the input shapes
real serving traffic is made of, on both engines. From that one grid come both
the aggregate ("the median template renders N times faster") and the drill-down
("this template, on this input shape, renders in N microseconds"), which are
the same numbers viewed at two distances rather than two measurements that have
to be reconciled.

Correctness is a GATE, not a column, and it is applied per (template, scenario)
rather than once per template: an engine that renders a different prompt is not
faster at the job, it is doing a different job. A template that legitimately
refuses an input — a chat template is entitled to reject a shape it does not
support — is recorded as not-applicable for that scenario, not as a failure of
either engine.

Used by `benchmarks/chat_templates/bench.py`, which registers it with the
unified runner so it archives and charts alongside the HTTP and WebSocket
suites.
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from time import perf_counter

HERE = Path(__file__).resolve().parent
# The sibling modules in this directory are imported by bare name, which is the
# convention every other file here already uses — they are run as scripts as
# often as they are imported, and this keeps both working.
sys.path.insert(0, str(HERE))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template as compile_hf  # noqa: E402
from hf_reference import render as render_hf  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_compile,
    _template_render,
)
from probe_compat import context_for  # noqa: E402

CORPUS = HERE / "templates_top"


@dataclass(frozen=True, slots=True)
class Scenario:
    """One input shape, and why it is worth measuring separately.

    These are not arbitrary fixtures. Each is a shape that serving traffic
    actually takes, and they cost different amounts for different reasons — a
    long history is loop-bound, a tool schema is serialization-bound, a vision
    payload is nested-structure-bound. An aggregate over all of them says how
    much faster; the split says what the speed is made of.
    """

    key: str
    label: str
    fixture: str
    description: str


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        "single_turn",
        "Single turn",
        "plain_1",
        "One user message — the floor, where per-render overhead shows",
    ),
    Scenario(
        "multiturn_8",
        "Chat, 17 messages",
        "multiturn_8",
        "The loop-heavy shape that dominates serving cost",
    ),
    Scenario(
        "multiturn_64",
        "Long context, 129 messages",
        "multiturn_64",
        "Long-context re-render, the worst realistic case",
    ),
    Scenario(
        "tools", "Tool calling", "tools", "Function schemas serialized into the prompt"
    ),
    Scenario(
        "tools_rich",
        "Rich tool schemas",
        "tools_rich_schema",
        "Nested JSON schema — serialization-bound rather than loop-bound",
    ),
    Scenario(
        "reasoning",
        "Reasoning enabled",
        "reasoning",
        "Thinking traces, which branch hard on prior turns",
    ),
    Scenario(
        "rag",
        "RAG documents",
        "documents_rag",
        "Retrieved documents injected into the system prompt",
    ),
    Scenario(
        "vision",
        "Vision content",
        "vision_image_url",
        "Multimodal parts, where content is a list rather than a string",
    ),
)


@dataclass(frozen=True, slots=True)
class Measurement:
    """One template on one input shape, both engines.

    Latency and throughput are the same measurement expressed two ways, and
    both are reported: microseconds is what a request pays, renders-per-second
    is what a machine delivers, and an argument about serving cost that only
    carries one of them makes the reader do the arithmetic.
    """

    template: str
    scenario: str
    hd_micros: float
    hf_micros: float
    hd_spread: float
    hf_spread: float
    output_bytes: int

    @property
    def ratio(self) -> float:
        return self.hf_micros / self.hd_micros if self.hd_micros else 0.0

    @property
    def hd_rps(self) -> float:
        return 1e6 / self.hd_micros if self.hd_micros else 0.0

    @property
    def hf_rps(self) -> float:
        return 1e6 / self.hf_micros if self.hf_micros else 0.0

    def to_dict(self) -> dict[str, float | str | int]:
        return {
            "template": self.template,
            "scenario": self.scenario,
            "hd_micros": round(self.hd_micros, 3),
            "hf_micros": round(self.hf_micros, 3),
            "hd_rps": round(self.hd_rps, 1),
            "hf_rps": round(self.hf_rps, 1),
            "ratio": round(self.ratio, 3),
            "output_bytes": self.output_bytes,
            "hd_spread": round(self.hd_spread, 4),
            "hf_spread": round(self.hf_spread, 4),
        }


@dataclass(frozen=True, slots=True)
class CompileMeasurement:
    """One template's COMPILE cost on both engines.

    Measured once per template rather than once per pair: compiling does not
    depend on the input, and timing it eight times would only report the same
    number eight times with more noise.

    It matters separately from rendering because the two engines pay it at
    different moments. Jinja2 compiles to Python bytecode; HyperDjango compiles
    to a native node tree. Either way a cold template is a first-request cost,
    and a service that restarts processes pays it more often than a benchmark
    that renders in a loop would suggest.
    """

    template: str
    hd_micros: float
    hf_micros: float

    @property
    def ratio(self) -> float:
        return self.hf_micros / self.hd_micros if self.hd_micros else 0.0

    @property
    def hd_per_sec(self) -> float:
        return 1e6 / self.hd_micros if self.hd_micros else 0.0

    @property
    def hf_per_sec(self) -> float:
        return 1e6 / self.hf_micros if self.hf_micros else 0.0


@dataclass(frozen=True, slots=True)
class ScenarioSummary:
    """What one input shape looks like across every template that accepts it."""

    scenario: str
    label: str
    description: str
    templates: int
    skipped: int
    median_ratio: float
    min_ratio: float
    max_ratio: float
    hd_median_micros: float
    hf_median_micros: float
    hd_renders_per_sec: float
    hf_renders_per_sec: float
    # Aggregate throughput: what the whole set of templates delivers per second
    # on one core, rather than what the median one does. A fleet renders a mix,
    # so the mix is the number that sizes it.
    hd_aggregate_rps: float
    hf_aggregate_rps: float

    def to_dict(self) -> dict[str, float | str | int]:
        return {
            "scenario": self.scenario,
            "label": self.label,
            "description": self.description,
            "templates": self.templates,
            "skipped": self.skipped,
            "median_ratio": round(self.median_ratio, 3),
            "min_ratio": round(self.min_ratio, 3),
            "max_ratio": round(self.max_ratio, 3),
            "hd_median_micros": round(self.hd_median_micros, 3),
            "hf_median_micros": round(self.hf_median_micros, 3),
            "hd_renders_per_sec": round(self.hd_renders_per_sec, 1),
            "hf_renders_per_sec": round(self.hf_renders_per_sec, 1),
            "hd_aggregate_rps": round(self.hd_aggregate_rps, 1),
            "hf_aggregate_rps": round(self.hf_aggregate_rps, 1),
        }


@dataclass(slots=True)
class CorpusResult:
    """Every measurement, plus the summaries derived from them.

    The measurements are kept rather than only their summaries: the aggregate
    and the per-template drill-down are the same data at two distances, and
    keeping only the aggregate is what forces a second, differently-shaped
    benchmark to exist.
    """

    measurements: list[Measurement] = field(default_factory=list)
    compiles: list[CompileMeasurement] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)

    def for_scenario(self, key: str) -> list[Measurement]:
        return [m for m in self.measurements if m.scenario == key]

    def summarize(self, scenario: Scenario, skipped: int) -> ScenarioSummary:
        rows = self.for_scenario(scenario.key)
        ratios = sorted(m.ratio for m in rows)
        hd = median([m.hd_micros for m in rows]) if rows else 0.0
        hf = median([m.hf_micros for m in rows]) if rows else 0.0
        return ScenarioSummary(
            scenario=scenario.key,
            label=scenario.label,
            description=scenario.description,
            templates=len(rows),
            skipped=skipped,
            median_ratio=median(ratios) if ratios else 0.0,
            min_ratio=ratios[0] if ratios else 0.0,
            max_ratio=ratios[-1] if ratios else 0.0,
            hd_median_micros=hd,
            hf_median_micros=hf,
            hd_renders_per_sec=1e6 / hd if hd else 0.0,
            hf_renders_per_sec=1e6 / hf if hf else 0.0,
            # Sum of per-template rates: what one core delivers rendering the
            # whole mix once, which is how a fleet is actually sized.
            hd_aggregate_rps=sum(m.hd_rps for m in rows),
            hf_aggregate_rps=sum(m.hf_rps for m in rows),
        )


@dataclass(frozen=True, slots=True)
class Timing:
    """Median seconds per operation, and the spread across repeats."""

    seconds: float
    spread: float

    @property
    def micros(self) -> float:
        return self.seconds * 1e6


def time_op(op, min_seconds: float, repeats: int) -> Timing:
    """Median seconds per call, over `repeats` calibrated runs.

    Calibrated rather than fixed: a corpus render spans two orders of magnitude
    between the cheapest template and the dearest, and one iteration count
    cannot serve both ends without either measuring timer noise on the fast
    ones or taking minutes on the slow ones.
    """
    op()  # warm: the first call populates lazily-built state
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
    med = samples[len(samples) // 2]
    return Timing(med, (samples[-1] - samples[0]) / med if med else 0.0)


_ENGINE = None


def _worker_engine():
    """One engine per worker PROCESS, built on first use.

    An engine is not picklable and must not be, so each process builds its own
    once and every template it measures reuses it — which also keeps the
    compiled-template cache warm exactly where the work is.

    The warm render is load-bearing, not hygiene. Block trimming is applied
    when a template is COMPILED, from thread-local state that only an engine
    render puts there, and everything below calls `_template_compile` and
    `_template_render` directly. Without it every template compiles untrimmed
    and renders a few hundred bytes of extra whitespace — which the correctness
    gate then catches as a mismatch, so the benchmark excludes 85% of its own
    corpus and reports a confident number about the remainder.
    """
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = build_engine()
        _ENGINE.render_string("warm", {})
    return _ENGINE


@dataclass(frozen=True, slots=True)
class TemplateOutcome:
    """What one template produced across every scenario, or why it did not."""

    template: str
    measurements: tuple[Measurement, ...]
    compiled: CompileMeasurement | None = None
    excluded: str = ""


def measure_template(args: tuple[str, float, int]) -> TemplateOutcome:
    """Every scenario for one template, in this process. The unit of work.

    Module-level and taking only picklable arguments, because it crosses a
    process boundary. Separate processes rather than threads: two measurements
    in one interpreter share an allocator, a collector and a set of per-thread
    caches, each of which perturbs the other's timings.
    """
    path_str, min_seconds, repeats = args
    path = Path(path_str)
    engine = _worker_engine()
    source = path.read_text(encoding="utf-8")
    try:
        hf_template = compile_hf(source)
    except Exception as exc:  # noqa: BLE001 - reported, not handled
        return TemplateOutcome(
            path.stem, (), None, f"reference will not compile: {type(exc).__name__}"
        )
    try:
        capsule = _template_compile(source, str(path))
    except Exception as exc:  # noqa: BLE001 - reported, not handled
        return TemplateOutcome(
            path.stem, (), None, f"will not compile: {type(exc).__name__}"
        )

    rows: list[Measurement] = []
    reasons: list[str] = []
    for scenario in SCENARIOS:
        fixture_ctx = dict(context_for(fixture_by_name(scenario.fixture)))
        ours_ctx = dict(engine._globals)
        ours_ctx.update(fixture_ctx)
        try:
            expected = render_hf(hf_template, **dict(fixture_ctx))
        except Exception as exc:  # noqa: BLE001 - the reference refusing is data
            reasons.append(f"{scenario.key}: reference {type(exc).__name__}")
            continue
        try:
            got = _template_render(capsule, dict(ours_ctx))
        except Exception as exc:  # noqa: BLE001 - so is ours refusing
            reasons.append(f"{scenario.key}: engine {type(exc).__name__}")
            continue
        actual = got.decode("utf-8") if isinstance(got, bytes) else got
        if actual != expected:
            # The gate. A faster engine that renders a different prompt is not
            # faster at the job; it is doing a different job. Recorded with the
            # SIZES, because "excluded" without a reason is how a benchmark
            # quietly becomes a benchmark of a different, smaller corpus.
            reasons.append(
                f"{scenario.key}: outputs differ ({len(actual)}B vs {len(expected)}B)"
            )
            continue
        hd = time_op(
            lambda: _template_render(capsule, dict(ours_ctx)), min_seconds, repeats
        )
        hf = time_op(
            lambda: render_hf(hf_template, **dict(fixture_ctx)), min_seconds, repeats
        )
        rows.append(
            Measurement(
                template=path.stem,
                scenario=scenario.key,
                hd_micros=hd.micros,
                hf_micros=hf.micros,
                hd_spread=hd.spread,
                hf_spread=hf.spread,
                output_bytes=len(actual),
            )
        )
    if not rows:
        return TemplateOutcome(path.stem, (), None, "; ".join(reasons))

    # Compile is measured ONCE per template: it does not depend on the input,
    # so timing it per scenario would report the same number eight times with
    # more noise and eight times the cost.
    compiled = CompileMeasurement(
        template=path.stem,
        hd_micros=time_op(
            lambda: _template_compile(source, str(path)), min_seconds, repeats
        ).micros,
        hf_micros=time_op(lambda: compile_hf(source), min_seconds, repeats).micros,
    )
    return TemplateOutcome(path.stem, tuple(rows), compiled)


def measure_corpus(
    limit: int = 0, min_seconds: float = 0.05, repeats: int = 3, workers: int = 0
) -> CorpusResult:
    """The whole grid: every template, every scenario, both engines."""
    paths = sorted(CORPUS.glob("*.jinja"))
    if limit:
        paths = paths[:limit]
    result = CorpusResult()
    jobs = [(str(p), min_seconds, repeats) for p in paths]
    max_workers = workers or min(16, (os.cpu_count() or 4))
    with ProcessPoolExecutor(max_workers=max_workers) as pool:
        for outcome in pool.map(measure_template, jobs, chunksize=2):
            if outcome.excluded:
                result.excluded[outcome.template] = outcome.excluded
                continue
            result.measurements.extend(outcome.measurements)
            if outcome.compiled is not None:
                result.compiles.append(outcome.compiled)
    return result
