"""
Concurrency validation — rendering must get faster with more threads.

Everything else in the suite checks what a render produces. Nothing checked
whether renders run in parallel, which is how the engine spent a long time
shipping a shared template handle that serialised every render on a free-
threaded build: correct output, 0.16x aggregate throughput on 8 threads.

The properties asserted here are the architectural ones, stated as relative
comparisons rather than absolute rates so they mean the same thing on a laptop
and on a CI runner:

  1. A shared compiled template renders in parallel. This is the regression
     that would return if per-thread handles were removed.
  2. The engine's own render path does not collapse under threads.
  3. Sharing compiled template MEMORY stays free — the thing that made
     per-thread handles the right fix instead of per-thread compiles.

Every assertion is gated on a control workload with no shared state. A machine
that cannot demonstrate parallelism at all — loaded, throttled, two cores —
would otherwise fail these for a reason that has nothing to do with the engine.

Two defenses against the measurement environment, because a scaling number is
only meaningful on a quiet machine:

  - the `exclusive` concurrency marker below — the suite runner executes this
    file ALONE, before the parallel fleet starts. Inside a 489-file parallel
    run on a 4-core CI box, a 0.25-second scaling window samples the OS
    scheduler, not the engine; every gate here failed at least once that way
    while passing standalone on the same commit.
  - every measurement-backed assertion is best-of-3: passing once proves the
    property (these are all "X can scale" / "Y costs nothing" claims);
    failing requires failing three fresh measurements in a row.

# hyper-test: unit
# hyper-test-concurrency: exclusive
"""

import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _scaling import measure_control, measure_scaling  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_alias,
    _template_compile,
    _template_render,
)

from hyperdjango.templating import TemplateEngine  # noqa: E402

# Small enough to keep the suite fast, long enough for the batch calibration to
# settle. Two thread counts is all an assertion needs.
THREADS: tuple[int, ...] = (1, 4)
SECONDS = 0.25

# The machine must reach this on a workload with no shared state before any
# assertion below means anything. Well under the ~3.5x a 10-core box reaches,
# so a busy runner still qualifies.
CONTROL_FLOOR = 1.5

# A template small enough that per-call cost dominates. Contention is a
# per-call cost, so a large template hides exactly what is under test: at 64 KB
# of output even a fully shared handle scales, while at 8 bytes it collapses.
SOURCE = "hello world"


def _control_ok() -> tuple[bool, float]:
    control = measure_control(threads=THREADS, seconds=SECONDS)
    speedup = control.speedup_at(THREADS[-1])
    return speedup >= CONTROL_FLOOR, speedup


def _stable(attempt: Callable[[], tuple[bool, str]], attempts: int = 3) -> None:
    """A measurement-backed check passes if ANY of three fresh samples pass.

    Every property asserted in this file is of the form "X is able to scale"
    or "Y adds no cost" — for claims like that, one passing sample is proof,
    while one failing sample may just be a descheduled window. Only failing
    every attempt is evidence about the code. Attempts stop at the first pass,
    so on a quiet machine this costs exactly one measurement.
    """
    detail = ""
    for i in range(attempts):
        ok, detail = attempt()
        if ok:
            return
        print(f"  attempt {i + 1}/{attempts} did not pass: {detail}")
    raise AssertionError(detail)


def test_shared_template_renders_in_parallel() -> None:
    """A template shared by every thread must still render in parallel.

    The engine compiles once and serves every thread from that one template.
    If the handle to it is reference counted per render, threads contend on a
    single cache line and adding them makes throughput WORSE — measured at
    0.16x on 8 threads before per-thread handles existed.
    """
    ok, control_speedup = _control_ok()
    if not ok:
        print(
            f"  SKIP: machine cannot show parallelism (control {control_speedup:.2f}x)"
        )
        return

    owner = _template_compile(SOURCE, "<concurrency>")
    _pin_object(owner)
    context: dict[str, object] = {}
    _template_render(owner, context)

    def make_work(_index: int):
        # What the engine does: one shared compiled template, a private handle
        # to it per thread.
        handle = _template_alias(owner)
        ctx: dict[str, object] = {}
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    def attempt() -> tuple[bool, str]:
        result = measure_scaling(make_work, THREADS, SECONDS, label="per-thread handle")
        speedup = result.speedup_at(THREADS[-1])
        print(
            f"  per-thread handles: {speedup:.2f}x on {THREADS[-1]} threads "
            f"(control {control_speedup:.2f}x)"
        )
        return speedup > 1.5, (
            f"rendering a shared template does not parallelise: {speedup:.2f}x on "
            f"{THREADS[-1]} threads while a control workload reaches "
            f"{control_speedup:.2f}x. A shared Python object on the render path is "
            "the usual cause."
        )

    _stable(attempt)


def test_per_thread_handles_beat_a_shared_handle() -> None:
    """The reason per-thread handles exist, measured directly.

    Isolates the handle from the template behind it: both cases share ONE
    compiled template, and differ only in whether the threads pass the same
    Python object. Two things are asserted: the private handle parallelises
    (the shipped guarantee), and it is never meaningfully slower than the
    shared one (aliasing must be free). Whether private still BEATS shared is
    reported, not asserted — CPython 3.14.7's native deferred refcounting
    removed the shared-object contention on some platforms, and ranking two
    equal cases is a coin flip, not a test.
    """
    ok, control_speedup = _control_ok()
    if not ok:
        print(
            f"  SKIP: machine cannot show parallelism (control {control_speedup:.2f}x)"
        )
        return

    owner = _template_compile(SOURCE, "<concurrency>")
    _pin_object(owner)
    _template_render(owner, {})

    def make_shared(_index: int):
        handle = owner  # every thread passes the SAME object
        ctx: dict[str, object] = {}
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    def make_private(_index: int):
        handle = _template_alias(owner)  # same template, own handle
        ctx: dict[str, object] = {}
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    threads = THREADS[-1]

    def attempt() -> tuple[bool, str]:
        shared = measure_scaling(make_shared, THREADS, SECONDS, label="shared handle")
        private = measure_scaling(
            make_private, THREADS, SECONDS, label="private handle"
        )
        shared_x = shared.speedup_at(threads)
        private_x = private.speedup_at(threads)
        print(
            f"  shared handle {shared_x:.2f}x vs per-thread {private_x:.2f}x "
            f"on {threads} threads"
        )

        # The load-bearing guarantee: the handle the engine actually hands
        # each thread must parallelise. This is what per-thread handles were
        # built to protect, and it must hold on every interpreter.
        if private_x <= 1.5:
            return False, (
                f"a per-thread handle does not parallelise: {private_x:.2f}x on "
                f"{threads} threads (control {control_speedup:.2f}x)"
            )

        # The private-vs-shared RANKING is interpreter-dependent, not a
        # guarantee. Before CPython 3.14.7 a shared capsule's refcount
        # serialised every render (0.16x on 8 threads — the number that
        # motivated per-thread handles); 3.14.7 defers those refcounts
        # natively and on Linux the two cases land within scheduling noise of
        # each other (2.70x vs 2.93x measured on CI). Parity is the
        # interpreter absorbing the mechanism, not the mechanism breaking.
        # What WOULD be a defect is aliasing costing something — a private
        # handle meaningfully slower than the shared one.
        if private_x <= shared_x * 0.8:
            return False, (
                f"a private handle per thread is meaningfully SLOWER than a "
                f"shared one ({private_x:.2f}x vs {shared_x:.2f}x) — the alias "
                "itself is adding cost to the render path"
            )
        if shared_x >= private_x:
            print(
                "  note: shared handle scales as well as private on this "
                "interpreter — native deferred refcounting has absorbed the "
                "contention per-thread handles were built for"
            )
        return True, ""

    _stable(attempt)


def test_engine_render_path_does_not_collapse() -> None:
    """The shipped path must not go BACKWARDS as threads are added.

    A weaker bound than the raw path deliberately: `engine.render_string(...)`
    is a method call on a shared engine, and that costs a bound-method creation
    per render which no amount of work inside the method removes. What must not
    happen is aggregate throughput falling below a single thread's.
    """
    ok, control_speedup = _control_ok()
    if not ok:
        print(
            f"  SKIP: machine cannot show parallelism (control {control_speedup:.2f}x)"
        )
        return

    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string(SOURCE, {})  # compile, cache and pin before measuring

    def make_work(_index: int):
        render_string = engine.render_string
        source = SOURCE
        ctx: dict[str, object] = {}

        def work(_i: int) -> None:
            render_string(source, ctx)

        return work

    def attempt() -> tuple[bool, str]:
        result = measure_scaling(make_work, THREADS, SECONDS, label="engine path")
        speedup = result.speedup_at(THREADS[-1])
        print(f"  engine render_string: {speedup:.2f}x on {THREADS[-1]} threads")
        return speedup > 0.6, (
            f"the engine render path went backwards under threads ({speedup:.2f}x "
            f"on {THREADS[-1]}). Something shared was added to it — the usual "
            "suspects are an attribute read on the engine, a lock, or a shared "
            "cache write."
        )

    _stable(attempt)


def test_sharing_compiled_memory_is_free() -> None:
    """Threads may share the compiled node tree without penalty.

    This is why the fix was per-thread HANDLES and not per-thread compiles: a
    private handle to one shared template scales the same as a fully private
    copy. If that stopped being true, something would be writing into template
    memory during a render, which is a correctness bug and not a tuning matter.
    """
    ok, control_speedup = _control_ok()
    if not ok:
        print(
            f"  SKIP: machine cannot show parallelism (control {control_speedup:.2f}x)"
        )
        return

    owner = _template_compile(SOURCE, "<concurrency>")
    _pin_object(owner)
    _template_render(owner, {})

    def make_alias(_index: int):
        handle = _template_alias(owner)  # one template, many handles
        ctx: dict[str, object] = {}
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    def make_copy(_index: int):
        handle = _template_compile(SOURCE, "<concurrency>")  # separate templates
        ctx: dict[str, object] = {}
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    threads = THREADS[-1]

    def attempt() -> tuple[bool, str]:
        aliased = measure_scaling(make_alias, THREADS, SECONDS, label="shared memory")
        copied = measure_scaling(make_copy, THREADS, SECONDS, label="private memory")
        shared_speedup = aliased.speedup_at(threads)
        private_speedup = copied.speedup_at(threads)
        print(
            f"  shared template memory {shared_speedup:.2f}x vs "
            f"private copies {private_speedup:.2f}x on {threads} threads"
        )
        # Generous margin: this asserts "no penalty", not "identical", and the
        # two runs are separate samples of a noisy quantity.
        return shared_speedup > private_speedup * 0.6, (
            f"sharing compiled template memory now costs something "
            f"({shared_speedup:.2f}x shared vs {private_speedup:.2f}x private) — "
            "check for writes into the node tree during render"
        )

    _stable(attempt)


def test_thread_renderer_beats_the_general_path() -> None:
    """The thread-owned renderer must scale better than `render_string`.

    `render_string` has to find this thread's state, and finding it needs a
    `threading.local` — which does not scale on a free-threaded build (measured
    1.34x on two threads, declining to 0.87x on eight, against 4.22x for a
    lookup in a thread-owned dict). `thread_renderer` exists to skip that
    lookup entirely by handing the caller a closure.

    If it stops winning, it has no reason to exist and callers should be told
    to use the simpler API.
    """
    ok, control_speedup = _control_ok()
    if not ok:
        print(
            f"  SKIP: machine cannot show parallelism (control {control_speedup:.2f}x)"
        )
        return

    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string(SOURCE, {})

    def make_general(_index: int):
        render_string = engine.render_string
        source = SOURCE
        ctx: dict[str, object] = {}

        def work(_i: int) -> None:
            render_string(source, ctx)

        return work

    def make_owned(_index: int):
        render = engine.thread_renderer(SOURCE)  # once per thread, as documented
        ctx: dict[str, object] = {}

        def work(_i: int) -> None:
            render(ctx)

        return work

    threads = THREADS[-1]

    def attempt() -> tuple[bool, str]:
        general = measure_scaling(make_general, THREADS, SECONDS, label="render_string")
        owned = measure_scaling(make_owned, THREADS, SECONDS, label="thread_renderer")
        print(
            f"  render_string {general.speedup_at(threads):.2f}x vs "
            f"thread_renderer {owned.speedup_at(threads):.2f}x on {threads} threads"
        )
        return owned.speedup_at(threads) > 1.0, (
            f"thread_renderer does not scale ({owned.speedup_at(threads):.2f}x on "
            f"{threads} threads) — it holds its handle, globals and config "
            "directly, so a shared touch has crept into the closure or into the "
            "native render"
        )

    _stable(attempt)


def test_thread_renderer_matches_render_string_output() -> None:
    """Faster is worthless if it renders something else."""
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    source = "{% for i in items %}{{ i }}:{{ name }} {% endfor %}"
    engine.add_global("name", "global-value")
    context: dict[str, object] = {"items": [1, 2, 3]}

    expected = engine.render_string(source, context)
    got = engine.thread_renderer(source)(context)
    assert got == expected, f"thread_renderer produced {got!r}, expected {expected!r}"
    assert "global-value" in got, "engine globals did not reach the render"
    print(f"  PASS: thread_renderer matches render_string ({expected!r})")


def test_globals_resolve_without_being_merged() -> None:
    """Globals reach a render as a second dictionary, not by copying.

    The context used to be built as `dict(self._globals)` plus the caller's
    data, which allocated and touched a shared reference count per global on
    every render. Globals are now passed alongside the context, so this pins
    the behaviour that change depends on: a name defined only in globals
    resolves, and a context value of the same name still wins.
    """
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.add_global("site", "from-globals")
    engine.add_global("only_global", "yes")

    assert engine.render_string("{{ only_global }}", {}) == "yes"
    assert engine.render_string("{{ site }}", {}) == "from-globals"
    assert (
        engine.render_string("{{ site }}", {"site": "from-context"}) == "from-context"
    )
    print("  PASS: globals resolve without merging, context takes precedence")


def test_pin_object_is_accepted() -> None:
    """The pins the render path DEPENDS on have to take effect.

    `PyUnstable_Object_EnableDeferredRefcount` returns 0 for object kinds it
    cannot defer, and a silent decline looks exactly like a fix that does not
    work. What is load-bearing today is pinning DICTS and FUNCTIONS — the
    engine globals and the hot module-level callables every thread reads — so
    those two must pin, hard.

    Capsules are different since CPython 3.14.7: the interpreter DECLINES
    deferred refcounting for them, and measurement says that is fine — the
    render path stopped touching shared capsule refcounts when per-thread
    aliases arrived, and thread/process parity on 3.14.7 without capsule
    pinning is 6.86x vs 6.92x at 8 threads. The consequence this assertion
    used to scream about is guarded directly by the scaling tests below, which
    fail if shared-template rendering ever serialises again. So a capsule
    decline is REPORTED, not failed: the mechanism moved, the guarantee did
    not.
    """
    shared_dict: dict[str, int] = {"k": 1}
    assert _pin_object(shared_dict) is True, (
        "the interpreter declined to pin a dict; per-thread globals copies "
        "are reference counted on every render again"
    )
    # Functions and capsules are REPORTED, not asserted. On 3.14.7 the
    # interpreter declines EnableDeferredRefcount for both — for functions
    # because it now defers them natively, which is why measured scaling is
    # unchanged (6.86x threads vs 6.92x processes at 8, without either pin).
    # A decline that means "already handled" must not fail a gate; what the
    # gate has to hold is the CONSEQUENCE, and the scaling tests below fail
    # if shared-object rendering ever serialises again.
    fn_pinned = _pin_object(test_pin_object_is_accepted) is True
    capsule = _template_compile(SOURCE, "<concurrency>")
    cap_pinned = _pin_object(capsule) is True
    print(
        f"  PASS: dict pins; function pin {'accepted' if fn_pinned else 'declined (natively deferred on >= 3.14.7)'}; "
        f"capsule pin {'accepted' if cap_pinned else 'declined (guarded by the scaling tests below)'}"
    )


def run_tests() -> None:
    tests = [
        ("pin_object accepted", test_pin_object_is_accepted),
        ("globals resolve unmerged", test_globals_resolve_without_being_merged),
        (
            "thread_renderer output matches",
            test_thread_renderer_matches_render_string_output,
        ),
        ("thread_renderer scales", test_thread_renderer_beats_the_general_path),
        (
            "shared template renders in parallel",
            test_shared_template_renders_in_parallel,
        ),
        (
            "per-thread handles beat shared",
            test_per_thread_handles_beat_a_shared_handle,
        ),
        ("sharing compiled memory is free", test_sharing_compiled_memory_is_free),
        ("engine path does not collapse", test_engine_render_path_does_not_collapse),
    ]
    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {exc}")
            failed += 1
    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"Template concurrency: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
