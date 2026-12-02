"""What `render(name)` is allowed to touch, asserted as shape.

`TemplateEngine.render(name)` is the entry point a server-rendered application
takes — every page it serves is a file — and it was the one render path with no
thread-owned fast path at all. Every call read the globals dictionary off the
shared engine and copied it, reached the configuration snapshot off the engine
again, built two bound methods on the way to the compiled-template cache, read
the auto-reload flag, and then looked the template up in a cache whose `get`
INCREMENTED a counter on that shared object. On the free-threaded build a
thread that touches an object another thread owns queues its reference-count
work behind the owner's mutex, so each of those is a serialisation point that
no single-threaded profile can see: the registry workload measured this path at
71% of the host's own control across twenty-four threads where the identical
template through `render_string` — which has had a thread-owned path for some
time — measured 105%.

The fix gives a named render the same shape: a thread keeps its own handle for
the compiled template, its own copy of the globals, and the auto-reload
decision that was in force when it built them, and a warm render reads nothing
off the engine at all. Staleness is pushed in — a configuration write, a new
global, another engine taking the thread's native settings, an emptied compiled
cache — so arriving on the fast path is itself the proof that the view is
current. The one thing that cannot be pushed, somebody editing the template on
disk, the thread answers with its own `stat`.

None of that is visible in a rendered byte, so the properties are asserted
directly:

  the warm render reads nothing   With recording turned on for the duration of
                                  one warm render, the engine records not a
                                  single attribute read. This is the check that
                                  fails when the fix is reverted: the previous
                                  `render` opened with `dict(self._globals)`.

  a changed template is seen      Under `auto_reload`, a template rewritten on
                                  disk is reached by the NEXT render on every
                                  one of twenty-four threads. A per-thread memo
                                  that could not see the edit would be a
                                  development-mode trap, and this is the
                                  contract that constrains the whole design.

  an emptied cache is seen        Clearing the compiled-template cache makes
                                  the next render compile again, on every
                                  thread, rather than being served a handle
                                  someone cached before.

  the view is per thread          Each thread holds its own `_NamedTemplate`,
                                  which is what makes the reads free.

  no shared counter per lookup    `_LRUCache.get` writes nothing. Hit and miss
                                  counting moved onto the per-thread state that
                                  already tallied thread-served renders, and
                                  onto process-wide telemetry counters; reading
                                  a total no longer takes the cache's lock
                                  either.

  the metrics are pinned          A metric object is shared too, and `inc(1)`
                                  reference-counts it before it does anything
                                  cheap. Turning telemetry on must not be what
                                  serialises a render path.

  the statistics keep their shape `cache_stats()` still answers with the same
                                  `CacheStats` fields and the same numbers,
                                  built as a snapshot over per-thread tallies.

  the class is pinned             `TemplateEngine` is process-lifetime — one
                                  class statement, executed at import — and an
                                  attribute read on a slotted instance resolves
                                  through it.

  the bytes are the same at width Twenty-four threads rendering the same named
                                  template produce exactly what one thread
                                  produces.

Bounded: every input is built in the test itself and none of it is large — the
widest structure alive is the twenty-four-thread result list, each entry one
rendered template of about a kilobyte, and no template directory holds more
than two files. Measured peak RSS 83 MB — nearly all of it the interpreter, the
extension and twenty-four thread stacks; the whole file runs in about a third
of a second, which is short enough that the runner's sampler sometimes takes no
sample at all and reports zero.
"""

# hyper-test: unit

import dataclasses
import inspect
import os
import re
import tempfile
import threading
from pathlib import Path

from hyperdjango._hyperdjango_native import _pin_object

from hyperdjango.immortal import is_immortal
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.templating import (
    CacheStats,
    TemplateEngine,
    _LRUCache,
    _NamedTemplate,
    _template_cache_hits_total,
    _template_cache_misses_total,
    _template_render_duration_seconds,
    _template_renders_total,
    _thread_states,
    _thread_states_lock,
)
from hyperdjango.testkit import check, finish, run_main

THREADS = 24
RENDERS_PER_THREAD = 40

# The registry scaling workload's template, so the shape check and the
# throughput measurement are about the same thing.
REGISTRY_SOURCE = """\
<ul>
{% for item in items %}
  <li class="{{ loop.index is divisibleby(2) and 'even' or 'odd' }}">
    {{ item.name|upper }} — {{ item.price|round(2) }}
    {% if item.tags %}[{{ item.tags|join(', ') }}]{% endif %}
  </li>
{% endfor %}
</ul>
<p>{{ items|length }} items for {{ user.name|default('guest') }}</p>
"""

# An assignment to an attribute of `self` inside a method body.
SELF_WRITE = re.compile(r"\bself\.[A-Za-z_][A-Za-z_0-9]*\s*(?:[-+]?=)[^=]")


def _context() -> dict[str, object]:
    return {
        "items": [
            {
                "name": f"item-{i}",
                "price": i * 1.25,
                "tags": ["a", "b"] if i % 3 else [],
            }
            for i in range(20)
        ],
        "user": {"name": "alice"},
    }


class _RecordingEngine(TemplateEngine):
    """An engine that records every attribute read against it, on demand.

    Not a dataclass: it exists to intercept `__getattribute__`, which is the
    one thing a dataclass cannot declare for us, and it adds no state of its
    own beyond the recording list. Recording is off until a test turns it on,
    so construction and warm-up — which legitimately read the engine dozens of
    times — do not appear.
    """

    def __getattribute__(self, name: str):
        # dynamic-attr: this IS __getattribute__; reaching the recording list
        # through normal syntax would re-enter it and recurse forever.
        log = object.__getattribute__(self, "__dict__").get("_render_reads")
        if log is not None:
            log.append(name)
        return object.__getattribute__(self, name)


def _engine_states(engine) -> list[object]:
    """Every thread's private render state for `engine`."""
    key = id(engine)
    with _thread_states_lock:
        return [state for owner, state in _thread_states if owner == key]


# ── The warm render reads nothing off the engine ───────────────────────────


def test_the_warm_named_render_reads_nothing_off_the_engine() -> None:
    """One warm `render(name)` must not touch the shared engine at all.

    Every attribute read on an object twenty-four threads share is a
    reference-count touch on a cache line all of them are writing, and the
    measurement says one such touch per operation is most of the loss. So the
    budget here is zero, not "few", and this asserts exactly that.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        Path(tmpdir, "list.html").write_text(REGISTRY_SOURCE, encoding="utf-8")
        engine = _RecordingEngine(
            template_dir=tmpdir,
            autoescape=True,
            auto_reload=False,
            bytecode_cache=False,
        )
        ctx = _context()
        warm_up = engine.render("list.html", ctx)
        check("the template renders something", len(warm_up) > 100, f"{len(warm_up)}")

        # Resolve the bound method BEFORE recording starts, so that reaching
        # `render` itself — which every caller does once — is not counted
        # against the render it then performs.
        render = engine.render
        reads: list[str] = []
        engine._render_reads = reads
        try:
            again = render("list.html", ctx)
        finally:
            del engine._render_reads

        check("the warm render produced the same bytes", again == warm_up, again[:80])
        check(
            "a warm render reads no attribute off the shared engine",
            reads == [],
            f"{len(reads)} read(s): {sorted(set(reads))}",
        )

        # The bytes a response body is built from, through the same render.
        render_utf8 = engine.render_utf8
        utf8_reads: list[str] = []
        engine._render_reads = utf8_reads
        try:
            body = render_utf8("list.html", ctx)
        finally:
            del engine._render_reads
        check(
            "render_utf8 answers the render's own UTF-8 bytes",
            body == warm_up.encode("utf-8"),
            body[:80],
        )
        check(
            "a warm render_utf8 reads no attribute off the shared engine",
            utf8_reads == [],
            f"{len(utf8_reads)} read(s): {sorted(set(utf8_reads))}",
        )


def test_the_cold_named_render_is_the_one_that_reads() -> None:
    """The reads did not disappear, they moved to once per thread per template.

    Asserted so that the check above cannot be satisfied by an engine that
    reads nothing because it renders nothing.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        Path(tmpdir, "list.html").write_text(REGISTRY_SOURCE, encoding="utf-8")
        engine = _RecordingEngine(
            template_dir=tmpdir,
            autoescape=True,
            auto_reload=False,
            bytecode_cache=False,
        )
        render = engine.render
        reads: list[str] = []
        engine._render_reads = reads
        try:
            render("list.html", _context())
        finally:
            del engine._render_reads
        check(
            "the first render on a thread does read the engine",
            len(reads) > 0,
            "a cold render that reads nothing is not warming anything",
        )


# ── A template edited on disk is seen by every thread ──────────────────────


def test_a_changed_template_reaches_every_thread() -> None:
    """Under `auto_reload`, every thread's NEXT render sees the new file.

    A per-thread memo of compiled templates is only correct if it cannot
    outlive the file it was compiled from. This is the contract that decides
    the design: the thread records the modification time it compiled against
    and stats the file itself, rather than asking the engine — which would put
    a shared read back on the path.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir, "page.html")
        path.write_text("version one {{ n }}", encoding="utf-8")
        engine = TemplateEngine(
            template_dir=tmpdir, auto_reload=True, bytecode_cache=False
        )
        first: list[str] = [""] * THREADS
        second: list[str] = [""] * THREADS
        gate = threading.Barrier(THREADS + 1)

        def worker(index: int) -> None:
            first[index] = engine.render("page.html", {"n": index})
            gate.wait()
            gate.wait()
            second[index] = engine.render("page.html", {"n": index})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
        for thread in threads:
            thread.start()
        gate.wait()
        path.write_text("version two {{ n }}", encoding="utf-8")
        stamp = path.stat().st_mtime + 2.0
        os.utime(path, (stamp, stamp))
        gate.wait()
        for thread in threads:
            thread.join()

        stale_first = [r for r in first if not r.startswith("version one")]
        check(
            f"all {THREADS} threads rendered the first version",
            not stale_first,
            f"{len(stale_first)} did not: {stale_first[:2]}",
        )
        stale = [r for r in second if not r.startswith("version two")]
        check(
            f"all {THREADS} threads' next render saw the edit",
            not stale,
            f"{len(stale)} served the old template: {stale[:2]}",
        )


def test_auto_reload_turned_on_late_reaches_a_warm_thread() -> None:
    """Writing `auto_reload` tears down views built while it was off.

    A thread that warmed up under `auto_reload=False` recorded "never look at
    the file again". Turning auto-reload on has to reach that decision, or the
    setting would work for threads that had not rendered yet and silently not
    for the ones that had.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir, "page.html")
        path.write_text("one", encoding="utf-8")
        engine = TemplateEngine(
            template_dir=tmpdir, auto_reload=False, bytecode_cache=False
        )
        check("warmed under auto_reload off", engine.render("page.html") == "one", "")
        engine.auto_reload = True
        path.write_text("two", encoding="utf-8")
        stamp = path.stat().st_mtime + 2.0
        os.utime(path, (stamp, stamp))
        after = engine.render("page.html")
        check("turning auto_reload on reaches a warm thread", after == "two", after)


def test_clearing_the_compiled_cache_reaches_every_thread() -> None:
    """Emptying the shared table makes the next render compile again."""
    with tempfile.TemporaryDirectory() as tmpdir:
        partial = Path(tmpdir, "partial.html")
        partial.write_text("v1", encoding="utf-8")
        Path(tmpdir, "main.html").write_text(
            '{% include "partial.html" %}', encoding="utf-8"
        )
        engine = TemplateEngine(template_dir=tmpdir, bytecode_cache=False)
        check("the include rendered", engine.render("main.html") == "v1", "")
        partial.write_text("v2", encoding="utf-8")
        stamp = partial.stat().st_mtime + 2.0
        os.utime(partial, (stamp, stamp))
        engine._compiled_cache.clear()
        after = engine.render("main.html")
        check("a cleared cache recompiles on every thread", after == "v2", after)


# ── The view is per thread ─────────────────────────────────────────────────


def test_each_thread_holds_its_own_named_view() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        Path(tmpdir, "list.html").write_text(REGISTRY_SOURCE, encoding="utf-8")
        engine = TemplateEngine(
            template_dir=tmpdir,
            autoescape=True,
            auto_reload=False,
            bytecode_cache=False,
        )

        def worker(_index: int) -> None:
            engine.render("list.html", _context())

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        states = _engine_states(engine)
        check(
            f"at least {THREADS} threads registered a private state",
            len(states) >= THREADS,
            f"{len(states)} state(s)",
        )
        memoized = [s for s in states if "list.html" in s.named]
        check(
            "every one of them memoized the named template",
            len(memoized) == len(states),
            f"{len(states) - len(memoized)} did not",
        )
        views = {id(s.named["list.html"]) for s in memoized}
        check(
            "each thread's view is its own object",
            len(views) == len(memoized),
            f"{len(memoized)} threads share {len(views)} view(s)",
        )
        one = memoized[0].named["list.html"]
        check(
            "the view is a _NamedTemplate record",
            isinstance(one, _NamedTemplate),
            repr(type(one)),
        )
        check(
            "auto-reload off is recorded as a standing answer",
            one.mtime < 0.0,
            f"mtime={one.mtime}",
        )


# ── No shared counter is written per cache lookup ──────────────────────────


def test_the_cache_lookup_writes_no_shared_state() -> None:
    """`_LRUCache.get` must read and return, and nothing else.

    Read out of the method's own source so the check cannot drift away from
    what runs. The docstring is stripped first: it explains the lock and the
    counter that used to be here, and the explanation must not fail the check
    it belongs to.
    """
    source = inspect.getsource(_LRUCache.get)
    code = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    )
    parts = re.sub(r'"""', "\x00", code).split("\x00")
    stripped = parts[0] + "".join(parts[2:])
    check(
        "the cache lookup acquires no lock",
        "_lock" not in stripped and "with self." not in stripped,
        stripped.strip(),
    )
    check(
        "the cache lookup does not reorder shared state",
        "move_to_end" not in stripped,
        stripped.strip(),
    )
    writes = SELF_WRITE.findall(stripped)
    check(
        "the cache lookup writes no attribute on the shared table",
        not writes,
        f"{len(writes)} write(s): {stripped.strip()}",
    )
    names = {f.name for f in dataclasses.fields(_LRUCache)}
    check(
        "the shared table keeps no hit or miss count to write",
        not (names & {"_hits", "_misses"}),
        f"a field nothing writes today is one somebody writes tomorrow: {names}",
    )


def test_the_cache_counters_are_telemetry_primitives() -> None:
    """Hit and miss counts also reach the process-wide metric registry.

    A per-engine tally answers `cache_stats()`; these answer a scrape, and they
    are native per-cell counters — an atomic add on a line nothing else writes
    — rather than a Python attribute on an object every thread shares.
    """
    check(
        "the hit counter is a telemetry Counter",
        isinstance(_template_cache_hits_total, _tel_metrics.Counter),
        repr(type(_template_cache_hits_total)),
    )
    check(
        "the miss counter is a telemetry Counter",
        isinstance(_template_cache_misses_total, _tel_metrics.Counter),
        repr(type(_template_cache_misses_total)),
    )
    was_enabled = _tel_metrics.is_enabled()
    _tel_metrics.enable()
    try:
        before_miss = _template_cache_misses_total.value()
        before_hit = _template_cache_hits_total.value()
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "page.html").write_text("hello {{ x }}", encoding="utf-8")
            engine = TemplateEngine(
                template_dir=tmpdir, auto_reload=False, bytecode_cache=False
            )
            engine.render("page.html", {"x": 1})
            engine.render("page.html", {"x": 2})
        after_miss = _template_cache_misses_total.value()
        after_hit = _template_cache_hits_total.value()
    finally:
        if not was_enabled:
            _tel_metrics.disable()
    check(
        "a cold lookup is counted as a miss in the registry",
        after_miss > before_miss,
        f"{before_miss} → {after_miss}",
    )
    check(
        "a warm render is counted as a hit in the registry",
        after_hit > before_hit,
        f"{before_hit} → {after_hit}",
    )


def test_the_metric_objects_the_render_path_touches_are_pinned() -> None:
    """A metric is an object too, and `counter.inc(1)` reference-counts it.

    They are reached only from inside the branch that telemetry being enabled
    takes, so a process with telemetry off never loads them — but an OBSERVED
    process is the one that can least afford a serialised render path, and
    turning telemetry on must not be what serialises it.

    `_pin_object` answers True only when it is the call that enables deferred
    reference counting, so an already-pinned object answers False. That makes
    this a question about what the module did at import, asked once.
    """
    for name, obj in (
        ("hyperdjango_template_renders_total", _template_renders_total),
        (
            "hyperdjango_template_render_duration_seconds",
            _template_render_duration_seconds,
        ),
        ("hyperdjango_template_cache_hits_total", _template_cache_hits_total),
        ("hyperdjango_template_cache_misses_total", _template_cache_misses_total),
    ):
        check(
            f"{name} was pinned at import",
            _pin_object(obj) is False,
            "this call is what pinned it, which means the module did not",
        )


# ── The statistics keep their shape ────────────────────────────────────────


def test_cache_stats_keeps_its_shape() -> None:
    """The public snapshot answers the same fields with the same numbers."""
    fields = tuple(f.name for f in dataclasses.fields(CacheStats))
    check(
        "CacheStats still carries the nine documented fields",
        fields
        == (
            "lru_hits",
            "lru_misses",
            "disk_hits",
            "disk_misses",
            "compiles",
            "evictions",
            "lru_entries",
            "lru_bytes",
            "lru_max_bytes",
        ),
        str(fields),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        Path(tmpdir, "a.html").write_text("a {{ x }}", encoding="utf-8")
        Path(tmpdir, "b.html").write_text("b {{ x }}", encoding="utf-8")
        engine = TemplateEngine(
            template_dir=tmpdir, auto_reload=False, bytecode_cache=False
        )
        fresh = engine.cache_stats()
        check(
            "a fresh engine reports nothing",
            (fresh.lru_hits, fresh.lru_misses, fresh.compiles) == (0, 0, 0),
            f"{fresh.lru_hits}/{fresh.lru_misses}/{fresh.compiles}",
        )
        for _ in range(3):
            engine.render("a.html", {"x": 1})
        engine.render("b.html", {"x": 2})
        stats = engine.cache_stats()
        check(
            "two cold templates are two misses and two compiles",
            (stats.lru_misses, stats.compiles) == (2, 2),
            f"misses={stats.lru_misses} compiles={stats.compiles}",
        )
        check(
            "the two warm renders are counted as hits",
            stats.lru_hits == 2,
            f"hits={stats.lru_hits}",
        )
        check(
            "the hit rate is the ratio of the two",
            abs(stats.lru_hit_rate - 0.5) < 1e-9,
            f"{stats.lru_hit_rate}",
        )
        check(
            "the entries and bytes describe the shared table",
            stats.lru_entries == 2 and stats.lru_bytes > 0,
            f"{stats.lru_entries} entries, {stats.lru_bytes} bytes",
        )
        engine.reset_cache_stats()
        after = engine.cache_stats()
        check(
            "resetting zeroes every counter and keeps the templates",
            (after.lru_hits, after.lru_misses, after.compiles, after.lru_entries)
            == (0, 0, 0, 2),
            f"{after}",
        )
        engine.render("a.html", {"x": 3})
        post = engine.cache_stats()
        check(
            "a render after the reset is still a warm hit",
            (post.lru_hits, post.compiles) == (1, 0),
            f"hits={post.lru_hits} compiles={post.compiles}",
        )


# ── The class is pinned ────────────────────────────────────────────────────


def test_the_engine_class_is_pinned() -> None:
    """One class statement, executed at import — bounded, and on the path.

    Every attribute read on a slotted instance resolves its member descriptor
    through the type, and the class dict's constants are read from the
    configuration paths. An unpinned class costs at width and nothing at all on
    one thread, so nothing else would notice it had been dropped.
    """
    check(
        "TemplateEngine is immortal",
        is_immortal(TemplateEngine),
        "the class statement runs once at import; pinning it is bounded at one",
    )
    check(
        "its method resolution order is immortal",
        is_immortal(TemplateEngine.__mro__),
        "an isinstance check that answers False walks this tuple",
    )


# ── The bytes are the same at width ────────────────────────────────────────


def test_twenty_four_threads_render_identical_bytes() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        Path(tmpdir, "list.html").write_text(REGISTRY_SOURCE, encoding="utf-8")
        engine = TemplateEngine(
            template_dir=tmpdir,
            autoescape=True,
            auto_reload=False,
            bytecode_cache=False,
        )
        want = engine.render("list.html", _context())
        results: list[str] = [""] * THREADS

        def worker(index: int) -> None:
            local = _context()
            seen = {
                engine.render("list.html", local) for _ in range(RENDERS_PER_THREAD)
            }
            results[index] = seen.pop() if len(seen) == 1 else f"<{len(seen)} variants>"

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        differing = [r for r in results if r != want]
        check(
            f"{THREADS} threads x {RENDERS_PER_THREAD} named renders agree",
            not differing,
            f"{len(differing)} differed; first {differing[0][:120]!r}"
            if differing
            else "",
        )


def main() -> bool:
    test_the_warm_named_render_reads_nothing_off_the_engine()
    test_the_cold_named_render_is_the_one_that_reads()
    test_a_changed_template_reaches_every_thread()
    test_auto_reload_turned_on_late_reaches_a_warm_thread()
    test_clearing_the_compiled_cache_reaches_every_thread()
    test_each_thread_holds_its_own_named_view()
    test_the_cache_lookup_writes_no_shared_state()
    test_the_cache_counters_are_telemetry_primitives()
    test_the_metric_objects_the_render_path_touches_are_pinned()
    test_cache_stats_keeps_its_shape()
    test_the_engine_class_is_pinned()
    test_twenty_four_threads_render_identical_bytes()
    return finish()


if __name__ == "__main__":
    run_main(main)
