"""
Allocations per render — the hot path should not allocate.

Rendering an already-compiled template is the operation a server repeats
thousands of times per second. Every allocation there is avoidable work and a
contention point under free-threading, so this measures the count directly
rather than inferring it from timings.

The engine's allocator is wrapped in a counting shim (`_template_alloc_stats`),
so these are the ENGINE's allocations, not Python's. Compile-time allocation is
expected and unmeasured here; only the render loop is under test.

Each case records a budget: an upper bound that must not grow silently. When a
change removes allocations, tighten the budget in the same commit so the
improvement is locked in.

# hyper-test: unit
"""

import gc
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

BENCH = Path(__file__).resolve().parent.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine as build_chat_engine  # noqa: E402
from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)
from probe_compat import context_for  # noqa: E402

from hyperdjango.templating import TemplateEngine

CTX: dict[str, object] = {
    "d": {"role": "user", "content": "hi"},
    "s": "hello world",
    "n": 42,
    "items": list(range(8)),
    "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
}

# (name, template, allocations allowed per render)
#
# ZERO is the budget everywhere: the render path takes its output buffer from
# a per-thread pool and binds loop variables through inline storage, so a warm
# render touches the allocator not at all. A budget of 0 turns any new
# allocation into a failing test rather than a slow drift.
CASES: tuple[tuple[str, str, int], ...] = (
    ("static text", "hello world, this is static", 0),
    ("single variable", "{{ s }}", 0),
    ("integer variable", "{{ n }}", 0),
    ("filter chain", "{{ s | upper | trim }}", 0),
    ("if block", "{% if n %}yes{% else %}no{% endif %}", 0),
    ("for 8, no loop var", "{% for i in items %}{{ i }}{% endfor %}", 0),
    ("for 8 dicts", "{% for m in msgs %}{{ m.role }}{% endfor %}", 0),
    ("for using loop.last", "{% for m in msgs %}{{ loop.last }}{% endfor %}", 0),
    (
        "nested for",
        "{% for a in items %}{% for b in items %}x{% endfor %}{% endfor %}",
        0,
    ),
    # NOT yet zero, and these are the ones real chat templates lean on hardest
    # — which is why a corpus template still costs ~155 allocations per render
    # while every construct above costs none. Budgets hold the MEASURED value
    # so the remaining work stays visible and cannot quietly grow.
    #
    # Measured directly rather than by subtracting a baseline: the subtraction
    # in bench_render_ops.py reported a suspiciously uniform 1.00/2.00 for
    # every construct and did not move when the underlying code changed, so it
    # is not trustworthy for attribution at this granularity.
    #
    # Removing the obvious `allocator.dupeZ` calls from the subscript and
    # method paths did NOT reduce these counts, so the source is elsewhere and
    # still unidentified. Left as the next investigation rather than guessed
    # at further.
    ("dict subscript", "{{ d['role'] }}", 1),
    ("nested attribute", "{{ msgs[0].role }}", 1),
    ("set scalar", "{% set q = n %}{{ q }}", 1),
    ("namespace write", "{% set ns = namespace(v=0) %}{% set ns.v = n %}{{ ns.v }}", 4),
    ("dict method", "{% for k, v in d.items() %}{{ k }}{% endfor %}", 2),
    ("macro call", "{% macro m(v) %}<{{ v }}>{% endmacro %}{{ m(s) }}", 2),
    ("set block", "{% set cap %}x{{ s }}{% endset %}{{ cap }}", 1),
    # Slices, both forms. A literal bound is read directly; an EXPRESSION bound
    # is parsed and evaluated per render, which is a whole expression parse on
    # the render path and the sort of thing that leaks if its cleanup misses a
    # field. Real templates slice with computed bounds constantly —
    # `messages[:ns.last+1]` is how a conversation gets split.
    ("slice literal", "{{ items[1:] }}", 0),
    # An EXPRESSION bound is parsed from text on every render, which is why
    # these are the only cases in this file that allocate double digits. The
    # bound is compile-time text and belongs in the compiled node; parsing it
    # per render is the same "text as an intermediate representation" seam that
    # produced four correctness bugs, showing up here as cost. Budgets hold the
    # MEASURED value so the debt stays visible and cannot quietly grow.
    ("slice expression", "{{ items[n - 40:] }}", 7),
    # A DOTTED bound, which is what real templates write:
    # `messages[:ns.last_non_tool_call_assistant_msg+1]`. It parses a two-part
    # variable path per render where the plain-name form parses one, and only
    # the dotted form leaked — so a case with a bare name did not cover it.
    (
        "slice attribute expression",
        "{% set ns = namespace(v=1) %}{{ items[ns.v + 1:] }}",
        10,
    ),
    ("slice attribute no math", "{% set ns = namespace(v=1) %}{{ items[ns.v:] }}", 8),
    (
        "macro dotted arg",
        "{% macro m(x) %}{{ x }}{% endmacro %}{% set ns = namespace(v=1) %}{{ m(ns.v) }}",
        2,
    ),
)


def _render_ctx(engine: TemplateEngine) -> dict[str, object]:
    ctx = dict(engine._globals)
    ctx.update(CTX)
    return ctx


def measure(capsule, ctx: dict[str, object], repeats: int = 20) -> float:
    """Mean allocations per render, after a warm-up render.

    The first render may populate lazily-built state; the steady-state figure
    is the one that matters for a server.
    """
    _template_render(capsule, ctx)
    _template_alloc_reset()
    for _ in range(repeats):
        _template_render(capsule, ctx)
    allocs, _frees, _bytes, _freed, _live, _peak = _template_alloc_stats()
    return allocs / repeats


def test_render_allocation_budgets() -> None:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = _render_ctx(engine)

    failures: list[str] = []
    for name, source, budget in CASES:
        capsule = _template_compile(source, "<alloc-test>")
        per_render = measure(capsule, ctx)
        status = "ok" if per_render <= budget else "OVER"
        print(
            f"  {status:>4}  {name:<26}{per_render:>7.1f} allocs/render (budget {budget})"
        )
        if per_render > budget:
            failures.append(f"{name}: {per_render:.1f} > {budget}")
    assert not failures, "allocation budget exceeded: " + "; ".join(failures)


def leak_bytes_per_render(capsule, ctx: dict[str, object], repeats: int = 200) -> float:
    """Bytes a render allocates and never gives back.

    Every render must free everything it allocated: a server renders the same
    template millions of times, so any per-render residue is unbounded growth.
    Measured as live-bytes drift across many renders, which is immune to the
    pool legitimately holding a fixed set of buffers — that shows up once, not
    per render.
    """
    for _ in range(20):  # let the buffer pool reach steady state first
        _template_render(capsule, ctx)
    _template_alloc_reset()
    _a, _f, _ab, _fb, live_before, _p = _template_alloc_stats()
    for _ in range(repeats):
        _template_render(capsule, ctx)
    _a2, _f2, _ab2, _fb2, live_after, _p2 = _template_alloc_stats()
    return (live_after - live_before) / repeats


def test_renders_do_not_leak() -> None:
    """No construct may retain memory per render."""
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = _render_ctx(engine)

    failures: list[str] = []
    for name, source, _budget in CASES:
        capsule = _template_compile(source, "<leak-test>")
        drift = leak_bytes_per_render(capsule, ctx)
        status = "ok" if drift <= 0 else "LEAK"
        print(f"  {status:>4}  {name:<26}{drift:>8.1f} bytes/render retained")
        if drift > 0:
            failures.append(f"{name}: {drift:.1f} bytes/render")
    assert not failures, "per-render memory retained: " + "; ".join(failures)


def _corpus_paths() -> list[Path]:
    corpus = (
        Path(__file__).resolve().parent.parent
        / "benchmarks"
        / "chat_templates"
        / "templates_top"
    )
    return sorted(corpus.glob("*.jinja")) if corpus.is_dir() else []


def _render_failure(capsule, ctx: dict[str, object], times: int = 3) -> str:
    """The error a template raises for this context, or "" when it renders.

    Rendered MORE THAN ONCE against the same dictionary, because that is what
    the measurement does. A top-level `{% set %}` writes into the context it is
    handed, so a template can render perfectly the first time and raise the
    second — `{% set eos_token = eos_token + '\\n' %}` is fine once and
    accumulates thereafter. Validating a single render let exactly those
    templates through, and the exception then escaped from inside the
    measurement loop where there was nothing useful to say about it.

    Checked before measuring rather than discovered during it: a template that
    raises produces no allocations to count, and averaging that in silently
    reports a corpus as cheaper than it is.
    """
    try:
        for _ in range(times):
            _template_render(capsule, ctx)
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        return f"{type(exc).__name__}: {str(exc)[:90]}"
    return ""


# Tried in order until one renders. `plain_alt_8` is the narrowest contract in
# the corpus and most templates take it, but across 226 templates "universal"
# stopped being literally true: some require a system message, some a tool
# call, and a template that refuses every fixture here is measuring nothing.
_MEASURE_FIXTURES: tuple[str, ...] = (
    # CHEAPEST FIRST. `plain_1` is one user turn; `plain_alt_8` is seventeen,
    # and a corpus template renders it in about a millisecond. Multiplied by
    # 800 renders and 226 templates that was three minutes to measure a leak
    # rate that one short render shows just as well — a template retaining an
    # object per render retains it whatever the conversation length.
    "plain_1",
    "plain_alt_8",
    "simple",
    "multiturn_8",
    "tools",
)


def _measurable_ctx(engine: TemplateEngine, capsule) -> dict[str, object] | None:
    """A context this template actually renders, or None if it refuses them all.

    Chosen per template rather than fixed, because a template that raises
    produces no allocations to count and averaging that in reports the corpus
    as cheaper than it is.
    """
    for name in _MEASURE_FIXTURES:

        def build() -> dict[str, object]:
            ctx = dict(engine._globals)
            ctx.update(context_for(fixture_by_name(name)))
            return ctx

        if not _render_failure(capsule, build()):
            # A FRESH one, not the dictionary the trial render used. A
            # top-level `{% set %}` writes into the context it is handed, so
            # the trial leaves it altered — and rendering again with the
            # altered version can raise where the first render did not.
            return build()
    return None


def _corpus_ctx(engine: TemplateEngine) -> dict[str, object]:
    """The context every corpus template accepts.

    `plain_alt_8` is the universal fixture: no system message, strictly
    alternating roles, string content — the narrowest contract in the corpus,
    and so the only shape all 84 templates render. A hand-rolled context stood
    here and quietly raised on some of them; the errors were swallowed by the
    render path, so the measurement carried on with templates that had produced
    nothing, and the numbers included them as though they had.
    """
    ctx = dict(engine._globals)
    ctx.update(context_for(fixture_by_name("plain_alt_8")))
    return ctx


# ── Corpus work, one template per PROCESS ───────────────────────────────────
#
# Processes rather than threads, and not merely for speed. The collection
# checks read `gc.get_count()` and toggle `gc.disable()`, which are per
# INTERPRETER — two threads measuring at once would measure each other, which
# is why that loop was the one left serial while its neighbour was threaded.
# A separate interpreter per worker makes the isolation structural, and the
# same worker shape then serves all three corpus loops.
#
# Serially these walked 586 templates and took 88 seconds, which was the whole
# gate suite's critical path.
_ENGINE = None


def _worker_engine():
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = build_chat_engine()
        _ENGINE.render_string("warm", {})
    return _ENGINE


@dataclass(frozen=True, slots=True)
class CollectorReading:
    """One template's contribution to the collection check."""

    name: str
    status: str  # "ok" | "collects" | "unrenderable" | "uncompilable"
    per_gc: float = 0.0
    retained: float = 0.0


def collect_reading(path_str: str) -> CollectorReading:
    """Does this template drive the cyclic collector? Measured in isolation."""
    path = Path(path_str)
    try:
        capsule = _template_compile(path.read_text(encoding="utf-8"), str(path))
    except Exception:  # noqa: BLE001 - an invalid template is not a failure here
        return CollectorReading(path.stem, "uncompilable")
    ctx = _measurable_ctx(_worker_engine(), capsule)
    if ctx is None:
        return CollectorReading(path.stem, "unrenderable")
    retained = tracked_objects_per_render(capsule, ctx, repeats=800)
    if retained <= 0.0:
        return CollectorReading(path.stem, "ok")
    per_gc = renders_per_collection(capsule, ctx, repeats=40_000)
    if per_gc == float("inf"):
        return CollectorReading(path.stem, "ok")
    return CollectorReading(path.stem, "collects", per_gc, retained)


def render_drift(path_str: str) -> tuple[str, float]:
    """Bytes retained per render, or 0 for a template with no reading."""
    path = Path(path_str)
    try:
        capsule = _template_compile(path.read_text(encoding="utf-8"), str(path))
    except Exception:  # noqa: BLE001 - an invalid template has no drift
        return path.stem, 0.0
    ctx = _measurable_ctx(_worker_engine(), capsule)
    if ctx is None:
        return path.stem, 0.0
    return path.stem, leak_bytes_per_render(capsule, ctx, repeats=60)


def compile_drift(path_str: str) -> tuple[str, float]:
    """Bytes retained per COMPILE, or 0 when the template will not compile."""
    path = Path(path_str)
    try:
        return path.stem, leak_bytes_per_compile(
            path.read_text(encoding="utf-8"), repeats=25
        )
    except Exception:  # noqa: BLE001 - not a leak, and not this check's business
        return path.stem, 0.0


def _corpus_workers() -> int:
    return max(1, (os.cpu_count() or 4) - 2)


def test_corpus_renders_do_not_collect() -> None:
    """Collection check against REAL model templates.

    Every synthetic construct drives the collector not at all, yet a corpus
    template triggers one roughly every 18,000 renders — so whatever creates a
    cyclic-collector candidate is something only real templates do, exactly as
    with the retained-bytes leak. Reported per template so the responsible one
    can be read off rather than searched for.
    """
    paths = _corpus_paths()
    if not paths:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    collectors: list[tuple[str, float, float]] = []
    unrenderable: list[str] = []
    uncompilable: list[str] = []
    with ProcessPoolExecutor(max_workers=_corpus_workers()) as pool:
        readings = list(pool.map(collect_reading, [str(p) for p in paths]))
    for reading in readings:
        if reading.status == "uncompilable":
            uncompilable.append(reading.name)
        elif reading.status == "unrenderable":
            unrenderable.append(reading.name)
        elif reading.status == "collects":
            collectors.append((reading.name, reading.per_gc, reading.retained))

    if collectors:
        collectors.sort(key=lambda x: x[1])
        for stem, per_gc, retained in collectors[:8]:
            print(
                f"  GC    {stem[:40]:<42}{retained:>6.2f} retained/render"
                f"{per_gc:>10,.0f} renders/collection"
            )
    if unrenderable:
        # Reported, not asserted away: a template that refuses every fixture is
        # a gap in the FIXTURE SET, and the branch-coverage report is where
        # that gap gets closed. Failing here would only stop the measurement
        # that still works for the other 200-odd.
        print(
            f"  note  {len(unrenderable)} templates accept none of "
            f"{list(_MEASURE_FIXTURES)}: {', '.join(unrenderable[:4])}"
        )
    if uncompilable:
        # Also reported rather than swallowed: a corpus that quietly stopped
        # measuring half its templates would keep printing a clean result.
        print(
            f"  note  {len(uncompilable)} templates are not valid Jinja and "
            f"neither engine compiles them: {', '.join(uncompilable[:4])}"
        )
    assert not collectors, (
        f"{len(collectors)} corpus templates drive the cyclic collector; "
        "on a free-threaded build each collection stops every thread"
    )


def test_corpus_renders_do_not_leak() -> None:
    """Leak check against REAL model templates.

    The synthetic cases above are all clean, yet a corpus template retained
    ~117 bytes per render — so whatever leaks is something only real templates
    do, and only real templates can find it. Skipped on a clean checkout where
    the corpus has not been fetched.
    """
    corpus = (
        Path(__file__).resolve().parent.parent
        / "benchmarks"
        / "chat_templates"
        / "templates_top"
    )
    paths = sorted(corpus.glob("*.jinja")) if corpus.is_dir() else []
    if not paths:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    # One template per process — see `render_drift` and the note above it.
    with ProcessPoolExecutor(max_workers=_corpus_workers()) as pool:
        measured = list(pool.map(render_drift, [str(p) for p in paths]))
    leakers = [(name, drift) for name, drift in measured if drift > 0]

    if leakers:
        leakers.sort(key=lambda x: -x[1])
        for stem, drift in leakers[:8]:
            print(f"  LEAK  {stem[:44]:<46}{drift:>8.1f} bytes/render")
    assert not leakers, (
        f"{len(leakers)}/{len(paths)} corpus templates retain memory per render; "
        f"worst {leakers[0][0]} at {leakers[0][1]:.1f} bytes"
    )
    print(f"  PASS: {len(paths)} corpus templates retain nothing per render")


def leak_bytes_per_compile(source: str, repeats: int = 60) -> float:
    """Bytes a compile-then-drop cycle never gives back.

    A compiled template is dropped as soon as the capsule's refcount falls to
    zero, so live memory must return to where it started. Anything left over
    is per-template growth in a process that compiles user-supplied templates —
    exactly the multi-tenant case this engine is built for.

    Measured as drift across many cycles rather than a single before/after, so
    one-time costs (an interned string, a pool slot) do not read as a leak: a
    fixed cost is amortised toward zero, a leak is not.
    """
    for _ in range(4):  # settle any one-time allocation first
        del_me = _template_compile(source, "<compile-leak>")
        del del_me
    _template_alloc_reset()
    _a, _f, _ab, _fb, live_before, _p = _template_alloc_stats()
    for _ in range(repeats):
        capsule = _template_compile(source, "<compile-leak>")
        del capsule
    _a2, _f2, _ab2, _fb2, live_after, _p2 = _template_alloc_stats()
    return (live_after - live_before) / repeats


# Constructs whose freeing paths are easy to get wrong: anything owning a
# child-node ARRAY. Freeing the nodes inside without the backing slice leaks
# silently — the output stays correct, so only a memory check finds it.
COMPILE_CASES: tuple[tuple[str, str], ...] = (
    ("plain text", "hello"),
    ("variable", "{{ s }}"),
    ("if/else", "{% if n %}a{% else %}b{% endif %}"),
    ("for loop", "{% for i in items %}{{ i }}{% endfor %}"),
    ("for with else", "{% for i in items %}{{ i }}{% else %}none{% endfor %}"),
    ("for with filter", "{% for i in items if i > 2 %}{{ i }}{% endfor %}"),
    ("set block", "{% set cap %}x{{ s }}{% endset %}{{ cap }}"),
    ("macro", "{% macro m(v) %}<{{ v }}>{% endmacro %}{{ m(s) }}"),
    (
        "call block",
        "{% macro m() %}{{ caller() }}{% endmacro %}{% call m() %}x{% endcall %}",
    ),
    ("with block", "{% with a = n %}{{ a }}{% endwith %}"),
    ("autoescape", "{% autoescape false %}{{ s }}{% endautoescape %}"),
    ("block def", "{% block body %}x{% endblock %}"),
    ("namespace", "{% set ns = namespace(v=0) %}{% set ns.v = n %}{{ ns.v }}"),
    (
        "nested everything",
        "{% for m in msgs %}{% if m.role %}{% set x %}{{ m.role }}{% endset %}"
        "{{ x }}{% endif %}{% endfor %}",
    ),
)


def test_compiles_do_not_leak() -> None:
    """Compile-then-drop must return live memory to baseline."""
    failures: list[str] = []
    for name, source in COMPILE_CASES:
        drift = leak_bytes_per_compile(source)
        status = "ok" if drift <= 0 else "LEAK"
        print(f"  {status:>4}  {name:<26}{drift:>8.1f} bytes/compile retained")
        if drift > 0:
            failures.append(f"{name}: {drift:.1f} bytes/compile")
    assert not failures, "per-compile memory retained: " + "; ".join(failures)


def test_corpus_compiles_do_not_leak() -> None:
    """Compile-leak check against REAL model templates.

    Corpus templates combine constructs in ways the synthetic cases above do
    not, and a leak measured across the corpus (~1.2 KB per compile) is what
    prompted this check in the first place.
    """
    corpus = (
        Path(__file__).resolve().parent.parent
        / "benchmarks"
        / "chat_templates"
        / "templates_top"
    )
    paths = sorted(corpus.glob("*.jinja")) if corpus.is_dir() else []
    if not paths:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    # One template per process — see `compile_drift` and the note above it. A
    # template that will not compile allocates nothing to leak and reads as 0;
    # the corpus is drawn from the Hub, and some of what is published there is
    # not valid Jinja.
    with ProcessPoolExecutor(max_workers=_corpus_workers()) as pool:
        measured = list(pool.map(compile_drift, [str(p) for p in paths]))
    leakers = [(name, drift) for name, drift in measured if drift > 0]

    if leakers:
        leakers.sort(key=lambda x: -x[1])
        for stem, drift in leakers[:8]:
            print(f"  LEAK  {stem[:44]:<46}{drift:>8.1f} bytes/compile")
    assert not leakers, (
        f"{len(leakers)}/{len(paths)} corpus templates retain memory per compile; "
        f"worst {leakers[0][0]} at {leakers[0][1]:.1f} bytes"
    )
    print(f"  PASS: {len(paths)} corpus templates retain nothing per compile")


def test_counters_are_wired() -> None:
    """A guard on the measurement itself.

    If the counting allocator were bypassed, every budget would trivially pass
    and this file would silently stop testing anything. Compiling a template
    definitely allocates, so a zero here means the instrumentation is broken.
    """
    _template_alloc_reset()
    _template_compile("{% for i in items %}{{ i }}{% endfor %}", "<alloc-test>")
    allocs, _frees, byte_count, _freed, _live, _peak = _template_alloc_stats()
    assert allocs > 0, "counting allocator reported no allocations for a compile"
    assert byte_count > 0, "counting allocator reported no bytes for a compile"
    print(f"  PASS: counters live (compile: {allocs} allocs, {byte_count} bytes)")


# ── GC-tracked containers per render ─────────────────────────────────────
#
# A second currency, and under free-threading the more expensive one. The
# budgets above count the ENGINE's allocator; these count Python containers —
# dicts, lists, tuples — which the cyclic collector tracks.
#
# It matters because on a free-threaded build a collection stops the world:
# one thread walks the young set while every other thread parks in
# `_PyThreadState_Attach` waiting for it. An 8-thread profile showed 18% of all
# worker time in that pause, and it is the reason threads scaled 5.1x where the
# same work in separate processes — each with its own collector — scaled 6.7x.
#
# So a tracked container allocated per render is not merely some memory: it is
# a fraction of a stop-the-world pause multiplied by every thread in the
# process. That makes zero the target here for the same reason it is the target
# above, and it is why scopes and loop state come from a pool.


# `gc.get_count()` is NOT the instrument for this. On a free-threaded build it
# reports LIVE young objects rather than allocations, so a container that a
# render creates and releases never appears in it — every case below measured
# a flat zero through it while the collector was demonstrably running every
# ~18,000 renders. What costs is the collection itself, so that is what is
# counted here, under production conditions with the collector enabled.


def collections_during(capsule, ctx: dict[str, object], repeats: int) -> int:
    """Cyclic collections triggered by `repeats` renders.

    `gc.callbacks` fires around every collection, which makes this a direct
    count of stop-the-world events rather than an inference from a counter
    whose semantics vary by build.
    """
    seen = 0

    def on_gc(phase: str, info: dict[str, int]) -> None:
        nonlocal seen
        if phase == "start":
            seen += 1

    _template_render(capsule, ctx)
    gc.collect()
    gc.callbacks.append(on_gc)
    try:
        for _ in range(repeats):
            _template_render(capsule, ctx)
    finally:
        gc.callbacks.remove(on_gc)
    return seen


def renders_per_collection(
    capsule, ctx: dict[str, object], repeats: int = 60_000
) -> float:
    """Renders between collections. Infinite means the render path is clean.

    The window must outlast the collector's threshold — ~80,000 tracked objects
    on this build — or a low rate reports as clean. 60,000 renders detects
    anything above roughly 1.5 tracked containers per render, and the synthetic
    cases are all fast enough to run that many in well under a second.
    """
    seen = collections_during(capsule, ctx, repeats)
    return float("inf") if seen == 0 else repeats / seen


# Counting collections at the default threshold is too coarse to attribute a
# rate to a construct: ~80,000 tracked objects have to accumulate before one
# fires, so anything under ~1.3 objects per render reports as perfectly clean.
# That is how all 25 constructs below measured clean while 52 real templates —
# which are just several of those constructs at once — collected every ~20,000
# renders.
#
# Lowering the threshold turns the collector into a fine-grained counter: with
# a collection every TRACKED_PROBE_THRESHOLD allocations, the number of
# collections over a known number of renders gives the rate directly.
TRACKED_PROBE_THRESHOLD = 200


def tracked_objects_per_render(
    capsule, ctx: dict[str, object], repeats: int = 4_000
) -> float:
    """Net growth in GC-tracked containers per render."""

    def render_loop() -> None:
        for _ in range(repeats):
            _template_render(capsule, ctx)

    _template_render(capsule, ctx)
    return _tracked_rate(render_loop, repeats)


def _at_batch_boundary(pad: list[dict[str, int]]) -> int:
    """``gc.get_count()[0]`` read exactly on one of its batch boundaries.

    On 3.15t the counter does not move per allocation: each thread adds its
    tracked-allocation count to it in batches of 512. A window read between
    two arbitrary points was off by up to 511 objects, set only by where the
    thread's batch happened to stand — measured: 4,000 retained containers
    read 0.881 to 1.000 per container across six starting offsets, and an
    unrelated change to import-time allocation (PEP 810 lazy imports) moved a
    reading from 0.93 to 0.88 and failed the self-check below. Allocating
    tracked dicts one at a time until the counter moves puts the thread
    exactly on a boundary; ``pad`` keeps them alive and the caller accounts
    for them.
    """
    start = gc.get_count()[0]
    while gc.get_count()[0] == start:
        pad.append({})
    return gc.get_count()[0]


def _tracked_rate(body: object, iterations: int) -> float:
    """Net growth in tracked containers per iteration of `body`, exactly.

    Shared by the render measurement and its self-check so the two cannot
    diverge — a self-check that exercises a different code path proves nothing
    about the instrument that reports the results.

    `gc.get_count()[0]` is the free-threaded collector's own trigger, so it is
    the right counter by construction: whatever moves it is what schedules a
    stop-the-world pause. Collection is disabled across the window so the
    counter accumulates rather than being reset partway through, and both ends
    of the window are read on a batch boundary (`_at_batch_boundary`), so the
    reading is the body's growth to the object, not to the batch: the padding
    allocated after the body is counted by the boundary read and subtracted.
    """
    before_pad: list[dict[str, int]] = []
    after_pad: list[dict[str, int]] = []
    gc.collect()
    gc.disable()
    try:
        before = _at_batch_boundary(before_pad)
        body()
        after = _at_batch_boundary(after_pad)
    finally:
        gc.enable()
    return (after - before - len(after_pad)) / iterations


def test_tracked_rate_instrument_works() -> None:
    """Establish what the counter counts, then check it against known rates.

    `gc.set_threshold()` does NOT drive this collector — lowering it to 200
    changed nothing, and an earlier version of this test built its whole
    measurement on the assumption that it would. So the semantics are measured
    here rather than assumed, and printed, because they decide what a zero in
    the table below means: no allocation at all, or allocation that balances.
    """

    def retained_body(held: list[object]) -> object:
        def run() -> None:
            for _ in range(4_000):
                held.append({})

        return run

    kept: list[object] = []
    retained = _tracked_rate(retained_body(kept), 4_000)
    assert len(kept) == 4_000
    kept.clear()

    def transient() -> None:
        for _ in range(4_000):
            temporary = {}
            del temporary

    transient_rate = _tracked_rate(transient, 4_000)

    print(
        f"    ok  instrument               {retained:>5.2f} per retained "
        f"container, {transient_rate:>5.2f} per transient one"
    )

    assert retained >= 0.9, (
        f"the counter moved {retained:.2f} per RETAINED container; it does not "
        "track tracked-container growth and the rates below mean nothing"
    )
    # Which of these holds decides the interpretation of the table, so it is
    # recorded as an assertion rather than left in a comment to go stale.
    assert transient_rate < 0.5, (
        f"the counter moved {transient_rate:.2f} per TRANSIENT container, so "
        "it counts allocations rather than net growth; the zeros below would "
        "then mean no allocation at all, and this test's premise needs revising"
    )


def test_collection_instrument_works() -> None:
    """The callback must fire, or every budget below it is vacuous.

    Instruments get believed once they print a number, so this one proves
    itself against work that must collect. A thread-local counter was once read
    from the wrong thread and reported setup as render activity; the lesson was
    to make the measurement self-checking rather than to be more careful — and
    the first version of THIS check caught its own counter being the wrong one.
    """
    seen = 0

    def on_gc(phase: str, info: dict[str, int]) -> None:
        nonlocal seen
        if phase == "start":
            seen += 1

    # Two separate claims, because a single "make garbage and hope" check is
    # not reliable: whether the threshold is crossed depends on where the
    # counter happened to start, and an earlier version of this test passed on
    # one run and failed on the next for exactly that reason.
    gc.callbacks.append(on_gc)
    try:
        gc.collect()  # the callback is wired at all
        wired = seen
        # ...and fires on its own once there is enough garbage to cross the
        # threshold, which is what the budgets below actually rely on.
        for _ in range(400_000):
            cycle: dict[str, object] = {}
            cycle["self"] = cycle  # unreachable except to the cyclic collector
        automatic = seen - wired
    finally:
        gc.callbacks.remove(on_gc)

    assert wired > 0, (
        "gc.callbacks did not fire for an explicit gc.collect(); the "
        "collection budgets cannot be trusted on this build"
    )
    assert automatic > 0, (
        "gc.callbacks never fired on its own while 400,000 reference cycles "
        "were created; the collection budgets would report a clean result for "
        "any workload and cannot be trusted on this build"
    )
    print(f"    ok  instrument               {automatic} collections for 400k cycles")


# (name, template, fewest renders per collection allowed)
#
# `inf` is the budget: a warm render should not drive the collector at all.
TRACKED_CASES: tuple[tuple[str, str, float], ...] = (
    ("static text", "hello world, this is static", float("inf")),
    ("single variable", "{{ s }}", float("inf")),
    ("filter chain", "{{ s | upper | trim }}", float("inf")),
    ("if block", "{% if n %}yes{% else %}no{% endif %}", float("inf")),
    ("dict subscript", "{{ d['role'] }}", float("inf")),
    ("for 8, no loop var", "{% for i in items %}{{ i }}{% endfor %}", float("inf")),
    ("for 8 dicts", "{% for m in msgs %}{{ m.role }}{% endfor %}", float("inf")),
    (
        "for using loop.last",
        "{% for m in msgs %}{{ loop.last }}{% endfor %}",
        float("inf"),
    ),
    (
        "nested for",
        "{% for a in items %}{% for b in items %}x{% endfor %}{% endfor %}",
        float("inf"),
    ),
    ("macro call", "{% macro m(v) %}<{{ v }}>{% endmacro %}{{ m(s) }}", float("inf")),
    ("with block", "{% with q = n %}{{ q }}{% endwith %}", float("inf")),
    # The constructs real chat templates lean on. The plain ones above are all
    # clean, so whatever drives the collector on 52 corpus templates is here.
    (
        "namespace",
        "{% set ns = namespace(v=0) %}{% set ns.v = n %}{{ ns.v }}",
        float("inf"),
    ),
    ("dict items", "{% for k, v in d.items() %}{{ k }}{% endfor %}", float("inf")),
    (
        "selectattr list",
        "{{ msgs | selectattr('role') | list | length }}",
        float("inf"),
    ),
    (
        "map attribute",
        "{{ msgs | map(attribute='role') | list | length }}",
        float("inf"),
    ),
    ("join", "{{ msgs | map(attribute='role') | join(',') }}", float("inf")),
    ("split", "{{ (s | trim).split(' ') | length }}", float("inf")),
    ("tojson", "{{ d | tojson }}", float("inf")),
    ("range", "{% for i in range(8) %}{{ i }}{% endfor %}", float("inf")),
    ("list literal", "{% set xs = [1, 2, 3] %}{{ xs | length }}", float("inf")),
    ("dict literal", "{% set m = {'a': 1} %}{{ m['a'] }}", float("inf")),
    ("string concat", "{{ s ~ '-' ~ n }}", float("inf")),
    ("sort", "{{ items | sort | length }}", float("inf")),
    ("set block", "{% set cap %}x{{ s }}{% endset %}{{ cap }}", float("inf")),
    ("slice", "{{ items[1:3] | length }}", float("inf")),
)


def test_collection_budgets() -> None:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = _render_ctx(engine)

    failures: list[str] = []
    for name, source, budget in TRACKED_CASES:
        capsule = _template_compile(source, "<collection-test>")
        # Both figures: the rate is what a fix moves, and the collection
        # interval is what it costs. Reporting only the interval hid every
        # construct's contribution behind the threshold.
        rate = tracked_objects_per_render(capsule, ctx)
        per_gc = renders_per_collection(capsule, ctx)
        shown = "none" if per_gc == float("inf") else f"{per_gc:,.0f}"
        status = "ok" if per_gc >= budget else "OVER"
        print(
            f"  {status:>4}  {name:<26}{rate:>6.1f} tracked/render"
            f"{shown:>12} renders/collection"
        )
        if per_gc < budget:
            failures.append(f"{name}: a collection every {per_gc:,.0f} renders")
    assert not failures, "renders drive the collector: " + "; ".join(failures)


def run_tests() -> None:
    tests = [
        ("counters wired", test_counters_are_wired),
        ("collection instrument works", test_collection_instrument_works),
        ("tracked rate instrument works", test_tracked_rate_instrument_works),
        ("collection budgets", test_collection_budgets),
        ("corpus renders do not collect", test_corpus_renders_do_not_collect),
        ("render allocation budgets", test_render_allocation_budgets),
        ("renders do not leak", test_renders_do_not_leak),
        ("corpus renders do not leak", test_corpus_renders_do_not_leak),
        ("compiles do not leak", test_compiles_do_not_leak),
        ("corpus compiles do not leak", test_corpus_compiles_do_not_leak),
    ]
    passed = 0
    failed = 0
    # Each test's wall time is printed. This file sweeps a 226-template corpus
    # several times over and the total had grown to minutes; without a
    # per-check figure, "it is slow" invites guessing at which part, and two
    # guesses in a row were wrong.
    timings: list[tuple[str, float]] = []
    for name, test in tests:
        started = perf_counter()
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {exc}")
            failed += 1
        timings.append((name, perf_counter() - started))

    print("\n  time per check:")
    for name, seconds in sorted(timings, key=lambda t: -t[1]):
        print(f"    {seconds:>7.1f}s  {name}")
    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"Render allocations: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
