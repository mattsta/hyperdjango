"""
HyperDjango template engine — native Zig compilation.

Compiles templates to Zig node trees at load time, renders by walking the tree
and writing directly to a contiguous buffer. Full Jinja2 syntax compatibility.

Usage:
    engine = TemplateEngine("templates")
    html = engine.render("index.html", {"title": "Hello", "items": [1, 2, 3]})
"""

import contextlib
import os
import tempfile
import time as _time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Lock
from types import CapsuleType

import hyperdjango._hyperdjango_native as _native_module
from hyperdjango._hyperdjango_native import (
    _pin_object,
    _template_alias,
    _template_bind_filters,
    _template_compile,
    _template_deserialize,
    _template_filter_registry,
    _template_register_filter,
    _template_render,
    _template_serialize,
    _template_set_delimiters,
    _template_set_i18n_callback,
    _template_set_loader,
    _template_set_safety_limits,
    _template_set_sandbox,
    _template_set_undefined_mode,
    _template_strftime_now,
)
from hyperdjango._hyperdjango_native import (
    _template_set_autoescape as _native_set_autoescape,
)
from hyperdjango._hyperdjango_native import (
    _template_set_block_trimming as _native_set_block_trimming,
)
from hyperdjango.boundedmap import BoundedMap, Eviction, LockedBoundedMap
from hyperdjango.clock import local_now
from hyperdjango.conf import get_setting
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.native import _tls_get, _tls_set, fast_json_dumps, fast_json_loads
from hyperdjango.native._crypto import md5_hex
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import thread_slot
from hyperdjango.timeformat import strftime_text

# ── Native telemetry (zero cost when disabled) ──────────────────────────────
#
# One Counter for total renders (cheap monotonic) plus one Histogram for the
# render-duration distribution. Buckets are tuned for the cached render path
# (median ~40 μs) up through cold-cache compiles (~7 ms upper end). The
# histogram bucket count is the same as the default — only the values differ.
#
# We deliberately don't label by template name: cardinality could explode
# in apps with many partials. Per-template hot-path detail goes through the
# tracer's per-render span (when sampling fires) and the template engine's
# own LRU stats.

_TEMPLATE_RENDER_BUCKETS: tuple[float, ...] = (
    0.00001,  # 10 μs
    0.000025,  # 25 μs
    0.00005,  # 50 μs
    0.0001,  # 100 μs
    0.00025,  # 250 μs
    0.0005,  # 500 μs
    0.001,  # 1 ms
    0.0025,  # 2.5 ms
    0.005,  # 5 ms
    0.01,  # 10 ms
    0.025,  # 25 ms
    0.1,  # 100 ms
)

# Bound once instead of looked up per render. `_tel_metrics.is_enabled` is two
# shared touches — the module object and the function — on a path where a
# single shared touch per operation measured 0.12x aggregate throughput on 8
# threads.
_tel_is_enabled = _tel_metrics.is_enabled
_pin_object(_tel_is_enabled)


@lru_cache(maxsize=1)
def _engine_build_id() -> str:
    """A short identity for the native engine currently loaded.

    The disk bytecode cache stores COMPILED templates, and what a template
    compiles to is decided by the engine — not only by the template's own
    source, which is all the cache's validation looks at. So a rebuilt engine
    kept serving artifacts produced by the previous one: a fix to how templates
    compile applied to every template that had never been cached and to none
    that had, which reads as the fix not working.

    That cost real time to find. It also would not be a puzzle in production,
    it would be a deployment that keeps the old behaviour for exactly the
    templates that are hot enough to have been cached.

    The extension's size and modification time identify a build well enough for
    this: rebuilding changes at least one of them, and nothing else does. It
    goes in the DIRECTORY name rather than inside the files so that switching
    back to a previous build finds its own cache intact instead of a cache it
    has to reject and rewrite.
    """
    try:
        stat = Path(_native_module.__file__).stat()
    except OSError, TypeError, AttributeError:
        # A frozen or in-memory extension has no file to stat. Sharing one
        # bucket is what the cache did before this existed, and the format
        # version still guards the wire layout.
        return "unknown"
    # int-format: once per engine, naming its cache directory — no request builds it
    return f"{stat.st_size:x}-{int(stat.st_mtime):x}"


_template_renders_total = _tel_metrics.Counter(
    "hyperdjango_template_renders_total",
    "Total template renders dispatched through TemplateEngine.",
)
_template_render_duration_seconds = _tel_metrics.Histogram(
    "hyperdjango_template_render_duration_seconds",
    "Template render duration in seconds (cache hit + miss combined).",
    buckets=_TEMPLATE_RENDER_BUCKETS,
)
# The compiled-template cache, as a scrape. These count what `cache_stats()`
# counts — a hit is a render served without compiling, from a thread's own view
# or from the shared table — and they exist because a counter has to live
# SOMEWHERE that is not an attribute on an object twenty-four threads share.
# A native per-cell counter is an atomic add on a line nothing else writes; the
# Python attribute they replace took the shared object's lock to increment and
# a mutex to read back.
#
# A process-wide series cannot also be the per-engine answer `cache_stats()`
# gives — these are inert unless telemetry is enabled, and an application runs
# several engines — so the per-engine tally lives on each thread's own render
# state and is summed on demand. Two counters, one question, and neither of
# them on a shared object.
_template_cache_hits_total = _tel_metrics.Counter(
    "hyperdjango_template_cache_hits_total",
    "Renders served from a compiled template that was already in hand.",
)
_template_cache_misses_total = _tel_metrics.Counter(
    "hyperdjango_template_cache_misses_total",
    "Lookups that found no compiled template and had to load or compile one.",
)


# NO `threading.local` ANYWHERE ON A RENDER PATH — not even reads.
#
# The old rule here ("one local write, then reads are free") was written for
# the GIL build and is FALSE on free-threaded CPython: reading a
# `threading.local` attribute goes through `local_getattro`, which calls
# `PyType_GetModuleByDef`, which takes a PROCESS-WIDE mutex. A native profile
# of eight render threads put 26.8% of every sample in `swtch_pri` — threads
# yielding while they queued on that one lock — reached through exactly this
# read. One local read per render was enough to cut 8-thread scaling from the
# gated 6.5x down to ~4x, and no single-thread profile can ever see it.
#
# Per-thread state therefore lives in a native thread slot
# (`hyperdjango.threadstate`): `_tls_get` reads the thread's own storage in one
# C call, with no Python container between the thread and its state. A module
# dict keyed by `get_ident()` — what this used before — is a container every
# render thread reads, and it tied the state to the IDENT: a thread that reused
# a finished thread's ident inherited that thread's record of which engine's
# configuration its native state held, while the native state was fresh.


# Stands for "no engine's configuration": what a thread's native render
# settings hold before any engine has pushed into them, and what a thread's
# view of an engine is reset to when that engine stops being the one installed.
# A distinct object rather than `None`, because an engine's own
# `_config_snapshot` IS `None` between a configuration change and the next
# render that rebuilds it — so with `None` on both sides,
# `state.snapshot is engine._config_snapshot` answered "still current" for a
# view that had just been invalidated.
_NO_CONFIG_APPLIED: object = immortal(object())
_pin_object(_NO_CONFIG_APPLIED)


@dataclass(slots=True)
class _ThreadSlot:
    """Everything one thread owns for templating: render states per engine,
    template handles, the config snapshot it has pushed into the native
    thread-local state, and the in-flight compile's dependency accumulator.

    `config_snapshot` is the authority for what the NATIVE thread-local render
    configuration currently holds — sandbox, autoescape, delimiters, loader,
    undefined mode, safety limits — of which Zig keeps one set per thread, not
    one per engine. Everything that changes it goes through `_push_config`,
    which also tears down every other engine's view in `states` — so an engine
    that renders here after another engine did is taken off its warm path and
    puts its own configuration back before rendering.
    """

    states: dict[int, _ThreadRenderState]
    handles: BoundedMap[int, object]
    config_snapshot: object = _NO_CONFIG_APPLIED
    compile_acc: dict | None = None


#: This thread's `_ThreadSlot`. Every render thread in this platform — native
#: workers, task workers, executor threads — is created at startup and lives
#: for the whole serve, so a slot is built once per thread and never reclaimed:
#: no lifecycle machinery here, by design. A thread's slot goes with the thread.
_TEMPLATING_SLOT: int = thread_slot("templating.thread")


def _slot() -> _ThreadSlot:
    """This thread's slot: one native thread-slot read, nothing shared."""
    slot = _tls_get(_TEMPLATING_SLOT)
    if slot is None:
        slot = _ThreadSlot(states={}, handles=BoundedMap(_MAX_THREAD_HANDLES))
        _tls_set(_TEMPLATING_SLOT, slot)
    return slot


@dataclass(frozen=True, slots=True)
class _ConfigSnapshot:
    """Frozen render configuration, built once and shared by every thread.

    Exists so the render path reads ONE attribute off the shared engine instead
    of seventeen. Frozen because it is published to other threads and pinned:
    once handed out it must not change, and a new one is built instead.
    """

    mode_int: int
    sandboxed: bool
    trim_blocks: bool
    lstrip_blocks: bool
    autoescape: bool
    max_string_len: int
    max_array_count: int
    max_expr_depth: int
    max_include_depth: int
    max_include_expansion_bytes: int
    delims: tuple[str, str, str, str, str, str]
    i18n_callback: Callable | None
    loader: Callable


# Engine attributes that feed the render configuration. Writing any of them
# invalidates the snapshot; writing anything else (caches, counters) does not.
_CONFIG_FIELDS = frozenset(
    {
        "undefined",
        "sandboxed",
        "trim_blocks",
        "lstrip_blocks",
        "autoescape",
        "max_string_len",
        "max_array_count",
        "max_expr_depth",
        "max_include_depth",
        "max_include_expansion_bytes",
        "block_start_string",
        "block_end_string",
        "variable_start_string",
        "variable_end_string",
        "comment_start_string",
        "comment_end_string",
        "i18n_callback",
        "template_dir",
    }
)

_DEFAULT_DELIMS = ("{%", "%}", "{{", "}}", "{#", "#}")


def _push_config(slot: _ThreadSlot, snapshot: _ConfigSnapshot) -> None:
    """Install one render configuration into this thread's native state.

    The ONE place the native thread-local render configuration is written, so
    "what Zig holds for this thread" and `slot.config_snapshot` cannot
    disagree.

    Installing also EVICTS every other engine's warm view on this thread. Zig
    keeps one set of render settings per thread, not one per engine, so an
    engine that renders here takes the settings away from whoever had them:
    sandbox, autoescape, delimiters, loader, undefined mode, safety limits. A
    warm render reads none of that — it goes straight to the compiled handle —
    so an engine whose settings had been taken away went on rendering under the
    other engine's. A `sandboxed=True` engine resolved `{{ x.__class__ }}`
    instead of refusing it, from its second render onwards, once any other
    engine had rendered on the thread.

    Evicting here rather than testing on the render path is what keeps the warm
    path free: a render that finds its own view intact knows, without asking,
    that its engine still owns the thread. The eviction runs only when the
    installed configuration actually changes.
    """
    _template_set_undefined_mode(snapshot.mode_int)
    _template_set_sandbox(1 if snapshot.sandboxed else 0)
    _native_set_block_trimming(
        1 if snapshot.trim_blocks else 0, 1 if snapshot.lstrip_blocks else 0
    )
    # Push the engine-level autoescape default into the native thread-local.
    # The Zig base defaults to escaping; without this a non-default
    # autoescape value never reaches the engine.
    _native_set_autoescape(1 if snapshot.autoescape else 0)
    _template_set_safety_limits(
        snapshot.max_string_len,
        snapshot.max_array_count,
        snapshot.max_expr_depth,
        snapshot.max_include_depth,
        snapshot.max_include_expansion_bytes,
    )
    if snapshot.delims != _DEFAULT_DELIMS:
        _template_set_delimiters(*snapshot.delims)
    else:
        _template_set_delimiters("", "", "", "", "", "")  # reset to defaults
    _template_set_i18n_callback(snapshot.i18n_callback)
    _template_set_loader(snapshot.loader)
    slot.config_snapshot = snapshot
    for state in slot.states.values():
        if state.snapshot is not snapshot:
            state.snapshot = _NO_CONFIG_APPLIED
            state.globals = None
            # Named views go with them: an engine whose settings were taken
            # away must reinstall them before it renders again, and the named
            # fast path is the one that asks nothing.
            state.named.clear()


# The per-compile dependency accumulator lives on `_ThreadSlot.compile_acc`:
# the Zig loader callback (_load_template_source) runs synchronously on the
# compiling thread, so keeping the in-flight compile's dependency dict on that
# thread's slot gives two concurrent compiles on the SAME engine their own
# accumulators. A shared engine attribute would interleave clear()/fill and the
# Merkle snapshot written to .hztc.meta could omit a template's includes —
# leaving cached bytecode never invalidated when that include is edited.
# `compile_acc` is the current compile's dict, or None when no compile is in
# flight on this thread.


# Per-thread template handles.
#
# A compiled template is shared by every worker thread, which means every
# render passes the SAME Python object and touches its reference count — one
# cache line moving between cores on each call. It is a per-call cost, so it
# is invisible on a large template and decisive on a small one. Measured
# aggregate throughput at 8 threads relative to one, by output size:
#
#     output bytes   one shared handle   a handle per thread
#                8               0.16x                 5.47x
#              512               0.21x                 4.31x
#             4096               0.34x                 5.52x
#            65536               5.09x                 5.32x
#
# Giving each thread its own handle to the SAME compiled template removes it.
# What is duplicated is a 56-byte capsule per thread per template; the compiled
# node tree stays shared, and sharing it costs nothing — the aliased numbers
# above match a full per-thread copy at every size.
#
# Keyed by `id()` of the owning capsule, which makes recompiles self-
# invalidating: a reloaded template is a new capsule with a new identity, so
# the stale handle is simply never looked up again. That is safe because a
# handle holds a reference to its owner, so an owner in this table cannot be
# freed and cannot have its id reused.
# Bound on handles (and on string keys and named views) one thread keeps, each
# a BoundedMap. Reached only by a process rendering more distinct templates
# than this per thread, where the oldest gives way and costs one alias rebuild
# if it comes back, rather than growing without limit. Another thread may
# clear these maps (an invalidation pushed to every thread's view); the
# owner's store tolerates that clear landing mid-eviction.
_MAX_THREAD_HANDLES = 512


@dataclass(frozen=True, slots=True)
class _CompiledTemplate:
    """A compiled template and the modification time it was built from.

    The pair travels together because separating them is a correctness bug,
    not an inconvenience. A caller that took the compiled template and then
    asked the cache for its timestamp could be handed a timestamp belonging to
    a template another thread had just recompiled — the two would agree with
    the file, and the caller would go on rendering the version it holds. The
    modification time is `None` where freshness is not in question, which is
    everywhere auto-reload is off.
    """

    capsule: object
    mtime: float | None


@dataclass(slots=True)
class _NamedTemplate:
    """One thread's warm view of a template it renders by NAME.

    `render(name)` is the entry point a server-rendered application takes —
    every page is a file — and it had no thread-owned path at all: it read the
    globals, the configuration snapshot, the compiled-template cache and the
    auto-reload flag off the shared engine on every call, and the cache read
    bumped a counter on a shared object. This is what a thread keeps so that
    none of that happens a second time.

    `mtime` carries the auto-reload contract rather than deferring to the
    engine. A render under `auto_reload` must see a template edited on disk,
    and asking the ENGINE whether auto-reload is on would be a shared read on
    exactly the path this record exists to keep clean — so the answer is
    recorded here when the view is built: a negative `mtime` means auto-reload
    was off when this thread warmed up and the file is never stat'ed, and any
    other value is the modification time the compiled template was built from,
    compared against the file's own before every render. Writing `auto_reload`
    on the engine tears these views down, so a thread cannot go on trusting a
    decision the engine has since changed.
    """

    handle: object
    path: str
    mtime: float


@dataclass(slots=True)
class _ThreadRenderState:
    """One thread's private view of an engine.

    Reads off a SHARED object are the expensive thing on a concurrent path:
    each one touches a reference count every core is writing to. Measured at
    eleven such reads per operation, throughput went from 4.94M/sec on one
    thread to 304K/sec on eight, while every other primitive scaled ~4.2x.
    Method calls are the same cost — `self.method(...)` builds a bound method
    object and touches the same shared counts.

    So the render path reads from here instead. Everything in this object is
    owned by one thread, and reads off a thread-owned object cost nothing:
    the compiled-template handles it renders through, the source-to-key
    memo, and whether this thread has pushed the engine's configuration into
    native thread-local state.

    Templates and their caches are small, so a private cache per thread costs
    little and removes the sharing entirely. The compiled node trees behind the
    handles are still shared — sharing THAT was measured to be free.
    """

    handles: BoundedMap[str, object]
    string_keys: BoundedMap[int, tuple[str, str]]
    # Templates this thread renders by name, memoized by the name the caller
    # passes. Separate from `handles` — which is keyed by the compiled-cache
    # key — because a named render must reach its handle from the ONE string it
    # is given, without hashing a source or consulting the shared cache to turn
    # that string into a key.
    named: BoundedMap[str, _NamedTemplate]
    # The engine configuration this view was populated under, and therefore the
    # one this thread's native render settings held at the time. Reset to
    # `_NO_CONFIG_APPLIED` — never to `None`, which an engine's own snapshot can
    # legitimately be — when the engine's configuration changes or when another
    # engine takes the thread's settings. `globals` below is cleared with it, so
    # the warm path's existing `globals is not None` test is also the test that
    # this view is still current.
    snapshot: object = _NO_CONFIG_APPLIED
    # The engine's globals, cached here so the render path never reads them off
    # the shared engine. Held rather than copied: the dictionary is pinned, so
    # taking a reference to it from thread-owned state costs nothing, while
    # `dict(self._globals)` cost an allocation and a reference-count touch per
    # value on every render.
    globals: dict[str, object] | None = None
    # Renders served from this thread's own cache, never reaching the shared
    # LRU. Counted here — a thread-owned integer costs nothing — and summed
    # into `cache_stats()` so the reported hit rate still describes the whole
    # engine rather than only the renders that happened to miss locally.
    hits: int = 0
    # This thread's lookups in the SHARED compiled-template table, tallied for
    # the same reason and in the same place. They used to be two integers on
    # the `_LRUCache` itself, which meant every lookup wrote an attribute on an
    # object every thread reads and every read of the total took the cache's
    # mutex. Summing per-thread tallies on demand costs a walk of a list that
    # holds one entry per (thread, engine) and is paid by whoever asks for the
    # statistics, which is a report — never a render.
    lru_hits: int = 0
    lru_misses: int = 0


# Per-thread render state reaches here through `_slot()` — see the rule at its
# definition: on free-threaded CPython even READING a `threading.local` takes a
# process-wide mutex (`local_getattro` → `PyType_GetModuleByDef`), measured at
# 26.8% of all samples across eight render threads. `states` is keyed by engine
# identity, so one thread can render through several engines; `handles` is
# keyed by the owning capsule's identity and is engine-independent — the same
# compiled template reached through two engines needs one handle per thread.

# SHARED STATE, written once per (thread, engine) and read only by
# `cache_stats()`. Every thread's private state is registered here so the
# diagnostic can see renders it served locally. Appending is rare enough that
# the lock never appears on a render path.
_thread_states: list[tuple[int, _ThreadRenderState]] = []

_thread_states_lock = Lock()


def _thread_state(slot: _ThreadSlot, engine) -> _ThreadRenderState:
    """This thread's private state for `engine`, created on first render.

    Keyed by `id(engine)` rather than by the engine itself: looking the
    engine up by identity avoids taking a reference to it, which is the cost
    this whole mechanism exists to avoid -- and so does reading anything off
    it (a key stored ON the engine is an attribute read every thread makes on
    one shared object, per render). An id is reused once its engine is
    collected; a new engine at a dead one's id resets what the dead one left
    under it as it is constructed (`_reclaim_thread_states`), so it never
    inherits warm handles compiled from another directory or its counts.

    Takes the slot rather than finding it, because the caller needs the slot
    anyway — it is what a cold render installs its configuration into — and
    finding it twice would put a second thread-slot read on the
    path.
    """
    # Traffic on dicts this thread owns. No `threading.local` — its read path
    # takes a process-wide mutex on the free-threaded build.
    states = slot.states
    key = id(engine)
    state = states.get(key)
    if state is None:
        state = _ThreadRenderState(
            handles=BoundedMap(_MAX_THREAD_HANDLES),
            string_keys=BoundedMap(_MAX_THREAD_HANDLES),
            named=BoundedMap(_MAX_THREAD_HANDLES),
        )
        states[key] = state
        with _thread_states_lock:
            _thread_states.append((key, state))
    return state


@dataclass(frozen=True, slots=True)
class _ThreadTally:
    """One engine's cache counters, summed across every thread that rendered.

    The counters are kept per thread precisely so that counting costs nothing,
    which means the TOTAL only exists when somebody asks for it. This is that
    answer: built on demand by `cache_stats()`, never on a render path.
    """

    thread_hits: int
    lru_hits: int
    lru_misses: int


def _thread_tallies(engine) -> _ThreadTally:
    """Sum every thread's cache counters for `engine`."""
    key = id(engine)
    thread_hits = 0
    lru_hits = 0
    lru_misses = 0
    with _thread_states_lock:
        for owner, state in _thread_states:
            if owner == key:
                thread_hits += state.hits
                lru_hits += state.lru_hits
                lru_misses += state.lru_misses
    return _ThreadTally(thread_hits, lru_hits, lru_misses)


def _count_lookup(state: _ThreadRenderState, hit: bool) -> None:
    """Record one lookup in the shared compiled-template table.

    Two places at once, deliberately: the calling thread's own tally, which is
    what `cache_stats()` sums for this engine, and the process-wide metric
    registry, which is what a scrape reads. Neither is an attribute on the
    table itself, which is the point — a table that writes to itself on every
    read is a table every thread queues behind.
    """
    if hit:
        state.lru_hits += 1
        _template_cache_hits_total.inc(1)
    else:
        state.lru_misses += 1
        _template_cache_misses_total.inc(1)


def _invalidate_all_named_views() -> None:
    """Drop every thread's warm view of every template rendered by name.

    For the operations that empty the shared compiled-template table rather
    than change one engine's configuration. Whoever cleared that table did it
    to make the next render compile again, and a thread holding its own handle
    would quietly not.
    """
    with _thread_states_lock:
        for _owner, state in _thread_states:
            state.named.clear()


def _reclaim_thread_states(key: int) -> None:
    """Reset every thread's state left under `key` by a collected engine.

    Called as an engine is constructed, with its own id: an id is reused once
    its object is collected, and the thread states the dead engine left under
    it -- warm handles to templates it compiled from ANOTHER directory, its
    globals, its counters -- would otherwise be the new engine's. Pushed here,
    at construction, for the same reason `_invalidate_thread_states` pushes:
    the render path then reads nothing to know its view is current. No thread
    renders through the dead engine (it is gone) or the new one (it is not
    built yet), so the reset races nothing.
    """
    with _thread_states_lock:
        for owner, state in _thread_states:
            if owner == key:
                state.handles.clear()
                state.string_keys.clear()
                state.named.clear()
                state.snapshot = _NO_CONFIG_APPLIED
                state.globals = None
                state.hits = 0
                state.lru_hits = 0
                state.lru_misses = 0


def _invalidate_thread_states(engine) -> None:
    """Tell every thread its cached view of this engine is stale.

    Invalidation is PUSHED here rather than polled on the render path, and that
    is the whole point: a thread that had to check whether its view was current
    would have to read something off the shared engine on every render, and one
    shared read per operation is enough to cut aggregate throughput to 0.12x on
    eight threads. Pushing moves that cost onto configuration changes, which
    happen a handful of times in a process's life.

    Clearing the snapshot is what forces the next render on that thread down
    the slow path, where it re-reads configuration and globals and repopulates.
    A thread rendering concurrently with a configuration change may complete one
    more render against the previous configuration; changing engine
    configuration while other threads render was never ordered against those
    renders anyway.
    """
    key = id(engine)
    with _thread_states_lock:
        for owner, state in _thread_states:
            if owner == key:
                state.snapshot = _NO_CONFIG_APPLIED
                state.globals = None
                # A named view holds a resolved path and the reload decision
                # that was in force when it was built, so a change to
                # `template_dir` or to `auto_reload` has to reach it too.
                state.named.clear()


# SHARED STATE: module-level functions are objects too, and every call from
# every thread loads one and touches its reference count. They live for the
# process, so deferred reference counting costs nothing and removes them from
# the contended set. Everything named here is on the per-render path.
# The slot table and its accessor are here too: both are module globals read
# on EVERY render to reach this thread's state — the objects themselves are
# shared even though everything inside a slot is not, so loading either was a
# shared reference-count touch per render.
#
# `_os_stat` is here for the same reason and is the reason it is BOUND at
# module level at all: under `auto_reload` a named render asks the filesystem
# whether its template changed, and reaching that function through `os.stat`
# would read the `os` module's dictionary — a shared dict, read by every
# render — to find it.
_os_stat = os.stat

# The metric objects are here too, and they are the ones easiest to forget:
# each is a module-level instance shared by every thread, and `counter.inc(1)`
# loads it and touches its reference count before it does anything cheap. They
# are reached only from inside an `_tel_is_enabled()` branch, so a process with
# telemetry off never sees them — but an observed production process is exactly
# the one that can least afford to have its render path serialised, and turning
# telemetry on must not be what does it.
for _hot in (
    _template_render,
    _template_compile,
    _template_alias,
    _pin_object,
    _thread_state,
    _slot,
    _os_stat,
    _template_renders_total,
    _template_render_duration_seconds,
    _template_cache_hits_total,
    _template_cache_misses_total,
):
    _pin_object(_hot)
del _hot


def _thread_handle(owner):
    """This thread's handle for a compiled template, created on first use.

    One native thread-slot read to reach the table, then
    traffic on a dict this thread owns. No `threading.local` anywhere on this
    path — its read takes a process-wide mutex on the free-threaded build.
    """
    table = _slot().handles
    key = id(owner)
    handle = table.get(key)
    if handle is None:
        handle = _template_alias(owner)
        table[key] = handle
    return handle


class Namespace(dict):
    """Jinja2-compatible namespace — mutable object for cross-scope state in templates.

    Usage in templates:
        {% set ns = namespace(counter=0, items=[]) %}
        {% for x in data %}
            {% set ns.counter = ns.counter + 1 %}
        {% endfor %}
        Total: {{ ns.counter }}

    Backed by a dict rather than instance attributes, because a namespace field
    is written on nearly every iteration of the loops that use one. An ordinary
    attribute write goes through the attribute protocol — a slot-wrapper call
    into `PyObject_GenericSetAttr`, which takes the object's lock — and at eight
    threads that was 17,226 samples of a profile, the single largest remaining
    contention point in the renderer. A dict store has none of that, and the
    renderer already reads dict keys for `ns.field` on the same path it reads
    attributes.

    Attribute syntax is preserved in Python so `ns.counter` works for callers
    outside a template, and `repr` is unchanged.
    """

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value) -> None:
        self[name] = value

    def __delattr__(self, name: str) -> None:
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __repr__(self) -> str:
        items = ", ".join(f"{k}={v!r}" for k, v in self.items())
        return f"Namespace({items})"


# Characters permitted inside a CSP nonce attribute value. A CSP nonce is a
# base64 (standard or url-safe) token, so this covers every legal byte. Any
# other byte is dropped so a hostile value can never break out of the
# `nonce="..."` attribute (no quote, angle-bracket, or whitespace injection).
_CSP_NONCE_SAFE: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=-_"
)


def csp_nonce_attr(nonce: str | None = None) -> str:
    """Render a ` nonce="..."` attribute fragment for a CSP-nonce-protected page.

    Returns a SPACE-prefixed `nonce="<value>"` string when ``nonce`` is a
    non-empty value, or an empty string when it is absent/empty. The leading
    space lets templates write ``<script{{ csp_nonce_attr(csp_nonce)|safe }}>``
    so the output is byte-identical to ``<script>`` when no nonce is supplied —
    existing pages render unchanged unless a ``csp_nonce`` is wired in.

    Designed to be registered as a template global (see
    ``TemplateEngine.__post_init__``) and invoked from explicit inline
    ``<script>``/``<style>`` blocks under a nonce-based Content-Security-Policy.

    The value is sanitized to the CSP nonce character set, so a hostile nonce
    can never inject extra attributes or escape the quoted value.
    """
    if not nonce:
        return ""
    cleaned = "".join(c for c in str(nonce) if c in _CSP_NONCE_SAFE)
    if not cleaned:
        return ""
    return f' nonce="{cleaned}"'


def _ignored_rejection(message: str = "") -> str:
    """`raise_exception` under `TemplateEngine(ignore_template_rejections=True)`.

    Returns the empty string instead of raising, so the guard renders as
    nothing and the template continues. The message is deliberately discarded
    rather than emitted: a template writes `{{ raise_exception('...') }}`
    expecting the render to END there, so printing the text would put an error
    message into the middle of otherwise ordinary output.
    """
    return ""


def _fnv1a_64(data: bytes) -> int:
    """FNV-1a 64-bit hash — matches Zig's std.hash.Fnv1a_64."""
    h = 0xCBF29CE484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


@dataclass(slots=True)
class _BytecodeMeta:
    """Merkle tree metadata for a cached bytecode file.

    Tracks the content hash of the main template AND every transitive
    dependency (includes, extends, imports). The merkle_hash is a single
    combined hash that changes when ANY file in the dependency tree changes.

    Stored as a JSON sidecar file (.hztc.meta) alongside each .hztc.
    """

    main_hash: int  # FNV-1a of main template source
    dep_hashes: dict[str, int]  # {relative_path: fnv1a(source)} for all transitive deps
    merkle_hash: int  # Combined hash used for .hztc validation

    @staticmethod
    def compute_merkle(main_source: bytes, dep_sources: dict[str, bytes]) -> int:
        """Compute Merkle hash from main source + sorted dependency sources.

        Deterministic: deps sorted by path, each contributes path:hash to the chain.
        Any change in any dependency changes the merkle hash.
        """
        h = _fnv1a_64(main_source)
        for path in sorted(dep_sources):
            # Mix in dependency path and content hash
            path_bytes = path.encode("utf-8")
            dep_hash = _fnv1a_64(dep_sources[path])
            # Chain: h = fnv1a(h || path || dep_hash)
            chain = (
                h.to_bytes(8, "little") + path_bytes + dep_hash.to_bytes(8, "little")
            )
            h = _fnv1a_64(chain)
        return h

    @staticmethod
    def build(main_source: bytes, dep_sources: dict[str, bytes]) -> _BytecodeMeta:
        """Build metadata from main source and collected dependency sources."""
        main_hash = _fnv1a_64(main_source)
        dep_hashes = {path: _fnv1a_64(src) for path, src in dep_sources.items()}
        merkle_hash = _BytecodeMeta.compute_merkle(main_source, dep_sources)
        return _BytecodeMeta(
            main_hash=main_hash,
            dep_hashes=dep_hashes,
            merkle_hash=merkle_hash,
        )

    def to_json(self) -> str:
        """Serialize to JSON for .hztc.meta sidecar file.

        Hashes stored as hex strings — JSON numbers are IEEE 754 doubles
        with only 53 bits of mantissa, so 64-bit FNV-1a hashes would lose
        precision on round-trip if stored as integers.
        """
        # int-format: written once per template compile, into its cache sidecar
        return fast_json_dumps(
            {
                "main_hash": format(self.main_hash, "x"),
                "dep_hashes": {k: format(v, "x") for k, v in self.dep_hashes.items()},
                "merkle_hash": format(self.merkle_hash, "x"),
            }
        ).decode()

    @staticmethod
    def from_json(data: str) -> _BytecodeMeta | None:
        """Deserialize from JSON. Returns None on any parse error."""
        try:
            obj = fast_json_loads(data)
            main = obj["main_hash"]
            merkle = obj["merkle_hash"]
            deps = obj["dep_hashes"]
            return _BytecodeMeta(
                main_hash=int(main, 16) if isinstance(main, str) else main,
                dep_hashes={
                    str(k): int(v, 16) if isinstance(v, str) else int(v)
                    for k, v in deps.items()
                },
                merkle_hash=int(merkle, 16) if isinstance(merkle, str) else merkle,
            )
        except KeyError, TypeError, ValueError, RuntimeError:
            return None

    def validate_deps(self, load_source: Callable[[str], bytes | None]) -> bool:
        """Check if all dependencies still match their recorded hashes.

        load_source(dep_path) should return the current bytes of the dependency,
        or None if the file no longer exists.
        """
        for dep_path, recorded_hash in self.dep_hashes.items():
            current_source = load_source(dep_path)
            if current_source is None:
                return False  # Dependency removed
            if _fnv1a_64(current_source) != recorded_hash:
                return False  # Dependency changed
        return True


@dataclass(slots=True)
class CacheStats:
    """Immutable snapshot of template cache statistics.

    Returned by TemplateEngine.cache_stats(). All counters are cumulative
    since engine creation (or last reset_cache_stats() call).
    """

    lru_hits: int
    lru_misses: int
    disk_hits: int
    disk_misses: int
    compiles: int
    evictions: int
    lru_entries: int
    lru_bytes: int
    lru_max_bytes: int

    @property
    def lru_hit_rate(self) -> float:
        """LRU cache hit rate as a fraction [0.0, 1.0]. Returns 0.0 if no lookups."""
        total = self.lru_hits + self.lru_misses
        return self.lru_hits / total if total > 0 else 0.0

    @property
    def disk_hit_rate(self) -> float:
        """Disk bytecode cache hit rate as a fraction [0.0, 1.0]. Returns 0.0 if no lookups."""
        total = self.disk_hits + self.disk_misses
        return self.disk_hits / total if total > 0 else 0.0

    @property
    def total_lookups(self) -> int:
        """Total template lookups (LRU hits + LRU misses)."""
        return self.lru_hits + self.lru_misses


#: How many template paths the loader remembers resolving.
_RESOLVED_PATH_CACHE_MAX = 1024

#: How many template-string sources an engine remembers the compiled-cache
#: key of (``_string_cache_key``).
_STRING_KEY_CACHE_MAX = 1024


@dataclass(slots=True)
class _LRUCache:
    """Thread-safe LRU cache for compiled templates. Bounded by total memory usage.

    Evicts least-recently-used entries when total cached source bytes exceed
    max_bytes. Each entry tracks the size of the template source that was
    compiled — this is a proxy for the compiled node tree size (which lives
    in Zig heap and isn't directly measurable from Python, but scales linearly
    with source size).

    Counts evictions, which happen under the write lock it already holds. Hits
    and misses are counted by the CALLER, on its own thread's render state:
    a lookup is a read, and a table that writes to itself on every read is a
    table every thread queues behind.
    """

    max_bytes: int = 256 * 1024 * 1024
    # LRU by store, never by read: a put (compile or refresh) makes a key the
    # newest, a get reorders nothing. Written under _lock, the one writer;
    # read with no lock (an OrderedDict read beside a locked writer is safe on
    # the free-threaded build — scripts/probe_shared_ordereddict.py).
    _data: BoundedMap[str, CapsuleType] = field(init=False, repr=False)
    _mtimes: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self._data = BoundedMap(max_bytes=self.max_bytes, eviction=Eviction.LRU)

    def get(self, key: str) -> CapsuleType | None:
        """Look up a compiled template. A read, and nothing else.

        This used to acquire `self._lock`, call `move_to_end` and bump a
        counter — one mutex plus two writes to shared state per lookup. That
        serialised rendering process-wide: with 8 threads the engine path
        reached 0.67x the throughput of a single thread, against 4.59x for the
        same renders going straight to the native call. The lock and the
        reordering went first; the counter went last, and it was the one left
        writing to an object every thread reads.

        A map read is thread-safe on its own and needs no lock. What is
        given up is read-recency: entries are ordered by when they were
        compiled or refreshed, not by when they were last rendered, so
        eviction under memory pressure is closer to FIFO than to true LRU.
        That is a good trade here because templates are compiled once and then
        read for the life of the process — read-recency separates entries that
        are all equally live, while the lock it costs is paid on every lookup.

        Whoever calls this counts the outcome on its own thread's render state
        and in the process-wide metric registry. Both are cheaper than an
        attribute write here, and the per-thread tally is also EXACT, where a
        shared `+= 1` from several threads at once was not.
        """
        return self._data.get(key)

    def get_with_mtime(self, key: str) -> tuple[CapsuleType | None, float | None]:
        """The cached template AND the modification time it was compiled from.

        One lock, so the two cannot disagree. Read separately they can, and the
        way they disagree is the worst one available: a thread that took the
        entry before a concurrent recompile and the modification time after it
        compares the new file's time against the new table's time, finds them
        equal, and serves the template it took — the old one. Auto-reload then
        reports success and renders the previous version of the page, on that
        thread only, until something else invalidates it.

        Only the auto-reload path needs the pair, and only once a thread's own
        view has already told it that something changed, so this lock is on a
        cold path.
        """
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return (None, None)
            return (entry, self._mtimes.get(key))

    def put(
        self,
        key: str,
        value: CapsuleType,
        source_size: int = 0,
        mtime: float | None = None,
    ) -> None:
        """Store a compiled template, evicting the least recently stored
        until the byte budget holds it. A template whose source alone is
        larger than the whole budget is not kept: it would evict every other
        template to hold one."""
        with self._lock:
            stored = self._data.put(key, value, source_size)
            if stored and mtime is not None:
                self._mtimes[key] = mtime
            else:
                self._mtimes.pop(key, None)
            # The map dropped what the budget could not hold; their times go
            # with them. Only a store that evicted leaves more times than
            # templates, so the sweep runs only then.
            if len(self._mtimes) > len(self._data):
                for gone in [k for k in self._mtimes if k not in self._data]:
                    del self._mtimes[gone]

    def get_mtime(self, key: str) -> float | None:
        with self._lock:
            return self._mtimes.get(key)

    def values(self) -> list[CapsuleType]:
        with self._lock:
            return list(self._data.values())

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._data.total_bytes

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._data)

    @property
    def evictions(self) -> int:
        with self._lock:
            return self._data.evictions

    def reset_counters(self) -> None:
        """Reset the eviction counter to zero.

        The only counter this table still keeps. Hits and misses belong to the
        threads that did the looking up, and `TemplateEngine.reset_cache_stats`
        resets those where they live.
        """
        with self._lock:
            self._data.reset_evictions()

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._data

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def clear(self):
        # Threads hold their own warm views of compiled templates, so emptying
        # the shared table has to reach them as well — otherwise a caller that
        # cleared the cache to force a recompile would go on being served the
        # template that was compiled before, from whichever threads had already
        # rendered it. Pushed here rather than checked per render: the check
        # would be a shared read on the path the views exist to keep clean.
        _invalidate_all_named_views()
        with self._lock:
            self._data.clear()
            self._mtimes.clear()


def _render_named(
    engine: TemplateEngine, template_name: str, context: dict | frozendict | None
) -> bytes:
    """The named render behind ``render`` and ``render_utf8``: UTF-8 bytes.

    A module function rather than a method the two call through ``self``: the
    warm path reads nothing off the shared engine, and reaching a method on it
    would be one read.

    The fast path is INLINE and reads nothing off the engine. Every one of
    the reads it used to make — `self._globals` twice, `self._config_snapshot`
    through `_apply_render_config`, `self.auto_reload`, `self._compiled_cache`,
    and the two bound methods built to get there — was a reference-count
    touch on an object every worker thread shares, and the compiled-cache
    read additionally incremented a counter ON that shared object. One such
    touch per operation measures 0.12x aggregate throughput at eight
    threads; this path had six and a shared write, and measured 77% of this
    machine's control at twenty-four threads where the same template
    through `render_string` measured 117%.

    So a thread keeps its own view — its private handle for the compiled
    template, its own copy of the globals, and the auto-reload decision
    that was in force when it built them — and a warm render touches
    nothing else. Staleness is PUSHED: `add_global`, a configuration write
    and another engine taking the thread's native settings all tear these
    views down, so reaching the fast path is itself the proof that the view
    is current. Under `auto_reload` the one thing that cannot be pushed —
    somebody editing the file — is answered by the thread's own `stat`,
    which is a syscall on a path it owns rather than a lock on a table
    everyone shares.
    """
    slot = _slot()
    state = _thread_state(slot, engine)
    warm = state.named.get(template_name)
    globals_dict = state.globals
    if warm is not None and globals_dict is not None:
        mtime = warm.mtime
        if mtime < 0.0:
            fresh = True
        else:
            try:
                fresh = _os_stat(warm.path).st_mtime == mtime
            except OSError:
                # The file is gone. `_get_compiled` keeps serving what it
                # compiled in exactly this case, and so does this.
                fresh = True
        if fresh:
            # A COPY of the globals, then the caller's context over it —
            # the shape `render()` has always had, and it matters: the
            # renderer writes a top-level `{% set %}` into the dictionary it
            # is given, and that must land in a throwaway rather than in
            # the caller's context or in the engine's globals. The copy is
            # of a dictionary this thread owns whose values are pinned, so
            # it allocates but touches no shared count.
            ctx = dict(globals_dict)
            if context:
                ctx.update(context)
            state.hits += 1
            if _tel_is_enabled():
                # Inside the branch that is already being taken, so a
                # process with telemetry off — the production default —
                # pays nothing at all for the scrape counter.
                _template_cache_hits_total.inc(1)
                start_ns = _time.monotonic_ns()
                try:
                    result = _template_render(warm.handle, ctx, globals_dict)
                finally:
                    _template_renders_total.inc(1)
                    _template_render_duration_seconds.observe(
                        (_time.monotonic_ns() - start_ns) / 1e9
                    )
            else:
                result = _template_render(warm.handle, ctx, globals_dict)
            return result if isinstance(result, bytes) else result.encode("utf-8")

    # The first render of a template on this thread (or after a change)
    # builds the thread's view and answers text; it is encoded once here.
    # Native telemetry — fast-path branch is inside the metric methods
    # so when telemetry is disabled this is two LOAD_GLOBAL + branch
    # pairs (~50 ns total). When enabled, two FFI calls.
    if _tel_is_enabled():
        start_ns = _time.monotonic_ns()
        try:
            return engine._render_named_cold(
                slot, state, template_name, context
            ).encode("utf-8")
        finally:
            _template_renders_total.inc(1)
            _template_render_duration_seconds.observe(
                (_time.monotonic_ns() - start_ns) / 1e9
            )
    return engine._render_named_cold(slot, state, template_name, context).encode(
        "utf-8"
    )


@dataclass(slots=True)
class TemplateEngine:
    """Template engine with native Zig compilation.

    Compiled templates are cached in a thread-safe LRU. The compile step
    (lexer → parser → node tree) happens once per template. The render step
    (walk nodes, resolve variables, write buffer) happens on every call with
    fresh context — no recompilation needed.
    """

    template_dir: str = "templates"
    auto_reload: bool = True
    autoescape: bool = True
    undefined: str = "silent"  # "silent" | "strict" | "debug"
    sandboxed: bool = False  # restrict access to __class__, __globals__, etc.
    # Render a template PAST its own `raise_exception(...)` guards.
    #
    # A chat template rejects input it was not written for — a system message
    # where none is allowed, roles out of order — by calling `raise_exception`,
    # and the render stops there. That is the correct default and what the
    # reference does.
    #
    # With this set, the call returns an empty string and rendering continues
    # as if the guard were not there. Two uses: seeing what a template WOULD
    # produce for input it refuses, and reaching the code AFTER a guard, which
    # no input can otherwise execute — a whole region of every guarded template
    # is unreachable to any comparison while the guard stands.
    #
    # It does NOT make rendering infallible. Code after a guard usually assumes
    # the invariant the guard was protecting, so it may fail on its own terms a
    # few lines later; that failure is real and is reported normally.
    ignore_template_rejections: bool = False
    # Jinja whitespace-control environment options. Both default OFF: turning
    # them on changes the rendered whitespace of every existing template, so
    # they are opt-in. HuggingFace renders chat templates with BOTH enabled,
    # so byte-matching its output needs TemplateEngine(trim_blocks=True,
    # lstrip_blocks=True).
    trim_blocks: bool = False  # swallow the newline right after a block tag
    lstrip_blocks: bool = False  # strip line-start whitespace before a block tag
    max_string_len: int = 0  # max string length in bytecode cache (0 = default 10MB)
    max_array_count: int = (
        0  # max array/node count in bytecode cache (0 = default 100K)
    )
    max_expr_depth: int = 0  # max expression recursion depth (0 = default 500)
    # A template that includes itself — directly, or through a cycle A -> B -> A
    # — renders as deep as its data and no deeper than this; past it the render
    # is refused by name. 0 = the TEMPLATE_MAX_INCLUDE_DEPTH setting.
    max_include_depth: int = 0
    # Source bytes static include/extends/import tags may bring into one
    # compiled template; past it the compile is refused by name.
    # 0 = the TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES setting.
    max_include_expansion_bytes: int = 0
    block_start_string: str = "{%"
    block_end_string: str = "%}"
    variable_start_string: str = "{{"
    variable_end_string: str = "}}"
    comment_start_string: str = "{#"
    comment_end_string: str = "#}"
    i18n_callback: Callable | None = (
        None  # Translation function for {% trans %}: str -> str
    )
    cache_max_bytes: int = 256 * 1024 * 1024  # 256 MB default
    bytecode_cache: bool = True  # enable disk bytecode caching (.hztc files)
    bytecode_cache_dir: str | None = None  # default: {template_dir}/__pycache__/hztc

    # None means "rebuild on next render" — set by __setattr__ whenever a
    # config field is written.
    _config_snapshot: _ConfigSnapshot | None = field(default=None, repr=False)
    _compiled_cache: _LRUCache = field(default=None, repr=False)
    _bytecode_dir: Path | None = field(default=None, repr=False)
    _loaded_sources: dict[str, str] = field(default_factory=dict, repr=False)
    _custom_filters: dict[str, Callable] = field(default_factory=dict, repr=False)
    # The native filter registry every template this engine compiles is bound
    # to. A registration publishes a new immutable snapshot in it; a render
    # reads the snapshot once when it starts. The registry holds a strong
    # reference to every callable in every snapshot it retains, and lives until
    # this engine and every template bound to it are gone.
    _filter_registry: CapsuleType | None = field(default=None, repr=False)
    _globals: dict[str, object] = field(default_factory=dict, repr=False)
    # What the caller registered as `raise_exception`, kept so that turning
    # `ignore_template_rejections` back off restores their binding rather than
    # leaving the no-op in place.
    _user_raise_exception: object | None = field(default=None, repr=False)
    _disk_hits: int = field(default=0, repr=False)
    _disk_misses: int = field(default=0, repr=False)
    _compiles: int = field(default=0, repr=False)
    # {template_path: (abs_path, mtime)}, the loader's own cache: shared by
    # every compiling thread, FIFO-bounded, reads lock-free, stores locked. It
    # was a builtin dict evicted with next(iter(...)) and no lock, which under
    # concurrent stores raises RuntimeError out of the loader (and so out of a
    # render) and loses the eviction (scripts/probe_shared_ordereddict.py,
    # dict_pop_front).
    _resolved_path_cache: LockedBoundedMap[str, tuple[str, float]] = field(
        default_factory=lambda: LockedBoundedMap(
            _RESOLVED_PATH_CACHE_MAX, eviction=Eviction.FIFO
        ),
        repr=False,
    )
    # Resolved template directory — cached based on the current value of
    # self.template_dir. Path(self.template_dir).resolve() walks every parent
    # directory lstat-ing each component — ~17 syscalls — so calling it per
    # render would be wasteful. We cache the resolved Path along with the source
    # string so reassigning template_dir
    # (which tests do: `engine = TemplateEngine(); engine.template_dir = tmp`)
    # automatically invalidates the cache on next access.
    # See logs/profile_hypernews_report.md for the before/after numbers.
    _resolved_base: Path | None = field(default=None, repr=False)
    _resolved_base_str: str = field(default="", repr=False)
    _resolved_base_source: str = field(default="", repr=False)
    # template_name -> resolved full Path (cached across renders). Bounded and
    # filled only with names that resolve to a template file that exists: a
    # name built from request input (a missing or hostile name) must not grow
    # it -- it was an unbounded dict that stored the path before looking.
    _resolved_template_paths: LockedBoundedMap[str, Path] = field(
        default_factory=lambda: LockedBoundedMap(
            _RESOLVED_PATH_CACHE_MAX, eviction=Eviction.FIFO
        ),
        repr=False,
    )
    # id(source) → (source_ref, compiled-cache key). Avoids MD5-hashing a whole
    # (often large, constant) template string on every render_string() call.
    # The source_ref keeps the string alive so id() can't be recycled onto a
    # different object; identity is re-checked on lookup. Shared by every
    # thread whose render misses its own view, so it is a LockedBoundedMap
    # (FIFO, lock-free reads): bounded for dynamic strings, past the bound the
    # oldest source gives way.
    _string_key_cache: LockedBoundedMap[int, tuple[str, str]] = field(
        default_factory=lambda: LockedBoundedMap(
            _STRING_KEY_CACHE_MAX, eviction=Eviction.FIFO
        ),
        repr=False,
    )

    def __post_init__(self):
        # this engine's id may be a collected engine's: what that one left in
        # the threads' render states is not this engine's (`_thread_state`)
        _reclaim_thread_states(id(self))
        if self._compiled_cache is None:
            self._compiled_cache = _LRUCache(self.cache_max_bytes)
        if self._filter_registry is None:
            self._filter_registry = _template_filter_registry()
        # Globals are read and copied by every render on every thread, so they
        # are taken out of the reference-counted set before the first one.
        self._pin_globals()
        # Prime the resolved-base cache with the initial template_dir
        self._refresh_resolved_base()
        # Set up bytecode cache directory
        if self.bytecode_cache:
            if self.bytecode_cache_dir is not None:
                self._bytecode_dir = Path(self.bytecode_cache_dir)
            else:
                self._bytecode_dir = (
                    self._resolved_base / "__pycache__" / "hztc" / _engine_build_id()
                )
        # Inject namespace() as a default global
        if "namespace" not in self._globals:
            self._globals["namespace"] = Namespace
        # range() is one of Jinja's default globals, not an application helper.
        # Templates use it for index-driven scans -- notably the BACKWARDS scan
        # `range(loop.index0 - 1, -1, -1)` that finds the previous non-tool
        # message. Without it that loop iterated nothing and the surrounding
        # turn-continuation logic silently took the wrong branch.
        if "range" not in self._globals:
            self._globals["range"] = range
        # `dict` is one of Jinja's default globals too, and chat templates use
        # it to build lookup tables from a list of pairs —
        # `dict(ns.id2description_pairs)`. Without it the name was undefined,
        # the table came out empty, and every later read of it was undefined in
        # turn: a template that indexes tools by id rendered no tool
        # descriptions at all.
        if "dict" not in self._globals:
            self._globals["dict"] = dict
        # Inject csp_nonce_attr() as a default global so templates can render a
        # nonce attribute on explicit inline <script>/<style> blocks under a
        # nonce-based Content-Security-Policy. No-op when csp_nonce is absent.
        if "csp_nonce_attr" not in self._globals:
            self._globals["csp_nonce_attr"] = csp_nonce_attr
        # Applied UNCONDITIONALLY, unlike the defaults above: the whole point
        # is to override whatever `raise_exception` the caller installs, and
        # every chat-template harness installs one.
        if self.ignore_template_rejections:
            self._globals["raise_exception"] = _ignored_rejection
        # Set the template loader for Zig engine ({% extends %}, {% import %})
        _template_set_loader(self._load_template_source)

    def _refresh_resolved_base(self) -> Path:
        """Return the resolved template_dir, re-resolving only if it changed.

        Fast path (99%): `self.template_dir` matches the cached source → return
        the cached Path with zero filesystem access. Slow path: re-resolve and
        invalidate the per-template cache.
        """
        current = self.template_dir
        if current == self._resolved_base_source and self._resolved_base is not None:
            return self._resolved_base
        # template_dir changed (or first call) — re-resolve and invalidate caches
        self._resolved_base = Path(current).resolve()
        self._resolved_base_str = str(self._resolved_base)
        self._resolved_base_source = current
        self._resolved_template_paths.clear()
        return self._resolved_base

    def _load_template_source(self, template_path: str) -> str:
        """Load template source from disk. Called by Zig engine for extends/import/include.

        Uses a resolved-path cache to skip Path.resolve() and security validation
        on repeated lookups (e.g. dynamic extends/include that re-resolve every render).
        Cache entries are validated via mtime to detect file changes.

        Tracks loaded sources in _loaded_sources for Merkle hash computation.
        """
        # Fast path: check resolved-path cache (avoids Path.resolve + security check)
        cached_entry = self._resolved_path_cache.get(template_path)
        if cached_entry is not None:
            abs_path_str, cached_mtime = cached_entry
            try:
                current_mtime = Path(abs_path_str).stat().st_mtime
                if current_mtime == cached_mtime:
                    source = Path(abs_path_str).read_text(encoding="utf-8")
                    acc = _slot().compile_acc
                    if acc is not None:
                        acc[template_path] = source
                    return source
            except OSError:
                # File removed — fall through to full resolution.
                # pop(...,None): a concurrent loader that already evicted this
                # key must not raise KeyError back out through the Zig callback.
                self._resolved_path_cache.pop(template_path, None)

        # Full resolution with security validation — use cached base
        # (re-resolved lazily if self.template_dir was reassigned)
        base = self._refresh_resolved_base()
        full_path = (base / template_path).resolve()
        # SECURITY: Prevent path traversal via ../
        if (
            not str(full_path).startswith(self._resolved_base_str + "/")
            and full_path != base
        ):
            raise FileNotFoundError(
                f"Template path escapes template directory: {template_path}"
            )
        try:
            stat_result = full_path.stat()
        except OSError:
            raise FileNotFoundError(f"Template not found: {template_path}")
        source = full_path.read_text(encoding="utf-8")
        # Cache the resolved path + mtime for future lookups (the map holds
        # itself to _RESOLVED_PATH_CACHE_MAX).
        self._resolved_path_cache.put(
            template_path, (str(full_path), stat_result.st_mtime)
        )
        # Track for Merkle dependency hash (into the current compile's accumulator)
        acc = _slot().compile_acc
        if acc is not None:
            acc[template_path] = source
        return source

    def render(
        self, template_name: str, context: dict | frozendict | None = None
    ) -> str:
        """Render a template with the given context via native Zig engine.

        The text of :meth:`render_utf8`. A caller that sends the result as a
        response body wants the bytes, and takes them from there. The render
        itself is :func:`_render_named`.
        """
        return _render_named(self, template_name, context).decode("utf-8")

    def render_utf8(
        self, template_name: str, context: dict | frozendict | None = None
    ) -> bytes:
        """Render a template to its UTF-8 bytes — what a response body is.

        The native renderer writes UTF-8 and hands it back as bytes. Decoding
        that to a ``str`` for a caller that encodes it straight back was two
        passes over every page — and the encode walks a UCS-2 string whenever
        the page holds one character past U+00FF, 3 % of HyperNews ``/``'s
        samples. ``HyperApp.render`` takes the bytes from here. The render
        itself is :func:`_render_named`.
        """
        return _render_named(self, template_name, context)

    def render_string(
        self, source: str, context: dict | frozendict | None = None
    ) -> str:
        """Render a template from a source string via native Zig engine.

        The context may be a dict or a frozendict; either is only read, and a
        top-level ``{% set %}`` lands in a scope of the render's own.

        Globals are NOT merged into the context here. They are passed to the
        renderer as a second dictionary and consulted only for root names the
        context does not define.

        SHARED STATE, removed: the merge was `dict(self._globals)` on every
        render — a dictionary allocation plus a reference-count touch for every
        value in it, all objects shared by every thread. Measured on its own it
        held aggregate throughput to 0.66x on 4 threads. Pinning the dict and
        its values helped only partly, because values that are not GC-tracked
        cannot be deferred; not copying them at all is what actually fixes it.
        """
        ctx = context if context is not None else {}
        # The fast path is INLINE rather than delegated. `self._render_string_native`
        # is an attribute lookup on the shared engine, and every such lookup
        # builds a bound method and touches a reference count that every core
        # is writing to — measured at 0.20x aggregate throughput on 8 threads
        # for the lookup alone, whatever the method then does. On a miss the
        # delegation still happens, once per thread per template.
        state = _thread_state(_slot(), self)
        entry = state.string_keys.get(id(source))
        if entry is not None and entry[0] is source:
            handle = state.handles.get(entry[1])
            globals_dict = state.globals
            if handle is not None and globals_dict is not None:
                # NOTHING SHARED past this point, AND nothing asked about the
                # thread's native render configuration: the handle is private
                # to this thread, the globals and the source-key memo are held
                # on this thread's own state, and staleness is pushed in rather
                # than checked here. A single read off the shared engine would
                # undo most of what this path is for, and even the two
                # thread-owned attribute loads it would take to ask "does this
                # thread still hold MY engine's settings" measured 17% of a
                # small render. So the answer is arranged instead: `state` is
                # torn down by `_push_config` the moment another engine takes
                # the thread's settings, so reaching this line at all is the
                # proof that this engine still owns them.
                state.hits += 1
                # Counted HERE as well as on the slow path below. This branch
                # is taken by every render after a thread's first of a given
                # source — which is to say, by essentially all of them — so
                # leaving it out made `hyperdjango_template_renders_total`
                # report first-render-per-thread-per-template and call it
                # throughput. One `_tel_is_enabled()` branch is the whole cost
                # when telemetry is off, which is the production default.
                if _tel_is_enabled():
                    _template_cache_hits_total.inc(1)
                    start_ns = _time.monotonic_ns()
                    try:
                        result = _template_render(handle, ctx, globals_dict)
                    finally:
                        _template_renders_total.inc(1)
                        _template_render_duration_seconds.observe(
                            (_time.monotonic_ns() - start_ns) / 1e9
                        )
                else:
                    result = _template_render(handle, ctx, globals_dict)
                return result.decode("utf-8") if isinstance(result, bytes) else result

        if _tel_is_enabled():
            start_ns = _time.monotonic_ns()
            try:
                return self._render_string_native(source, ctx)
            finally:
                _template_renders_total.inc(1)
                _template_render_duration_seconds.observe(
                    (_time.monotonic_ns() - start_ns) / 1e9
                )
        return self._render_string_native(source, ctx)

    def thread_renderer(self, source: str) -> Callable[[dict], str]:
        """A renderer for one source, owned by the calling thread.

        `render_string` has a floor it cannot get under: reaching this thread's
        state needs a `threading.local`, and that does not scale. Measured
        aggregate throughput relative to one thread:

            threading.local attribute read   1.25x (2t)  1.04x (4t)  0.78x (8t)
            thread-owned dict lookup         1.99x       3.24x       4.47x

        Reads off a `threading.local` get SLOWER as threads are added, so any
        API that has to find per-thread state on each call pays for it. The way
        out is not to look it up: this returns a closure holding the handle,
        the globals and the applied configuration directly, so calling it
        touches nothing shared and nothing thread-local.

        Call it once per thread — from a worker's setup, not per request — and
        keep the result for as long as the template and engine configuration
        live. It is bound to BOTH: change either and take a new one.

            render = engine.thread_renderer(SOURCE)   # once per worker thread
            body = render({"user": user})             # per request

        `render_string` remains correct and is the right choice everywhere
        else; this exists for hot loops that render the same template
        repeatedly on a long-lived thread.

        The renderer belongs to the thread that asked for it — its compiled
        template handle is that thread's private alias and its slot is that
        thread's slot — so call it from there. Handing it to another thread
        renders through a handle every caller shares, which is the cost this
        API exists to avoid, and asks the wrong thread's slot what
        configuration is installed.
        """
        slot = _slot()
        self._apply_render_config(slot)
        key = self._string_cache_key(source)
        cached = self._compiled_cache.get(key)
        _count_lookup(_thread_state(slot, self), cached is not None)
        if cached is None:
            cached = _template_compile(source, "<string>")
            self._wire_filters(cached)
            self._pin_shared(cached)
            self._compiled_cache.put(
                key, cached, source_size=len(source.encode("utf-8"))
            )
        # Everything the returned closure needs, resolved now and held as
        # locals: the handle is private to this thread, and the globals dict is
        # pinned, so a call reads no shared reference count.
        handle = _thread_handle(cached)
        globals_dict = self._globals
        render = _template_render
        # Nothing is asked on the call: the configuration was installed for
        # this thread above and the renderer is bound to it. A thread that
        # renders through several engines uses `render_string`, which is the
        # API that carries that check; this one exists to pay for none of it.

        def render_thread_local(context: dict) -> str:
            result = render(handle, context, globals_dict)
            return result.decode("utf-8") if isinstance(result, bytes) else result

        return render_thread_local

    def add_global(self, name: str, value):
        """Add a global variable available in all templates."""
        # `ignore_template_rejections` is a property of the ENGINE, so it wins
        # over a later registration. Without this the setting would be undone
        # by the next `add_global("raise_exception", ...)`, silently and in the
        # direction that stops rendering — the failure nobody would look for.
        if name == "raise_exception":
            object.__setattr__(
                self, "_user_raise_exception", value
            )  # dynamic-attr: bypasses this class's own __setattr__ so a config write does not re-enter interception
            if self.ignore_template_rejections:
                value = _ignored_rejection
        # COW swap: build a fresh dict and atomically rebind, so a concurrent
        # render() reading dict(self._globals) always sees a complete, immutable
        # snapshot (never a dict mutated mid-iteration).
        self._globals = {**self._globals, name: value}
        self._pin_globals()
        # Threads hold the previous globals dict on their own state; push the
        # change to them rather than making every render check for it.
        _invalidate_thread_states(self)

    def _pin_globals(self) -> None:
        """Stop reference counting the globals dict and everything in it.

        SHARED STATE: every render copies this dict, so without this each
        render increments the reference count of the dict and of every value —
        all on objects shared by every thread. Measured, even ONE shared
        reference-count touch per operation cuts aggregate throughput to 0.12x
        on 8 threads, and eight touches is barely worse (0.10x). The count
        hardly matters; what matters is getting to zero.

        Globals live as long as the engine, which is what makes this safe: the
        trade for deferred reference counting is that destruction waits for a
        garbage collection cycle.
        """
        globals_dict = self._globals
        _pin_object(globals_dict)
        for value in globals_dict.values():
            _pin_object(value)

    def add_filter(self, name: str, func):
        """Add a custom template filter.

        Publishes a new snapshot of the engine's native filter registry, which
        every template this engine compiled — cached or not yet compiled — is
        bound to. A render already running keeps the snapshot it started with;
        the next render sees this filter. No compiled template is touched.
        """
        _template_register_filter(self._filter_registry, name, func)
        # Introspection only — the native registry is what renders read. COW
        # swap so a reader iterating it never sees it change size.
        self._custom_filters = {**self._custom_filters, name: func}

    def clear_bytecode_cache(self) -> int:
        """Remove all .hztc and .hztc.meta bytecode cache files from disk.

        Returns the number of .hztc files removed.
        """
        if self._bytecode_dir is None or not self._bytecode_dir.exists():
            return 0
        count = 0
        for hztc_file in self._bytecode_dir.rglob("*.hztc"):
            hztc_file.unlink()
            count += 1
        for meta_file in self._bytecode_dir.rglob("*.hztc.meta"):
            meta_file.unlink()
        return count

    def cache_stats(self) -> CacheStats:
        """Return a snapshot of template cache statistics.

        All counters are cumulative since engine creation or last reset_cache_stats().

        `lru_hits` includes renders served from per-thread caches, which never
        reach the shared LRU. Counting them there would put a shared write on
        every render — the exact cost the per-thread caches exist to remove —
        so they are tallied per thread and summed here instead. The lookups
        that DO reach the shared table are tallied the same way, for the same
        reason: the table itself keeps no hit or miss count, and building the
        total is work this method does rather than work a render does.
        """
        tally = _thread_tallies(self)
        return CacheStats(
            lru_hits=tally.thread_hits + tally.lru_hits,
            lru_misses=tally.lru_misses,
            disk_hits=self._disk_hits,
            disk_misses=self._disk_misses,
            compiles=self._compiles,
            evictions=self._compiled_cache.evictions,
            lru_entries=self._compiled_cache.count,
            lru_bytes=self._compiled_cache.total_bytes,
            lru_max_bytes=self._compiled_cache.max_bytes,
        )

    def reset_cache_stats(self) -> None:
        """Reset all cache counters to zero. Does NOT clear cached templates."""
        self._compiled_cache.reset_counters()
        self._disk_hits = 0
        self._disk_misses = 0
        self._compiles = 0
        key = id(self)
        with _thread_states_lock:
            for k, state in _thread_states:
                if k == key:
                    state.hits = 0
                    state.lru_hits = 0
                    state.lru_misses = 0

    async def render_async(
        self, template_name: str, context: dict | frozendict | None = None
    ) -> str:
        """Render a template asynchronously. Uses native Zig engine (sync under the hood)."""
        return self.render(template_name, context)

    _UNDEFINED_MODES = {"silent": 0, "strict": 1, "debug": 2}

    def _apply_render_config(self, slot: _ThreadSlot) -> None:
        """Give this thread's native state THIS engine's render configuration.

        These values are per-engine invariants that almost never change between
        renders, so applying them with ~8 native FFI setter calls on every
        render would be wasteful. The Zig state is thread-local and there is one
        set of it per thread — not one per engine — so the slot records which
        snapshot is currently installed and the setters are skipped only when
        the installed one is already this engine's. A different engine, or a
        changed configuration, is a different snapshot object and re-applies.
        """
        # ONE attribute read on the shared engine, not seventeen.
        #
        # This used to read every config field to rebuild a signature tuple and
        # compare it. Each of those reads increments the reference count of a
        # value on an object every thread shares, and shared reference counts
        # are the single most expensive thing on a concurrent path — eleven
        # such reads per operation measured 4.94M ops/sec on one thread and
        # 304K on eight, a 16x collapse, where every other primitive scales
        # about 4.2x.
        #
        # The snapshot is built once, invalidated by __setattr__ when a config
        # field is written, and pinned so that reading it does not touch a
        # reference count either. Config stays freely mutable; what changed is
        # that detecting a change costs nothing per render.
        snapshot = self._config_snapshot
        if snapshot is None:
            snapshot = self._build_config_snapshot()
        if slot.config_snapshot is not snapshot:
            _push_config(slot, snapshot)

    def _build_config_snapshot(self) -> _ConfigSnapshot:
        """Freeze the render configuration into one pinned object.

        `loader` is captured here rather than read per render because
        `self._load_template_source` builds a NEW bound method object on every
        access — an allocation and a shared reference count touch, for a value
        that never changes.
        """
        snapshot = _ConfigSnapshot(
            mode_int=self._UNDEFINED_MODES.get(self.undefined, 0),
            sandboxed=bool(self.sandboxed),
            trim_blocks=bool(self.trim_blocks),
            lstrip_blocks=bool(self.lstrip_blocks),
            autoescape=bool(self.autoescape),
            max_string_len=self.max_string_len,
            max_array_count=self.max_array_count,
            max_expr_depth=self.max_expr_depth,
            max_include_depth=(
                self.max_include_depth or get_setting("TEMPLATE_MAX_INCLUDE_DEPTH")
            ),
            max_include_expansion_bytes=(
                self.max_include_expansion_bytes
                or get_setting("TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES")
            ),
            delims=(
                self.block_start_string,
                self.block_end_string,
                self.variable_start_string,
                self.variable_end_string,
                self.comment_start_string,
                self.comment_end_string,
            ),
            i18n_callback=self.i18n_callback,
            loader=self._load_template_source,
        )
        _pin_object(snapshot)
        # The engine too: the render path reads the snapshot off `self`, and
        # `self` is shared by every thread. Reference counting either of them
        # per render is the cost being removed — measured, ONE shared read per
        # operation is nearly as damaging as eight (0.12x vs 0.10x aggregate
        # throughput at 8 threads), so the budget for a hot path is zero, not
        # "few".
        _pin_object(self)
        object.__setattr__(
            self, "_config_snapshot", snapshot
        )  # dynamic-attr: called from __setattr__ paths; plain assignment would recurse
        return snapshot

    def __setattr__(self, name: str, value) -> None:
        """Invalidate the config snapshot when a config field is written.

        Keeps `engine.autoescape = False` working exactly as before while
        letting the render path skip re-deriving configuration. Writes are rare
        — construction and the occasional runtime tweak — so paying here to
        make every render cheaper is the right side of the trade.
        """
        object.__setattr__(
            self, name, value
        )  # dynamic-attr: this IS __setattr__ — self.name = value recurses infinitely
        if name in _CONFIG_FIELDS:
            object.__setattr__(
                self, "_config_snapshot", None
            )  # dynamic-attr: inside __setattr__; plain assignment recurses
            # Threads cache the applied configuration; push the change rather
            # than making every render look for it.
            _invalidate_thread_states(self)
        elif name == "auto_reload":
            # Not a render-configuration field — it changes nothing Zig holds —
            # but a thread's named view of a template records the reload
            # decision that was in force when it was built, so that a warm
            # render never has to ask the engine. Turning auto-reload ON has to
            # reach those views, or a thread would go on serving a compiled
            # template without ever looking at the file again.
            _invalidate_thread_states(self)
        elif name == "ignore_template_rejections":
            # Rebinding the global IS the setting, so writing the field after
            # construction has to rebind too — a flag that works only when
            # passed to the constructor is a trap. Turning it off restores
            # whatever the caller registered, or unbinds the name if they
            # registered nothing.
            #
            # hasattr, deliberately: this class is `slots=True`, so during the
            # generated `__init__` the `_globals` slot is genuinely unassigned
            # and reading it raises AttributeError. The field is declared
            # before `_globals`, so this hook DOES fire that early. There is no
            # native syntax that asks "has this slot been assigned yet".
            # Construction is handled by `__post_init__`, which runs once every
            # slot is filled.
            if not hasattr(self, "_globals"):
                return
            if value:
                self.add_global("raise_exception", _ignored_rejection)
            elif self._user_raise_exception is not None:
                self.add_global("raise_exception", self._user_raise_exception)
            elif "raise_exception" in self._globals:
                remaining = {
                    k: v for k, v in self._globals.items() if k != "raise_exception"
                }
                object.__setattr__(
                    self, "_globals", remaining
                )  # dynamic-attr: bypasses __setattr__ so swapping globals does not invalidate config
                self._pin_globals()
                _invalidate_thread_states(self)

    # ── Native Zig rendering ──────────────────────────────────────────────

    def _render_named_cold(
        self,
        slot: _ThreadSlot,
        state: _ThreadRenderState,
        template_name: str,
        context: dict | frozendict | None,
    ) -> str:
        """Render by name through the shared cache, and warm this thread's view.

        Runs once per (thread, template) and again whenever something pushes an
        invalidation or the file changes under `auto_reload`, which is where
        every shared read this engine makes now lives.
        """
        self._apply_render_config(slot)
        compiled = self._get_compiled(template_name, state)
        handle = _thread_handle(compiled.capsule)
        globals_dict = dict(self._globals)
        state.globals = globals_dict
        # Recording what was INSTALLED, not what the engine holds: it is what
        # makes `render_string`'s sibling comparison an answer about the thread.
        state.snapshot = slot.config_snapshot

        # The reload decision is read HERE, once, and carried on the view. A
        # named view is only warmed when its freshness can be established
        # without the engine: auto-reload off is a standing answer, and
        # auto-reload on needs the resolved path and the modification time THIS
        # compiled template was built from — which is why the lookup hands both
        # back together rather than being asked a second question afterwards.
        # Missing either leaves this thread cold rather than warm and
        # unverifiable.
        if self.auto_reload:
            template_path = self._resolved_template_paths.get(template_name)
            warm = (
                None
                if template_path is None or compiled.mtime is None
                else _NamedTemplate(handle, str(template_path), compiled.mtime)
            )
        else:
            warm = _NamedTemplate(handle, "", -1.0)
        if warm is not None:
            state.named[template_name] = warm

        ctx = dict(globals_dict)
        if context:
            ctx.update(context)
        result = _template_render(handle, ctx, globals_dict)
        return result.decode("utf-8") if isinstance(result, bytes) else result

    def _string_cache_key(self, source: str) -> str:
        """Compiled-cache key for a template string, memoized by object identity.

        Interned/constant template strings (the common case — module-level
        TEMPLATE_* constants rendered repeatedly) are the same object each call,
        so we return the previously computed key without re-hashing the whole
        source. The stored strong ref prevents id() reuse; identity is verified.
        """
        sid = id(source)
        entry = self._string_key_cache.get(sid)
        if entry is not None and entry[0] is source:
            return entry[1]
        key = f"__string__{md5_hex(source.encode())}"
        self._string_key_cache.put(sid, (source, key))
        return key

    def _render_string_native(self, source: str, context: dict | frozendict) -> str:
        # Fast path: everything comes off this thread's own state, so a warm
        # render touches no shared object at all. The slow path below still
        # goes through the shared cache — it runs once per (thread, template).
        slot = _slot()
        state = _thread_state(slot, self)
        entry = state.string_keys.get(id(source))
        if entry is not None and entry[0] is source:
            handle = state.handles.get(entry[1])
            # `state.snapshot` is this engine's own snapshot only while this
            # engine still owns the thread's native settings: `_push_config`
            # resets it to `_NO_CONFIG_APPLIED` when another engine takes them,
            # and `_invalidate_thread_states` does the same when this engine's
            # configuration changes. That sentinel is what makes the test an
            # answer — with `None` on both sides it used to read "current" for
            # a view that had just been invalidated.
            if handle is not None and state.snapshot is self._config_snapshot:
                state.hits += 1
                if _tel_is_enabled():
                    _template_cache_hits_total.inc(1)
                result = _template_render(handle, context, self._globals)
                return result.decode("utf-8") if isinstance(result, bytes) else result

        self._apply_render_config(slot)
        key = self._string_cache_key(source)
        cached = self._compiled_cache.get(key)
        _count_lookup(state, cached is not None)
        if cached is None:
            cached = _template_compile(source, "<string>")
            # Bind the capsule to the engine's filter registry BEFORE publishing
            # it to the shared cache, so no worker can render it unbound. Both
            # sibling paths in `_get_compiled` bind-then-put the same way.
            self._wire_filters(cached)
            self._pin_shared(cached)
            self._compiled_cache.put(
                key, cached, source_size=len(source.encode("utf-8"))
            )
        # Populate this thread's private view so subsequent renders of the same
        # source skip every shared lookup above.
        handle = _thread_handle(cached)
        # Two bounded maps, each giving up its oldest entry: a source whose
        # key outlived its handle finds no handle and takes this path again.
        state.handles[key] = handle
        state.string_keys[id(source)] = (source, key)
        # Taken from the slot, which `_apply_render_config` above has just made
        # equal to this engine's snapshot: recording what was INSTALLED is what
        # makes the fast-path compare above an answer about the thread.
        state.snapshot = slot.config_snapshot
        # A COPY, not a reference. This line held the shared engine dict, so
        # every thread's "own" state pointed at one object — and a root name
        # the context does not define is looked up there, on every render. On
        # a free-threaded build a shared dict read takes that dict's lock, so
        # eight threads rendering serialised on it: a native profile under 8
        # threads put 26.8% of all samples in `swtch_pri`, reached through
        # `_PyMutex_LockTimed` from `resolveVar`. None of it appears in a
        # single-thread profile, which is why the cost survived every profile
        # taken until one was taken under contention.
        #
        # Copied once per thread per template, not per render, and dropped by
        # `_invalidate_thread_states` when the globals change — the same hook
        # that already invalidates the handle beside it.
        state.globals = dict(self._globals)
        result = _template_render(handle, context, state.globals)
        return result.decode("utf-8") if isinstance(result, bytes) else result

    def _get_compiled(
        self, template_name: str, state: _ThreadRenderState
    ) -> _CompiledTemplate:
        """Get or compile a template from the LRU cache.

        Takes the calling thread's render state because the outcome of the
        lookup is counted there — the shared table keeps no hit or miss count
        of its own, so that reading it stays a read.

        Answers with the compiled template AND the modification time it is
        valid for, so that a caller which memoizes it can say what would make
        the memo stale without asking a second, separately-racing question.

        Three-tier caching: in-memory LRU → disk bytecode (.hztc) → compile from source.
        The compiled Zig node tree (PyCapsule) is cached and reused for every
        render call with different context dicts. Auto-reload checks file mtime
        when enabled (development mode).

        Bytecode cache uses a Merkle hash over the main template AND all transitive
        dependencies (includes, extends, imports). Any change in any file in the
        dependency tree invalidates the cache.

        Hot-path optimization: the resolved template_dir is computed once in
        __post_init__ and the per-template resolved path is cached in
        _resolved_template_paths to skip `Path.resolve()` (and its lstat walk)
        on every render.
        """
        # Check the cache FIRST, before any filesystem work. Under auto-reload
        # the entry and the modification time it was compiled from are taken
        # TOGETHER, under the table's own lock: taken separately, a concurrent
        # recompile between the two reads hands this thread the old template
        # and the new template's timestamp, which agree, and the stale render
        # goes out looking fresh.
        if self.auto_reload:
            cached, cached_mtime = self._compiled_cache.get_with_mtime(template_name)
        else:
            cached = self._compiled_cache.get(template_name)
            cached_mtime = None
        _count_lookup(state, cached is not None)
        if cached is not None and not self.auto_reload:
            return _CompiledTemplate(cached, None)

        # Need the resolved path — check the per-template cache to avoid
        # walking the filesystem on every render. The refresh call is a
        # zero-cost dict comparison when template_dir hasn't changed.
        base = self._refresh_resolved_base()
        template_path = self._resolved_template_paths.get(template_name)
        if template_path is None:
            template_path = (base / template_name).resolve()
            # SECURITY: Prevent path traversal
            tp_str = str(template_path)
            if (
                not tp_str.startswith(self._resolved_base_str + "/")
                and template_path != base
            ):
                raise FileNotFoundError(
                    f"Template path escapes template directory: {template_name}"
                )
            if template_path.is_file():
                self._resolved_template_paths.put(template_name, template_path)

        # Auto-reload: check source mtime against cached mtime
        if cached is not None and self.auto_reload:
            try:
                current_mtime = template_path.stat().st_mtime
                if cached_mtime == current_mtime:
                    return _CompiledTemplate(cached, cached_mtime)
            except OSError:
                return _CompiledTemplate(cached, cached_mtime)

        # LRU miss or stale — read source
        source = template_path.read_text(encoding="utf-8")
        source_bytes = source.encode("utf-8")

        try:
            mtime = template_path.stat().st_mtime
        except OSError:
            mtime = None

        # Tier 2: Try disk bytecode cache with Merkle dependency validation
        if self._bytecode_dir is not None:
            capsule = self._load_bytecode_cache(template_name, source_bytes)
            if capsule is not None:
                self._disk_hits += 1
                self._wire_filters(capsule)
                self._pin_shared(capsule)
                self._compiled_cache.put(
                    template_name, capsule, source_size=len(source_bytes), mtime=mtime
                )
                return _CompiledTemplate(capsule, mtime)
            self._disk_misses += 1

        # Tier 3: Compile from source — track dependencies for Merkle hash in a
        # per-compile local accumulator, so concurrent compiles on this engine
        # can't clobber each other's dependency snapshot. The Zig loader callback
        # writes into `deps` for the duration of THIS compile only.
        deps: dict[str, str] = {}
        self._compiles += 1
        slot = _slot()
        prev_acc = slot.compile_acc
        slot.compile_acc = deps
        try:
            # Compiled under its NAME — the spelling an `{% include %}` of it
            # uses — so a template that includes itself is recognised as the
            # template already being compiled, and compiled once, rather than
            # inlined into itself.
            capsule = _template_compile(source, template_name)
        finally:
            slot.compile_acc = prev_acc
        self._wire_filters(capsule)

        # Build Merkle metadata from main source + tracked dependencies
        dep_sources = {path: src.encode("utf-8") for path, src in deps.items()}
        meta = _BytecodeMeta.build(source_bytes, dep_sources)

        # Write bytecode cache + meta to disk (atomic)
        self._save_bytecode_cache(template_name, capsule, source, meta)

        # Store in LRU
        self._pin_shared(capsule)
        self._compiled_cache.put(
            template_name, capsule, source_size=len(source_bytes), mtime=mtime
        )
        return _CompiledTemplate(capsule, mtime)

    def _wire_filters(self, capsule) -> None:
        """Bind a freshly compiled template to this engine's filter registry.

        Once, before the capsule is published to the shared cache. The binding
        is the template's only filter state: later registrations reach it
        through the registry without touching the template.
        """
        _template_bind_filters(capsule, self._filter_registry)

    def _pin_shared(self, capsule) -> None:
        """Mark a cached template as shared, so threads stop contending on it.

        One compiled template served to every worker thread means every render
        touches the same reference count — one cache line moving between cores
        on each call. It is a per-call cost, so it is invisible on a large
        template and decisive on a small one. Measured across 8 threads,
        aggregate throughput relative to a single thread:

            output bytes   shared   private copy per thread
                       8    0.16x                     4.65x
                     512    0.21x                     4.69x
                    4096    0.34x                     6.24x
                   65536    5.09x                     5.30x

        Pinning removes the contention without giving up the shared template.
        The trade is that destruction moves to the garbage collector, which is
        why only templates entering this cache are pinned: they live as long as
        the engine does. Templates compiled ad hoc stay reference counted and
        are freed the moment they go out of scope.
        """
        _pin_object(capsule)

    def _bytecode_path(self, template_name: str) -> Path | None:
        """Get the .hztc file path for a template, or None if bytecode cache disabled."""
        if self._bytecode_dir is None:
            return None
        return self._bytecode_dir / (template_name + ".hztc")

    def _meta_path(self, template_name: str) -> Path | None:
        """Get the .hztc.meta file path for a template."""
        if self._bytecode_dir is None:
            return None
        return self._bytecode_dir / (template_name + ".hztc.meta")

    def _load_dep_source(self, dep_path: str) -> bytes | None:
        """Load current source bytes for a dependency. Returns None if missing."""
        base = self._refresh_resolved_base()
        full_path = (base / dep_path).resolve()
        try:
            return full_path.read_bytes()
        except OSError:
            return None

    def _load_bytecode_cache(self, template_name: str, main_source: bytes):
        """Try to load a compiled template from disk bytecode cache.

        Validates the Merkle hash: checks that main source AND all dependencies
        still match their recorded hashes. Returns capsule on hit, None on
        miss/stale/corrupt.
        """
        cache_path = self._bytecode_path(template_name)
        meta_path = self._meta_path(template_name)
        if cache_path is None or not cache_path.exists():
            return None
        if meta_path is None or not meta_path.exists():
            return None

        try:
            # Load and validate Merkle metadata
            meta_json = meta_path.read_text(encoding="utf-8")
            meta = _BytecodeMeta.from_json(meta_json)
            if meta is None:
                return None

            # Check main source hash
            if _fnv1a_64(main_source) != meta.main_hash:
                return None

            # Validate all dependency hashes against current disk state
            if not meta.validate_deps(self._load_dep_source):
                return None

            # All deps valid — deserialize bytecode with Merkle hash
            data = cache_path.read_bytes()
            return _template_deserialize(data, meta.merkle_hash)
        # blind-except: bytecode cache load is a pure optimization; a missing, truncated, or hash-mismatched cache falls back to recompiling the template from source.
        except Exception:
            return None

    def _save_bytecode_cache(
        self, template_name: str, capsule, source: str, meta: _BytecodeMeta
    ) -> None:
        """Serialize compiled template + Merkle metadata to disk.

        Writes both .hztc (bytecode) and .hztc.meta (dependency tree) atomically.
        The .hztc is serialized with the Merkle hash so deserialization validates
        the full dependency tree in a single hash check.
        """
        cache_path = self._bytecode_path(template_name)
        meta_path = self._meta_path(template_name)
        if cache_path is None or meta_path is None:
            return
        try:
            # Serialize with Merkle hash (not just main source hash)
            # We pass source but override the hash via a wrapper source that
            # produces the merkle hash. Since _template_serialize uses the source
            # to compute FNV-1a internally, we need to pass the original source
            # and then patch the hash in the header.
            data = _template_serialize(capsule, source)
            if data is None:
                return

            # Patch the source hash in the serialized data with merkle hash.
            # Header layout: magic(4) + version(2) + reserved(2) + hash(8)
            # So hash is at bytes 8..16, little-endian u64.
            patched = bytearray(data)
            patched[8:16] = meta.merkle_hash.to_bytes(8, "little")
            data = bytes(patched)

            # Ensure directory exists
            cache_path.parent.mkdir(parents=True, exist_ok=True)

            # Write .hztc (atomic)
            self._atomic_write(cache_path, data)

            # Write .hztc.meta (atomic)
            self._atomic_write(meta_path, meta.to_json().encode("utf-8"))
        # blind-except: bytecode cache write is a pure optimization; if serialization or disk IO fails the template still renders, only the on-disk cache is skipped.
        except Exception:
            pass  # Bytecode cache write failure is non-fatal

    def _atomic_write(self, path: Path, data: bytes) -> None:
        """Write data to path atomically via tempfile + os.replace."""
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        closed = False
        try:
            os.write(fd, data)
            os.close(fd)
            closed = True
            Path(tmp_path).replace(str(path))
        except Exception:
            # Clean up the fd and dangling temp file, then re-raise so the caller
            # (not this helper) decides whether the write failure is fatal.
            if not closed:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink()
            raise

    def load_library(self, name: str):
        """Load a template tag library and register its filters/tags.

        Usage:
            engine.load_library("myapp.templatetags.my_tags")
            # or
            engine.load_library("my_tags")  # if registered via Library("my_tags")
        """
        lib = _library_registry.get(name)
        if lib is None:
            # Try importing the module (Django-style templatetags discovery)
            try:
                __import__(name)
                lib = _library_registry.get(name)
            except ImportError:
                pass
        if lib is None:
            available = _library_registry.names()
            raise ValueError(
                f"Template library '{name}' not found. Available: {available}"
            )

        for fname, func in lib.filters.items():
            self.add_filter(fname, func)
        for tname, func in lib.simple_tags.items():
            self.add_global(tname, func)
        for tname, func in lib.inclusion_tags.items():
            self.add_global(tname, func)


# The class itself lives for the process — it is the class statement above,
# executed once at import, and nothing builds a TemplateEngine subclass per
# request — so the set this pins is fixed and one element wide. What it buys
# is on the render path: every attribute read on a slotted instance resolves
# its member descriptor through the type, and a thread that touches the class
# dict's values (the `_UNDEFINED_MODES` table, the string defaults a field
# declaration puts there) reference-counts what it finds. An ENGINE is pinned
# separately, where its configuration snapshot is built.
pin_class(TemplateEngine)


# ─── Template Tag Library System ──────────────────────────────────────────────

# Global registry of template libraries
_library_registry: Registry[str, Library] = Registry(
    subject="template library", call="Library"
)


class Library:
    """Template tag/filter library for registering custom template extensions.

    Usage:
        from hyperdjango.templating import Library

        register = Library("my_tags")

        @register.filter
        def currency(value, symbol="$"):
            return f"{symbol}{value:,.2f}"

        @register.filter("shout")
        def make_loud(value):
            return str(value).upper() + "!"

        @register.simple_tag
        def current_time(format="%H:%M"):
            from datetime import datetime
            return datetime.now().strftime(format)

        @register.simple_tag("site_name")
        def get_site_name():
            return "My Site"

    Then in templates:
        {{ price|currency }}
        {{ price|currency("€") }}
        {{ name|shout }}
        {{ current_time() }}
        {{ current_time("%Y-%m-%d") }}
        {{ site_name() }}
    """

    def __init__(self, name: str, *, replace: bool = False):
        """Create a library and bind it to ``name`` process-wide.

        Duplicate policy: constructing a second ``Library`` under a name another
        library already holds raises unless ``replace=True``. It used to evict
        the first one, so every filter registered on it became unreachable by
        name with no error — a copy-pasted library name silently disabled a
        working template tag library somewhere else in the process.
        """
        self.name = name
        self.filters: dict[str, Callable] = {}
        self.simple_tags: dict[str, Callable] = {}
        self.inclusion_tags: dict[str, Callable] = {}
        # Auto-register in global registry
        _library_registry.register(name, self, replace=replace)

    def filter(self, func_or_name=None):
        """Register a template filter.

        Usage:
            @register.filter
            def my_filter(value):
                return str(value).upper()

            @register.filter("custom_name")
            def my_filter(value):
                return str(value).upper()
        """
        if func_or_name is None or callable(func_or_name):
            # @register.filter or @register.filter without parens
            func = func_or_name
            if func is not None:
                self.filters[func.__name__] = func
                return func

            # @register.filter() with no args
            def decorator(f):
                self.filters[f.__name__] = f
                return f

            return decorator

        # @register.filter("custom_name")
        name = func_or_name

        def decorator(func):
            self.filters[name] = func
            return func

        return decorator

    def simple_tag(self, func_or_name=None):
        """Register a simple template tag (callable in {{ }}).

        The function is added as a global callable in the template context.

        Usage:
            @register.simple_tag
            def now():
                from datetime import datetime
                return datetime.now().isoformat()

            # In template: {{ now() }}

            @register.simple_tag("version")
            def get_version():
                return "1.0.0"

            # In template: {{ version() }}
        """
        if func_or_name is None or callable(func_or_name):
            func = func_or_name
            if func is not None:
                self.simple_tags[func.__name__] = func
                return func

            def decorator(f):
                self.simple_tags[f.__name__] = f
                return f

            return decorator

        name = func_or_name

        def decorator(func):
            self.simple_tags[name] = func
            return func

        return decorator

    def inclusion_tag(self, template_name: str):
        """Register an inclusion tag that renders a sub-template.

        The decorated function returns a context dict used to render
        the specified template. The result is inserted into the parent.

        Usage:
            @register.inclusion_tag("_sidebar.html")
            def sidebar(user):
                return {"items": get_sidebar_items(user)}

            # In template: {{ sidebar(user) }}
        """

        def decorator(func):
            def wrapper(*args, **kwargs):
                ctx = func(*args, **kwargs)
                # Render the inclusion template with the returned context
                # This requires access to the engine — defer to render time
                return _render_inclusion(template_name, ctx)

            wrapper.__name__ = func.__name__
            wrapper.__doc__ = func.__doc__
            self.inclusion_tags[func.__name__] = wrapper
            return wrapper

        return decorator


# Compiled inclusion sub-templates, keyed by name → (mtime, capsule). An edit to
# the source (mtime change) recompiles; otherwise the compiled capsule is reused
# instead of re-reading and recompiling on every inclusion-tag invocation.
_inclusion_capsule_cache: dict[str, tuple[float, object]] = {}
_inclusion_cache_lock = Lock()


def _render_inclusion(template_name: str, context: dict) -> str:
    """Render an inclusion tag template via native Zig engine.

    The compiled template is cached (mtime-validated) so repeated invocations
    skip the read_text + compile. NOTE: the source directory is still the
    process-relative ``templates/`` — inclusion tags predate per-engine dir
    resolution and have no engine handle here.
    """
    try:
        source_path = Path("templates") / template_name
        mtime = source_path.stat().st_mtime  # raises if missing → fallback below
        with _inclusion_cache_lock:
            entry = _inclusion_capsule_cache.get(template_name)
            if entry is not None and entry[0] == mtime:
                capsule = entry[1]
            else:
                source = source_path.read_text(encoding="utf-8")
                capsule = _template_compile(source, template_name)
                _inclusion_capsule_cache[template_name] = (mtime, capsule)
        result = _template_render(_thread_handle(capsule), context)
        return result.decode("utf-8") if isinstance(result, bytes) else result
    # blind-except: inclusion-tag rendering is best-effort; a missing or broken sub-template degrades to an HTML-comment placeholder rather than failing the page.
    except Exception:
        pass
    return f"<!-- inclusion_tag: {template_name} -->"


def get_library(name: str) -> Library:
    """Get a registered template library by name."""
    lib = _library_registry.get(name)
    if lib is None:
        raise ValueError(f"Template library '{name}' not found")
    return lib


def get_all_libraries() -> dict[str, Library]:
    """Get all registered template libraries."""
    return dict(_library_registry.snapshot())


def strftime_now(fmt: str) -> str:
    """The current local time, formatted — the way chat templates ask for it.

    Templates put the date in the system prompt, so this runs on the render
    path. Through Python it costs a call into the interpreter, a
    `datetime.now()`, `wcsftime_l`, and `tzset` on EVERY call — which reads the
    `TZ` environment variable under a process-wide lock and polls the timezone
    notification service. Profiling one corpus template put 891 of 4841 samples
    there, locks included, in a free-threaded build where a process-wide lock on
    the render path is exactly what must not be there.

    The native path answers the same question from a broken-down local time it
    recomputes at most once a second. DST and the zone still come from libc, so
    the answer is the one `localtime` would give.

    A directive it does not implement returns None and falls back here, because
    a wrong date in a system prompt is worse than a slow one.
    """
    native = _template_strftime_now(fmt)
    if native is not None:
        return native
    return strftime_text(local_now(), fmt)
