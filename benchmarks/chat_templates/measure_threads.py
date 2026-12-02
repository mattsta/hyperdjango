"""
How far does each engine scale when threads are added?

Single-thread latency and concurrent throughput can point in opposite
directions, and for a template engine under free-threaded CPython the second
one is the whole argument: a server does not render one prompt, it renders many
at once. An engine that is faster alone and flat under concurrency is not
faster where it is used.

Both engines are driven through the SAME harness (`scripts/_scaling.py`), which
gives every thread its own templates and its own context and takes the median
of alternating passes — a single ordered sweep reports clock ramp and allocator
drift as if they were properties of thread count.

A control workload runs through that same harness and touches nothing shared.
It is the honesty check: if the control does not scale, the machine is
saturated and nothing said about either engine is available from this run.
"""

from __future__ import annotations

import copy
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "scripts"))

from _scaling import measure_control, measure_scaling  # noqa: E402
from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_alias,
    _template_compile,
    _template_render,
)
from probe_compat import context_for  # noqa: E402

CORPUS = HERE / "templates_top"


def deep_private(value):
    """Copy a fixture so no leaf object is shared between threads.

    `dict(base)` gives each thread its own mapping and the SAME message
    objects inside it, so every variable read increments a reference count all
    cores are writing to. That is the fixture contending, not the engine, and
    it does not look like a mistake in the results — it looks like the engine
    failing to scale. Measured here as single-turn throughput rising to
    407,914/s on four threads and falling to 259,124/s on eight.

    `copy.deepcopy` is not enough: strings and integers are atomic to it, so
    every "private" context still handed every thread the same string objects.
    Strings are rebuilt through a join so the result is a distinct object with
    an equal value. Small integers are immortal and cannot be made private,
    but immortal objects are not reference counted, so they cost nothing.
    """
    if isinstance(value, str):
        return "".join([value])
    if isinstance(value, dict):
        return {deep_private(k): deep_private(v) for k, v in value.items()}
    if isinstance(value, list):
        return [deep_private(v) for v in value]
    if isinstance(value, tuple):
        return tuple(deep_private(v) for v in value)
    return copy.deepcopy(value)


@dataclass(frozen=True, slots=True)
class ScalingSeries:
    """One engine's throughput at each thread count."""

    engine: str
    threads: tuple[int, ...]
    renders_per_sec: tuple[float, ...]

    @property
    def baseline(self) -> float:
        return self.renders_per_sec[0] if self.renders_per_sec else 0.0

    @property
    def speedups(self) -> tuple[float, ...]:
        base = self.baseline
        return tuple(r / base if base else 0.0 for r in self.renders_per_sec)

    @property
    def efficiencies(self) -> tuple[float, ...]:
        base = self.baseline
        return tuple(
            (r / (base * n)) if base and n else 0.0
            for r, n in zip(self.renders_per_sec, self.threads)
        )


@dataclass(frozen=True, slots=True)
class ScenarioScaling:
    """Both engines at every thread count, on ONE input shape."""

    scenario: str
    label: str
    templates: int
    hyperdjango: ScalingSeries
    jinja2: ScalingSeries

    def ahead_by(self, index: int) -> float:
        theirs = self.jinja2.renders_per_sec[index]
        return self.hyperdjango.renders_per_sec[index] / theirs if theirs else 0.0


@dataclass(frozen=True, slots=True)
class ScalingComparison:
    """Both engines and the control, across input shapes, through one harness.

    Concurrency is measured per SHAPE rather than once, because the shapes
    differ by more than an order of magnitude in what a render costs — a
    four-message exchange and a 129-message conversation are not the same
    workload, and a single concurrency figure taken from one of them describes
    the other badly in whichever direction it was chosen.
    """

    threads: tuple[int, ...]
    control_speedups: tuple[float, ...]
    per_scenario: tuple[ScenarioScaling, ...]

    def headline(self) -> ScenarioScaling | None:
        """The shape a high-QPS serving path actually looks like.

        The lightest measured shape: it is where per-render overhead is most
        exposed and where a fleet runs the most requests per second, so it is
        the one a capacity number should come from.
        """
        if not self.per_scenario:
            return None
        return max(self.per_scenario, key=lambda s: s.hyperdjango.renders_per_sec[0])


def pick_template_names(count: int, fixture_name: str) -> list[str]:
    """The STEMS of the templates `_pick_templates` would choose.

    The process measurement runs its templates in child interpreters, which
    take names on a command line rather than sources. Selecting through the
    same rule keeps the thread and process figures comparable — measuring a
    different set of templates each way would make the two numbers describe
    different work and invite exactly the reconciliation this suite exists to
    avoid.
    """
    engine = build_engine()
    env = build_hf_environment()
    ctx = context_for(fixture_by_name(fixture_name))
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)

    names: list[str] = []
    for path in sorted(CORPUS.glob("*.jinja")):
        if len(names) >= count:
            break
        source = path.read_text(encoding="utf-8")
        try:
            ours = engine.render_string(source, dict(render_ctx))
            theirs = env.from_string(source).render(**dict(ctx))
        except Exception:  # noqa: BLE001 - either refusing disqualifies it
            continue
        if ours == theirs:
            names.append(path.stem)
    return names


def _pick_templates(
    count: int, fixture_name: str, only: str = ""
) -> tuple[list[str], object]:
    """Templates BOTH engines render identically on this input.

    Both have to accept it or the two sides are not doing the same work, and a
    template that refuses is not measurable throughput — it leaves through an
    error path in each engine, which would compare their exception handling.

    `only` names one specific template instead of taking the corpus in order —
    the hot-path measurement is defined by which template it runs, and letting
    alphabetical order pick would measure whichever model name sorts first.
    """
    engine = build_engine()
    env = build_hf_environment()
    ctx = context_for(fixture_by_name(fixture_name))
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)

    paths = [CORPUS / f"{only}.jinja"] if only else sorted(CORPUS.glob("*.jinja"))
    sources: list[str] = []
    for path in paths:
        if len(sources) >= count:
            break
        source = path.read_text(encoding="utf-8")
        try:
            ours = engine.render_string(source, dict(render_ctx))
            theirs = env.from_string(source).render(**dict(ctx))
        except Exception:  # noqa: BLE001 - either refusing disqualifies it
            continue
        if ours == theirs:
            sources.append(source)
    return sources, ctx


def measure_scaling_comparison(
    threads: tuple[int, ...] = (1, 2, 4, 8),
    seconds: float = 1.0,
    templates: int = 8,
    # EVERY corpus input shape, not a selection. Concurrency is the product's
    # argument, and a shape measured only at one thread reports a number the
    # page then has to present as "per thread" — a reduction. Measuring the
    # full 1/2/4/8 curve for all of them lets every table state full
    # concurrent throughput.
    shapes: tuple[tuple[str, str], ...] = (
        ("single_turn", "Single turn", "plain_1"),
        ("multiturn_8", "Chat, 17 messages", "multiturn_8"),
        ("multiturn_64", "Long context, 129 messages", "multiturn_64"),
        ("tools", "Tool calling", "tools"),
        ("tools_rich", "Rich tool schemas", "tools_rich_schema"),
        ("reasoning", "Reasoning enabled", "reasoning"),
        ("rag", "RAG documents", "documents_rag"),
        ("vision", "Vision content", "vision_image_url"),
    ),
    repeats: int = 3,
) -> ScalingComparison:
    """Both engines across `threads` on each shape, plus the one control.

    The control is measured once rather than per shape: it is arithmetic on
    thread-local values and does not vary with the template workload, so
    repeating it would only spend time restating the same ceiling.
    """
    per: list[ScenarioScaling] = []
    for key, label, fixture in shapes:
        per.append(
            _measure_one_shape(
                key, label, fixture, threads, seconds, templates, repeats
            )
        )
    # The HOT PATH: one template, rendered flat out — a server fronting one
    # model, which is what most serving deployments are. The rotation shapes
    # above answer "a mixed fleet"; this answers "the machine's ceiling", and
    # it is the configuration where the engine peaks (2.3M+ renders/sec at 8
    # threads). Left out, the suite's best number lived only in a side
    # benchmark's log file.
    per.append(
        _measure_one_shape(
            "hot_single",
            "Hot path (one template)",
            "plain_1",
            threads,
            seconds,
            1,
            repeats,
            only="Qwen_Qwen3-4B-Instruct-2507",
        )
    )
    control = measure_control(threads=threads, seconds=seconds)
    return ScalingComparison(
        threads=threads,
        control_speedups=tuple(control.speedup_at(n) for n in threads),
        per_scenario=tuple(p for p in per if p is not None),
    )


def _measure_one_shape(
    key: str,
    label: str,
    fixture_name: str,
    threads: tuple[int, ...],
    seconds: float,
    templates: int,
    repeats: int,
    only: str = "",
) -> ScenarioScaling:
    """Both engines across `threads`, on one input shape."""
    sources, ctx = _pick_templates(templates, fixture_name, only)
    engine = build_engine()
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)

    shared = [_template_compile(s, "<scaling>") for s in sources]
    for capsule in shared:
        _pin_object(capsule)  # as TemplateEngine pins anything it caches

    def make_ours(index: int):
        # Applied on the WORKER: undefined mode, the sandbox, autoescape and
        # the loader reach thread-local state only through an engine render,
        # and the measured loop calls the native entry point directly.
        engine.render_string("warm", {})
        own = [_template_alias(cap) for cap in shared]
        # Deep-private, not `dict(...)`: a shallow copy shares every message
        # object between threads, and the contended refcounts on them are what
        # gets measured instead of the engine.
        local_ctx = deep_private(render_ctx)
        render = _template_render
        count = len(own)
        state = [0]

        def work(_i: int) -> None:
            state[0] += 1
            render(own[state[0] % count], local_ctx)

        return work

    def make_theirs(index: int):
        # A fresh Environment per thread: a Jinja2 Template holds a reference
        # to its environment, so sharing one would leave contention in place
        # that has nothing to do with rendering.
        env = build_hf_environment()
        own = [env.from_string(s) for s in sources]
        # Same treatment for the reference, or the comparison would hand one
        # engine private data and the other shared data.
        local_ctx = deep_private(ctx)
        count = len(own)
        state = [0]

        def work(_i: int) -> None:
            state[0] += 1
            own[state[0] % count].render(**local_ctx)

        return work

    ours = measure_scaling(make_ours, threads, seconds, f"hyperdjango/{key}", repeats)
    theirs = measure_scaling(make_theirs, threads, seconds, f"jinja2/{key}", repeats)
    return ScenarioScaling(
        scenario=key,
        label=label,
        templates=len(sources),
        hyperdjango=ScalingSeries(
            "hyperdjango", threads, tuple(p.ops_per_sec for p in ours.points)
        ),
        jinja2=ScalingSeries(
            "jinja2", threads, tuple(p.ops_per_sec for p in theirs.points)
        ),
    )
