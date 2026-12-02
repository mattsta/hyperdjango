"""
Concurrent render throughput: does it scale with threads, or contend?

Every other benchmark here is single-threaded, which measures the wrong thing
for the actual workload — many threads rendering different templates with
different contexts at the same time. Single-thread latency and concurrent
throughput can point in opposite directions: a render that is fast alone but
touches shared refcounted state will flatten out as threads are added, and
under free-threaded CPython that flattening is the whole game.

Reported per thread count:

    renders/sec     aggregate across all threads
    efficiency      throughput(N) / (N * throughput(1)). 1.00 is linear
                    scaling; 0.50 means half of each added thread is wasted.
    peak live       high-water memory during the concurrent phase, which is
                    what N in-flight renders actually cost the box.

Both engines are driven identically: compiled once up front, then rendered in
a tight loop for a fixed wall-clock budget per point, so a slow engine simply
completes fewer renders rather than taking longer to measure.

Each thread renders a DIFFERENT template so the run cannot be flattered by a
single hot template sitting in one cache line.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bench_concurrent.py
    uv run --no-sync python benchmarks/chat_templates/bench_concurrent.py --threads 1,4,16
"""

import argparse
import gc
import json
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# The threading harness is shared with the concurrency TESTS rather than
# duplicated here. Two copies would drift, and the properties it gets right —
# one workload per thread, a calibrated batch — are exactly the ones whose
# absence produced wrong conclusions.
sys.path.insert(0, str(HERE.parent.parent / "scripts"))

from _scaling import run_once  # noqa: E402
from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import build_hf_environment  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_alias,
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)
from measure_threads import deep_private  # noqa: E402
from probe_compat import context_for  # noqa: E402


@dataclass(slots=True)
class Point:
    """One (engine, thread count) measurement."""

    engine: str
    threads: int
    renders: int
    seconds: float
    peak_live_bytes: int = 0

    @property
    def per_sec(self) -> float:
        return self.renders / self.seconds if self.seconds > 0 else 0.0


@dataclass(slots=True)
class Series:
    """All thread counts for one engine, with scaling derived from 1 thread."""

    engine: str
    points: list[Point] = field(default_factory=list)

    @property
    def baseline(self) -> float:
        for p in self.points:
            if p.threads == 1:
                return p.per_sec
        return 0.0

    def efficiency(self, point: Point) -> float:
        base = self.baseline
        if base <= 0 or point.threads <= 0:
            return 0.0
        return point.per_sec / (base * point.threads)


@dataclass(frozen=True, slots=True)
class Rejected:
    """A template dropped from the run, and what refused it."""

    name: str
    reason: str


def select_templates(
    paths: list[Path], ctx: dict[str, object], want: int
) -> tuple[list[str], list[str], list[Rejected]]:
    """The first `want` templates BOTH engines render with this fixture.

    A chat template is allowed to reject its input — `raise_exception` on
    non-alternating roles is the commonest — and one that does is not
    measurable work: it leaves through an error path in each engine and would
    compare their exception handling rather than their rendering. Taking a
    fixed slice of the corpus and hoping meant one such template ended the
    whole run with a traceback.

    Both engines have to accept it, or the two sides would not be rendering
    the same set. Whatever is dropped is REPORTED, so a corpus that stops
    accepting the fixture cannot quietly become a smaller benchmark.
    """
    engine = build_engine()
    env = build_hf_environment()
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)

    sources: list[str] = []
    names: list[str] = []
    rejected: list[Rejected] = []
    for path in paths:
        if len(sources) >= want:
            break
        source = path.read_text(encoding="utf-8")
        try:
            engine.render_string(source, render_ctx)
        except Exception as exc:  # noqa: BLE001 - any refusal disqualifies it
            rejected.append(Rejected(path.stem, f"hyperdjango: {exc}"))
            continue
        try:
            env.from_string(source).render(**ctx)
        except Exception as exc:  # noqa: BLE001 - same rule for the reference
            rejected.append(Rejected(path.stem, f"jinja2: {exc}"))
            continue
        sources.append(source)
        names.append(path.stem)
    return sources, names, rejected


def per_thread_contexts(
    base: dict[str, object], threads: int, private: bool
) -> list[dict[str, object]]:
    """One context per thread, sharing or not sharing the values inside.

    A shallow `dict(base)` gives each thread its own mapping but the SAME
    message objects, so every lookup increfs an object all threads touch. On
    free-threaded CPython that is a contended atomic on a shared cache line,
    and it dominates any engine cost — the measurement would be of the fixture,
    not of the renderer.

    Both shapes are real. Requests carrying their own payload (a chat with that
    user's messages) are the private shape; a template reading process-wide
    config is the shared one. Measuring them separately is the only way to say
    which side a scaling limit lives on.
    """
    if not private:
        return [dict(base) for _ in range(threads)]
    return [_deep_private(base) for _ in range(threads)]


# One implementation, in `measure_threads`, because two copies of a rule this
# subtle drift: the suite had a shallow copy here for weeks and reported the
# fixture's contention as the engine's scaling ceiling.
_deep_private = deep_private


def _run_threads(make_work, threads: int, seconds: float) -> tuple[int, float]:
    """Adapter onto the shared harness in `scripts/_scaling.py`.

    The harness lives with the concurrency tests so both use one
    implementation; this only reshapes its result for the call sites here.
    """
    point = run_once(make_work, threads, seconds)
    return point.operations, point.seconds


def measure_hd(
    sources: list[str],
    ctx: dict[str, object],
    threads: int,
    seconds: float,
    private: bool,
    own_templates: bool,
) -> Point:
    engine = build_engine()
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)
    # `own_templates` compiles a separate copy per thread. A compiled template
    # is immutable and safe to share, so sharing is what a server does — but a
    # shared PyObject is also a shared refcount, and on a free-threaded build
    # that is a contended atomic on one cache line. Compiling per thread costs
    # memory and buys nothing semantically; it exists purely to tell "the
    # engine does not scale" apart from "sharing this object does not scale".
    if own_templates:
        per_thread_caps = [
            [_template_compile(s, "<conc>") for s in sources] for _ in range(threads)
        ]
    else:
        # What the engine actually does: compile ONCE, pin it, and give each
        # thread its own handle to it. Handing every thread the same handle
        # object measures a configuration the platform no longer ships, and it
        # is the configuration that does not scale — so it would report a
        # regression that exists only in the benchmark.
        shared = [_template_compile(s, "<conc>") for s in sources]
        for cap in shared:
            _pin_object(cap)  # as TemplateEngine pins anything it caches
        per_thread_caps = [
            [_template_alias(cap) for cap in shared] for _ in range(threads)
        ]
    capsules = per_thread_caps[0]
    for cap in capsules:  # warm the per-thread buffer pools
        _template_render(cap, render_ctx)

    contexts = per_thread_contexts(render_ctx, threads, private)
    # Every thread rotates through EVERY template. Indexing by thread id
    # instead would make each thread count render a different mix — at one
    # thread only template 0, at eight a spread of eight — so the baseline the
    # efficiency figures divide by would not be the same work.

    def make_work(index: int):
        # Runs ON the worker thread, which is what makes the next line matter.
        #
        # Part of the engine's configuration is baked into a template when it
        # is compiled — block trimming changes what the tokenizer emits, so it
        # travels with the compiled object. The REST is applied per render into
        # thread-local state: undefined mode, the sandbox, autoescape, the
        # safety limits, the delimiters, and the loader. It gets there only
        # through `TemplateEngine`, and the measured loop below calls
        # `_template_render` directly.
        #
        # So a worker that has never rendered through the engine holds the
        # defaults for all of those — silent undefined instead of strict, no
        # sandbox, escaping on, and no loader, which is what `include` and
        # `extends` resolve through. That is not the configuration the
        # correctness probe validates, and measuring it reports rather than
        # fails. `scripts/test_render_thread_config.py` pins this down.
        #
        # One render through the engine, on this thread, before the closure is
        # built. It is outside the measured window: `run_once` calls make_work
        # before the barrier.
        engine.render_string("warm", {})

        # Everything else this thread needs, bound as locals of its own
        # closure: its capsules, its context, its render entry point. No
        # module-scope lookup and no object another thread also holds.
        own = per_thread_caps[index]
        ctx_local = contexts[index]
        render = _template_render
        count = len(own)
        state = [0]

        def work(_i: int) -> None:
            state[0] += 1
            render(own[state[0] % count], ctx_local)

        return work

    def collect_peak(_index: int) -> float:
        # Runs ON the worker. The allocator counters are threadlocal, so this
        # is the only place they can be read for a render that happened here.
        # Resetting and reading them on the main thread — which is what this
        # used to do — reported the main thread's SETUP as the workers' render
        # memory, a fabricated figure that grew with thread count because more
        # threads meant more setup.
        _a, _f, _ab, _fb, _live, peak = _template_alloc_stats()
        return float(peak)

    def make_work_measured(index: int):
        _template_alloc_reset()  # on the worker, before its warm-up
        return make_work(index)

    point = run_once(make_work_measured, threads, seconds, collect_peak)
    return Point(
        "hyperdjango", threads, point.operations, point.seconds, int(point.collected)
    )


def measure_hf(
    sources: list[str],
    ctx: dict[str, object],
    threads: int,
    seconds: float,
    private: bool,
    own_templates: bool,
) -> Point:
    if own_templates:
        # A fresh Environment too: Jinja2 Templates hold a reference to theirs,
        # so sharing the environment would leave the same contention in place.
        per_thread = [
            [build_hf_environment().from_string(s) for s in sources]
            for _ in range(threads)
        ]
    else:
        env = build_hf_environment()
        shared = [env.from_string(s) for s in sources]
        per_thread = [shared] * threads
    for t in per_thread[0]:
        t.render(**ctx)
    contexts = per_thread_contexts(ctx, threads, private)

    def make_work(index: int):
        own = per_thread[index]
        ctx_local = contexts[index]
        count = len(own)
        state = [0]

        def work(_i: int) -> None:
            state[0] += 1
            own[state[0] % count].render(**ctx_local)

        return work

    renders, elapsed = _run_threads(make_work, threads, seconds)
    return Point("huggingface", threads, renders, elapsed)


def measure_control(threads: int, seconds: float) -> Point:
    """A workload with no shared state at all, through the same harness.

    Neither engine responded to making contexts private or templates
    per-thread, and both flattened identically — a pattern that points at
    something common to both, and the harness is the most common thing of all.
    This is the control: pure arithmetic on thread-local values, touching no
    object any other thread can see. If THIS does not scale, the measurement
    is broken and no conclusion about either engine is available.
    """

    def make_work(_index: int):
        rng = range(200)

        def work(_i: int) -> None:
            total = 0
            for i in rng:
                total += i * i
            if total < 0:  # keep the loop from being optimised away
                raise AssertionError

        return work

    renders, elapsed = _run_threads(make_work, threads, seconds)
    return Point("control", threads, renders, elapsed)


def measure_ffi_floor(threads: int, seconds: float) -> Point:
    """A native call that does essentially nothing, through the same harness.

    Rendering an 8-byte template does not scale while rendering a 64 KB one
    scales 4.5x, which says the limit is per-CALL, not per-byte. This isolates
    the call itself: `_template_alloc_stats()` reads six threadlocal counters
    and builds a tuple, touching no template, no context and no shared state.

    A ceiling here that a per-thread binding cannot lift would belong to the
    Python-to-C boundary rather than to the template engine.
    """

    def make_work(_index: int):
        stats = _template_alloc_stats  # local: no module-scope load per call

        def work(_i: int) -> None:
            stats()

        return work

    calls, elapsed = _run_threads(make_work, threads, seconds)
    return Point("ffi-floor", threads, calls, elapsed)


def measure_stdlib_floor(threads: int, seconds: float) -> Point:
    """The same call-rate test against a C function we did not write.

    If our native call has a scaling ceiling, the next question is whether it
    is ours. `math.sqrt` is about as small as a C function gets and belongs to
    the standard library, so it answers that without any of our code involved.
    """

    def make_work(_index: int):
        sqrt = math.sqrt  # local: the attribute lookup is not per call

        def work(_i: int) -> None:
            sqrt(2.0)

        return work

    calls, elapsed = _run_threads(make_work, threads, seconds)
    return Point("stdlib-floor", threads, calls, elapsed)


def sweep_output_size(counts: list[int], seconds: float) -> None:
    """Does scaling depend on how much output a render produces?

    The control workload allocates and frees Python objects at a high rate and
    scales fine, so object churn alone is not the limit. The one thing a render
    does that the control does not is produce a large string — and large
    allocations leave the per-thread small-object pools for the system
    allocator, which is shared.

    Rendering a template whose only job is to emit N bytes isolates that: if
    the small-output row scales and the large-output row does not, the limit is
    allocation size, not the engine.
    """
    print(f"\n{'=' * 66}")
    print("output-size sweep: aggregate speedup vs 1 thread, by output bytes\n")
    sizes = (8, 512, 4096, 65536)
    header = "".join(f"{t:>10}t" for t in counts)
    print(f"{'out bytes':<12}{header}")

    engine = build_engine()
    ctx = dict(engine._globals)

    def row_for(size: int, own_capsule: bool, alias: bool = False) -> list[float]:
        source = "x" * size
        shared_cap = _template_compile(source, "<sweep>")
        # Pinned, because that is what TemplateEngine does to anything entering
        # its cache — the shared row should model the shipped configuration,
        # not a shape no server runs.
        _pin_object(shared_cap)
        _template_render(shared_cap, ctx)
        out: list[float] = []
        for threads in counts:
            per_thread_ctx = [dict(ctx) for _ in range(threads)]
            if own_capsule:
                caps = [_template_compile(source, "<sweep>") for _ in range(threads)]
            elif alias:
                # Distinct handle objects, one compiled template behind them.
                caps = [_template_alias(shared_cap) for _ in range(threads)]
            else:
                caps = [shared_cap] * threads
            for cap in caps:
                _template_render(cap, ctx)

            def make_work(index: int, cs=caps, ctxs=per_thread_ctx):
                cap_local = cs[index]
                ctx_local = ctxs[index]
                render = _template_render

                def work(_i: int) -> None:
                    render(cap_local, ctx_local)

                return work

            renders, elapsed = _run_threads(make_work, threads, seconds)
            out.append(renders / elapsed if elapsed > 0 else 0.0)
        return out

    for size in sizes:
        row = row_for(size, own_capsule=False)
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{size:<12}{cells}")

    print(
        "\nA row that climbs means renders of that size scale; a flat row "
        "means\nthey serialize. Compare against the control's speedup above."
    )

    # The same sweep with a PRIVATE capsule per thread. Passing a Python object
    # to a function increfs it, so one shared capsule means every thread is
    # writing to the same refcount field — one cache line, bounced between
    # cores on every render. That cost is fixed per call, so it is invisible
    # when a render does a lot of work and dominant when it does very little,
    # which is the shape of the rows above.
    # One template, a distinct handle per thread. Isolates the handle object
    # from the memory it points at — the two things that differ between the
    # rows above and below.
    print(f"\n{'out bytes':<12}{header}   (aliased handle, ONE shared template)")
    for size in sizes:
        row = row_for(size, own_capsule=False, alias=True)
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{size:<12}{cells}")

    # The engine's own path, which is what applications actually call. It
    # compiles once into the shared cache and hands each thread its own handle,
    # so this row is the shipped behaviour rather than a laboratory shape.
    print(f"\n{'out bytes':<12}{header}   (TemplateEngine.render_string, shipped path)")
    for size in sizes:
        source = "y" * size
        eng = build_engine()
        eng.render_string(source, {})  # compile + cache before timing

        def make_engine_work(_index: int, src=source, e=eng):
            render_string = e.render_string
            local_ctx: dict[str, object] = {}

            def work(_i: int) -> None:
                render_string(src, local_ctx)

            return work

        row = []
        for threads in counts:
            ops, elapsed = _run_threads(make_engine_work, threads, seconds)
            row.append(ops / elapsed if elapsed > 0 else 0.0)
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{size:<12}{cells}")

    print(f"\n{'out bytes':<12}{header}   (private capsule per thread)")
    for size in sizes:
        row = row_for(size, own_capsule=True)
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{size:<12}{cells}")
    print(
        "\nIf these rows climb where the shared-capsule rows were flat, the "
        "limit\nis the refcount on the shared template object, not the "
        "render path."
    )


def measure_alloc_floor(threads: int, seconds: float, size: int) -> Point:
    """Allocating one byte string per operation, and nothing else.

    Reading the render path end to end (docs/design/template-render-call-path.md)
    leaves exactly three shared things a render touches: the capsule's
    refcount, the context values' refcounts, and the output PyBytes it
    allocates. The first two have been tested and cleared. This is the third,
    with no template, no context and no native call involved — just an
    allocation the size of a render's output.
    """

    def make_work(_index: int):
        n = size

        def work(_i: int) -> None:
            b = bytes(n)
            if len(b) < 0:  # keep the allocation from being elided
                raise AssertionError

        return work

    ops, elapsed = _run_threads(make_work, threads, seconds)
    return Point("alloc-floor", threads, ops, elapsed)


class _SharedConfig:
    """Stand-in for a shared engine object, with the same shape of attributes."""

    def __init__(self) -> None:
        self.block_start = "{%"
        self.block_end = "%}"
        self.var_start = "{{"
        self.var_end = "}}"
        self.comment_start = "{#"
        self.comment_end = "#}"
        self.sandboxed = False
        self.trim_blocks = True
        self.lstrip_blocks = True
        self.autoescape = False
        self.max_string_len = 1 << 20


def measure_attr_floor_n(threads: int, seconds: float, reads: int) -> Point:
    """Scaling as a function of HOW MANY shared attribute reads per operation.

    Knowing that shared reads are expensive is not enough to act on: the
    question a hot path actually faces is how many it can afford. This sweeps
    the count so the answer is a number rather than a principle.
    """
    shared = _SharedConfig()
    names = (
        "block_start",
        "block_end",
        "var_start",
        "var_end",
        "comment_start",
        "comment_end",
        "sandboxed",
        "trim_blocks",
        "lstrip_blocks",
        "autoescape",
        "max_string_len",
    )[:reads]

    def make_work(_index: int):
        obj = shared
        fields = names
        getattr_ = getattr

        def work(_i: int) -> None:
            for name in fields:
                if getattr_(obj, name) is None:
                    raise AssertionError

        return work

    ops, elapsed = _run_threads(make_work, threads, seconds)
    return Point("attr-floor", threads, ops, elapsed)


def decompose_render_string(counts: list[int], seconds: float) -> None:
    """Measure each STAGE of the shipped render path separately.

    Annotating candidate sites and re-measuring the whole path after each one
    is guesswork with extra steps: the total moves a little and never says
    which stage moved. This runs the stages independently through the same
    threaded harness, so the one that fails to scale is identified rather than
    inferred.

    Stages, in the order `render_string` performs them.
    """
    from hyperdjango.templating import (
        _thread_state,  # noqa: PLC0415 — internals under test
    )

    engine = build_engine()
    source = "x" * 512
    engine.render_string(source, {})  # compile, cache, warm every path

    state = _thread_state(engine)
    handle = next(iter(state.handles.values()))
    globals_dict = engine._globals

    def stage_globals_copy(_index: int):
        g = globals_dict

        def work(_i: int) -> None:
            ctx = dict(g)
            if ctx is None:
                raise AssertionError

        return work

    def stage_thread_state(_index: int):
        eng = engine
        lookup = _thread_state

        def work(_i: int) -> None:
            if lookup(eng) is None:
                raise AssertionError

        return work

    def stage_native_render(_index: int):
        cap = handle
        ctx = dict(globals_dict)
        render = _template_render

        def work(_i: int) -> None:
            render(cap, ctx)

        return work

    def stage_method_lookup(_index: int):
        eng = engine

        def work(_i: int) -> None:
            if eng._render_string_native is None:
                raise AssertionError

        return work

    def stage_full(_index: int):
        render_string = engine.render_string
        src = source
        ctx: dict[str, object] = {}

        def work(_i: int) -> None:
            render_string(src, ctx)

        return work

    def stage_tls_read(_index: int):
        # `threading.local` attribute access alone. `_thread_state` measured
        # well under linear, and it is two things: this, and a dict lookup.
        # They have to be separated before either is blamed.
        from hyperdjango.templating import _engine_tls  # noqa: PLC0415

        tls = _engine_tls
        # Populate this thread's slot first: on a fresh thread the attribute is
        # None, and asserting on it killed every worker and reported 0.00x —
        # a broken probe, not a broken threading.local.
        tls.states = {}
        sink = []

        def work(_i: int) -> None:
            sink.append(tls.states)
            sink.clear()

        return work

    def stage_owned_dict_read(_index: int):
        # The control for the stage above: the same lookup shape against a
        # plain dict this thread owns.
        table = {id(engine): object()}
        key = id(engine)

        def work(_i: int) -> None:
            if table.get(key) is None:
                raise AssertionError

        return work

    def stage_thread_renderer(_index: int):
        # The thread-owned renderer: no threading.local, no shared lookup.
        render = engine.thread_renderer(source)
        ctx: dict[str, object] = {}

        def work(_i: int) -> None:
            render(ctx)

        return work

    stages = (
        ("engine.thread_renderer", stage_thread_renderer),
        ("threading.local attribute read", stage_tls_read),
        ("thread-owned dict.get", stage_owned_dict_read),
        ("dict(self._globals) [off path]", stage_globals_copy),
        ("_thread_state(self)", stage_thread_state),
        ("self._render_string_native lookup", stage_method_lookup),
        ("_template_render(handle, ctx)", stage_native_render),
        ("full render_string", stage_full),
    )

    print(f"\n{'=' * 66}")
    print("render_string decomposed: aggregate speedup vs 1 thread, per stage\n")
    header = "".join(f"{t:>10}t" for t in counts)
    print(f"{'stage':<36}{header}")
    for name, factory in stages:
        row = []
        for threads in counts:
            ops, elapsed = _run_threads(factory, threads, seconds)
            row.append(ops / elapsed if elapsed > 0 else 0.0)
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{name:<36}{cells}")
    print(
        "\nThe stage that does not climb is the one to fix. A stage that "
        "climbs\nis not the problem no matter how expensive it looks at one "
        "thread."
    )


def _fmt(n: float) -> str:
    if abs(n) >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f}M"
    if abs(n) >= 1024:
        return f"{n / 1024:.0f}K"
    return f"{n:.0f}B"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(HERE / "templates_top"))
    parser.add_argument(
        "--threads", default="1,2,4,8,16,24", help="comma-separated thread counts"
    )
    parser.add_argument(
        "--seconds", type=float, default=1.5, help="timed window per point"
    )
    parser.add_argument(
        "--templates",
        type=int,
        default=8,
        help="distinct templates cycled across threads",
    )
    parser.add_argument("--fixture", default="multiturn_8")
    parser.add_argument(
        "--context",
        choices=("private", "shared"),
        default="private",
        help="private: each thread owns its context data "
        "(per-request payload). shared: all threads read "
        "the same objects (process-wide config).",
    )
    parser.add_argument(
        "--gc",
        choices=("on", "off"),
        default="on",
        help="off: disable the cyclic GC for the measured "
        "window. Both engines allocate Python objects per "
        "render, and a stop-the-world collection "
        "serialises every thread at once — which is what "
        "a flat curve in both engines looks like.",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="passes over the thread list, alternating "
        "direction; the reported point is the median",
    )
    parser.add_argument(
        "--decompose",
        action="store_true",
        help="measure each stage of the shipped render path "
        "separately, to identify which one does not scale",
    )
    parser.add_argument(
        "--sweep-output",
        action="store_true",
        help="also sweep render output size against thread "
        "count, to test whether scaling depends on "
        "allocation size",
    )
    parser.add_argument(
        "--share",
        choices=("templates", "per-thread"),
        default="templates",
        help="templates: one compiled template shared by all "
        "threads (what a server does). per-thread: a "
        "private copy each, to isolate refcount "
        "contention on the shared object.",
    )
    args = parser.parse_args()
    private = args.context == "private"
    own_templates = args.share == "per-thread"

    paths = sorted(Path(args.dir).glob("*.jinja"))
    if not paths:
        print(f"No templates in {args.dir}")
        return 1
    ctx = context_for(fixture_by_name(args.fixture))
    sources, names, rejected = select_templates(paths, ctx, args.templates)
    if not sources:
        print(f"No template in {args.dir} renders with fixture {args.fixture}")
        return 1
    counts = [int(x) for x in args.threads.split(",")]

    cpus = os.cpu_count() or 0
    print(
        f"{len(sources)} templates | {args.seconds}s per point | "
        f"threads {counts} | {args.context} context | {cpus} logical CPUs\n"
        "efficiency = throughput(N) / (N x throughput(1)); 1.00 is linear.\n"
        "Beyond the CPU count, efficiency SHOULD fall — threads are sharing\n"
        "cores. Read the curve up to that point; past it, look at whether\n"
        "aggregate throughput holds flat or collapses.\n"
    )
    # Which templates, by name. The set is chosen at run time now, so two runs
    # of "the same benchmark" can measure different work — and a throughput
    # number is only comparable to one measured on the same set.
    print("  measuring: " + ", ".join(names))
    if rejected:
        print(
            f"  {len(rejected)} template(s) skipped — the fixture is not "
            f"input either engine accepts for them:"
        )
        for drop in rejected:
            print(f"    {drop.name:<44} {drop.reason[:60]}")
    print()

    # Discarded warm-up at the first thread count. Whatever the first timed
    # point pays for — page faults, frequency ramp, lazily built engine state —
    # is charged to the 1-thread baseline that every efficiency figure divides
    # by, which would understate scaling everywhere.
    measure_hd(sources, ctx, counts[0], args.seconds, private, own_templates)
    measure_hf(sources, ctx, counts[0], args.seconds, private, own_templates)

    if args.gc == "off":
        gc.disable()
        gc.freeze()  # move existing objects out of the collector's reach
        print("  cyclic GC disabled for this run\n")

    control = Series("control")
    measure_control(counts[0], args.seconds)  # discarded warm-up
    for threads in counts:
        control.points.append(measure_control(threads, args.seconds))
    print(
        f"{'threads':<9}{'control ops/s':>16}{'eff':>7}   "
        "(no shared state — this is the harness's ceiling)"
    )
    for p in control.points:
        print(f"{p.threads:<9}{p.per_sec:>16,.0f}{control.efficiency(p):>7.2f}")
    floor = Series("ffi-floor")
    measure_ffi_floor(counts[0], args.seconds)  # discarded warm-up
    for threads in counts:
        floor.points.append(measure_ffi_floor(threads, args.seconds))
    print(
        f"\n{'threads':<9}{'ffi calls/s':>16}{'eff':>7}   "
        "(trivial native call — the Python/C boundary alone)"
    )
    for p in floor.points:
        print(f"{p.threads:<9}{p.per_sec:>16,.0f}{floor.efficiency(p):>7.2f}")

    stdlib = Series("stdlib-floor")
    measure_stdlib_floor(counts[0], args.seconds)  # discarded warm-up
    for threads in counts:
        stdlib.points.append(measure_stdlib_floor(threads, args.seconds))
    print(
        f"\n{'threads':<9}{'math.sqrt/s':>16}{'eff':>7}   "
        "(a C function we did not write)"
    )
    for p in stdlib.points:
        print(f"{p.threads:<9}{p.per_sec:>16,.0f}{stdlib.efficiency(p):>7.2f}")

    print(
        f"\n{'threads':<9}{'bytes(2048)/s':>16}{'eff':>7}   "
        "(one allocation the size of a render's output)"
    )
    alloc = Series("alloc-floor")
    measure_alloc_floor(counts[0], args.seconds, 2048)  # discarded warm-up
    for threads in counts:
        alloc.points.append(measure_alloc_floor(threads, args.seconds, 2048))
    for p in alloc.points:
        print(f"{p.threads:<9}{p.per_sec:>16,.0f}{alloc.efficiency(p):>7.2f}")

    print(
        f"\n{'threads':<9}{'attr reads/s':>16}{'eff':>7}   "
        "(11 attribute reads off ONE shared object)"
    )
    attrs = Series("attr-floor")
    measure_attr_floor_n(counts[0], args.seconds, 11)  # discarded warm-up
    for threads in counts:
        attrs.points.append(measure_attr_floor_n(threads, args.seconds, 11))
    for p in attrs.points:
        print(f"{p.threads:<9}{p.per_sec:>16,.0f}{attrs.efficiency(p):>7.2f}")

    print(
        f"\n{'reads/op':<10}{''.join(f'{t:>10}t' for t in counts)}"
        "   (aggregate speedup by shared reads per operation)"
    )
    for reads in (1, 2, 4, 8):
        row = [measure_attr_floor_n(t, args.seconds, reads).per_sec for t in counts]
        base = row[0] if row and row[0] > 0 else 1.0
        cells = "".join(f"{v / base:>10.2f}x" for v in row)
        print(f"{reads:<10}{cells}")

    # Judge the control on AGGREGATE speedup, not efficiency. On a machine
    # with performance and efficiency cores, per-thread efficiency cannot
    # reach 1.0 no matter how clean the code is, so an efficiency threshold
    # would condemn a perfectly good harness. What the control has to show is
    # that adding threads adds work.
    control_speedup = (
        control.points[-1].per_sec / control.baseline if control.baseline else 0.0
    )
    print(
        f"\n  control aggregate speedup at {counts[-1]} threads: {control_speedup:.2f}x"
    )
    if control_speedup < 1.5:
        print(
            "  The control barely scales: the harness, not the engines, is\n"
            "  the limit. Engine numbers below are not usable."
        )
    else:
        print(
            "  The harness can scale, so a flat engine curve below is the\n"
            "  engine's own serialization, not a measurement artifact."
        )
    print()

    # Medians of several passes, alternating direction. One ordered pass per
    # point reports noise as signal, and anything that grows with elapsed time
    # lands entirely on whichever end of the thread list is measured last —
    # which is indistinguishable from a property of thread count, and was read
    # as one here.
    samples: dict[tuple[str, int], list[Point]] = {}
    for repeat in range(args.repeats):
        order = counts if repeat % 2 == 0 else list(reversed(counts))
        for threads in order:
            samples.setdefault(("hyperdjango", threads), []).append(
                measure_hd(sources, ctx, threads, args.seconds, private, own_templates)
            )
            samples.setdefault(("huggingface", threads), []).append(
                measure_hf(sources, ctx, threads, args.seconds, private, own_templates)
            )
        print(
            f"  ... pass {repeat + 1}/{args.repeats} "
            f"({'ascending' if repeat % 2 == 0 else 'descending'}) done",
            flush=True,
        )

    series = {
        "hyperdjango": Series("hyperdjango"),
        "huggingface": Series("huggingface"),
    }
    for name in series:
        for threads in counts:
            taken = sorted(samples[(name, threads)], key=lambda p: p.per_sec)
            series[name].points.append(taken[len(taken) // 2])

    print(
        f"\n{'threads':<9}{'HD rend/s':>12}{'eff':>7}{'HF rend/s':>12}"
        f"{'eff':>7}{'ratio':>8}{'HD peak':>10}"
    )
    for i, threads in enumerate(counts):
        hd = series["hyperdjango"].points[i]
        hf = series["huggingface"].points[i]
        ratio = hd.per_sec / hf.per_sec if hf.per_sec > 0 else 0.0
        print(
            f"{threads:<9}{hd.per_sec:>12,.0f}"
            f"{series['hyperdjango'].efficiency(hd):>7.2f}"
            f"{hf.per_sec:>12,.0f}"
            f"{series['huggingface'].efficiency(hf):>7.2f}"
            f"{ratio:>7.2f}x{_fmt(hd.peak_live_bytes):>10}"
        )

    top = max(counts)
    hd_top = series["hyperdjango"].points[counts.index(top)]
    hf_top = series["huggingface"].points[counts.index(top)]
    print(f"\n{'=' * 66}")
    print(
        f"at {top} threads: {hd_top.per_sec:,.0f} vs {hf_top.per_sec:,.0f} renders/sec "
        f"({hd_top.per_sec / hf_top.per_sec:.2f}x)"
        if hf_top.per_sec > 0
        else ""
    )
    print(
        f"scaling to {top} threads: ours {series['hyperdjango'].efficiency(hd_top):.2f}, "
        f"HuggingFace {series['huggingface'].efficiency(hf_top):.2f}"
    )
    print(
        f"peak live during {top}-thread render: {_fmt(hd_top.peak_live_bytes)} "
        f"summed across threads, {_fmt(hd_top.peak_live_bytes / top)} each "
        "(each worker's own threadlocal counters)"
    )

    if args.decompose:
        decompose_render_string(counts, args.seconds)

    if args.sweep_output:
        sweep_output_size(counts, args.seconds)

    out = (
        Path(__file__).resolve().parent.parent.parent / "logs" / "bench_concurrent.json"
    )
    out.write_text(
        json.dumps(
            {
                name: [
                    {
                        "threads": p.threads,
                        "renders": p.renders,
                        "seconds": p.seconds,
                        "per_sec": p.per_sec,
                        "efficiency": s.efficiency(p),
                        "peak_live_bytes": p.peak_live_bytes,
                    }
                    for p in s.points
                ]
                for name, s in series.items()
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
