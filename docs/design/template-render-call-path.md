# Template render: call to return

What actually happens between `_template_render(capsule, ctx)` and the bytes
coming back, and which of it is shared between threads. Written by reading the
code rather than inferring from timings, because three separate scaling
conclusions in this workstream turned out to be artifacts of guessing.

Line references are to `zig/src/template_engine.zig`.

## The path

```
Python: _template_render(capsule, ctx)
  │
  ├─ py_template_render                                   (8233)
  │    PyArg_ParseTuple("OO")            borrowed refs, no refcount change
  │    PyCapsule_GetPointer              pointer read, no refcount change
  │    → *const CompiledTemplate         SHARED, read-only for the whole render
  │
  └─ render(tmpl, context)                                (5173)
       │
       ├─ OutputBuffer.init()                             (5119)
       │    bufferPoolTake(4096)         THREADLOCAL pool; no alloc when warm
       │
       ├─ current_template = tmpl        THREADLOCAL; restored on exit
       │
       ├─ [dynamic extends only] evalExpr + loader callback + compile()
       │    Not on the normal path. Compiles a parent template per render.
       │
       ├─ renderNodes(tmpl.nodes, ...)                    (5412)
       │    │  walks the node tree — SHARED memory, READ ONLY
       │    │
       │    ├─ .text        → out.write(node.text)        memcpy into the buffer
       │    ├─ .variable    → resolveVar + filters + write
       │    ├─ .if_block    → evalExpr, recurse
       │    ├─ .for_block   → iterate, bind loop vars, recurse
       │    └─ .macro_call  → nested OutputBuffer, recurse
       │
       ├─ resolveVar(path, context)                       (5696)
       │    PyDict_GetItemString / PyMapping_GetItemString / PyObject_GetAttr
       │    PySequence_GetItem / PyObject_CallMethod
       │    → each returns a NEW reference: increfs an object in the CONTEXT
       │    → each is decref'd as the chain advances
       │    NameBuf (128 B stack) supplies NUL terminators; only long names alloc
       │
       ├─ filters
       │    native (native_id >= 0)   → Zig, no Python object involved
       │    Python fallback           → calls a SHARED PyObject callable
       │
       ├─ py.newBytes(out.result())   ALLOCATES one PyBytes sized to the output
       │
       └─ out.deinit() → bufferPoolGive   returns the buffer to the THREADLOCAL pool
```

## What is shared, and what that costs

| touched per render                                         | shared?               | written?                            |
| ---------------------------------------------------------- | --------------------- | ----------------------------------- |
| `CompiledTemplate` nodes, strings, hash maps               | yes                   | **no** — read-only                  |
| the capsule `PyObject`                                     | yes                   | its refcount, by the caller         |
| output buffer + pool                                       | no — threadlocal      | yes                                 |
| arena + arena pool                                         | no — threadlocal      | compile only                        |
| `current_template`, autoescape, sandbox, delimiters, depth | no — threadlocal      | yes                                 |
| context dict and its values                                | caller's choice       | refcounts, transiently              |
| Python fallback filter callables                           | yes                   | their refcounts                     |
| the output `PyBytes`                                       | no — fresh per render | allocated, then owned by the caller |

Everything the engine itself mutates is threadlocal. Twenty-eight `threadlocal`
declarations, no global mutable state, no locks on the render path. The
compiled template is read-only for the entire render — `wireFilterFunc` is the
only writer into node memory and it runs at filter-registration time, not
render time.

So the engine contributes no cross-thread writes of its own. Anything that
does not scale has to come from the Python objects a render touches:

1. **The capsule's refcount** — one shared object, incref'd per call by the
   caller loading it.
2. **Context value refcounts** — every `resolveVar` step increfs and decrefs an
   object from the context. Private per thread if the caller's data is private.
3. **The output `PyBytes` allocation** — one allocation per render, sized to
   the output. The only large allocation on the path.

## What has been ruled out, with evidence

Each of these was a hypothesis that measurement refuted. Recorded so they are
not re-tried.

| hypothesis                          | test                                             | result                               |
| ----------------------------------- | ------------------------------------------------ | ------------------------------------ |
| the GIL is re-enabled               | `scripts/check_gil_state.py` after every import  | off throughout                       |
| cyclic GC stop-the-world            | `--gc off` (disable + freeze)                    | no change                            |
| contended refcounts on context data | `--context private` (deep copy per thread)       | no change                            |
| capsule refcount                    | `PyUnstable_Object_EnableDeferredRefcount` on it | no change; reverted                  |
| function-object refcount            | same, on every exported callable                 | no change; reverted                  |
| **native calls cannot scale**       | per-thread closures instead of one shared one    | **REFUTED — this was the benchmark** |

The last one matters most. With one shared `work` closure and module-scope
lookups inside it, every operation touched two or three shared refcounts, at a
cost proportional to operation RATE. That capped fast workloads and left slow
ones alone, which reads exactly like "small operations do not scale":

| workload                   | 1 thread | 8 threads, shared closure | 8 threads, per-thread closure |
| -------------------------- | -------- | ------------------------- | ----------------------------- |
| our smallest native call   | 11.7M/s  | 2.79M/s                   | **51.5M/s**                   |
| `math.sqrt` (not our code) | 22.7M/s  | 2.52M/s                   | **115.6M/s**                  |

Native calls scale fine. The earlier claim of a process-wide ceiling was an
artifact of the measuring instrument, and every conclusion that rested on it is
withdrawn.

## The answer: the handle object, not the template

A shared template differs from a per-thread one in two ways at once — the
handle object is shared, and the compiled memory is shared. `_template_alias`
splits them: distinct capsule objects, one CompiledTemplate behind them.

Aggregate speedup at 8 threads, by output size:

| output bytes | shared handle | shared handle, pinned | **aliased handle, one template** | private copies |
| ------------ | ------------- | --------------------- | -------------------------------- | -------------- |
| 8            | 0.16x         | 0.50x                 | **5.47x**                        | 5.15x          |
| 512          | 0.21x         | 0.56x                 | **4.31x**                        | 5.32x          |
| 4096         | 0.34x         | 1.10x                 | **5.52x**                        | 5.19x          |
| 65536        | 5.09x         | 5.10x                 | **5.32x**                        | 5.55x          |

Sharing the compiled template's memory costs nothing — the aliased row matches
the private-copy row across every size. Read-only sharing of the node tree
scales exactly as it should, which also confirms nothing writes into template
memory during a render.

The entire loss was one Python object's reference count. Pinning recovers part
of it (0.16x to 0.50x) because deferred refcounting does not eliminate every
incref path. A distinct handle per thread recovers all of it, at a cost of one
56-byte capsule per thread per template and no duplicated template memory.

**The fix this implies**: `TemplateEngine` should hand each thread its own
handle to the templates in its cache, rather than the one handle it stores.
That is a per-thread alias table, not a per-thread compile — the expensive
thing stays shared and only the refcounted wrapper is duplicated.

Two constraints on the implementation, both already known:

- Aliases do not own the template, so the owning capsule has to outlive them.
  Cache eviction therefore has to invalidate alias tables, or evicted entries
  have to stay alive until no thread holds an alias.
- `threading.local` WRITES serialise process-wide on 3.14t, so the alias table
  must be written once per thread per template and read thereafter, or live on
  a thread-owned object rather than in a `threading.local`.

## How much shared state a hot path can afford: none

Knowing shared reads are expensive is not actionable; the count is. Sweeping
the number of shared attribute reads per operation, aggregate speedup vs one
thread:

| reads/op | 2t    | 4t    | 8t        |
| -------- | ----- | ----- | --------- |
| 1        | 0.47x | 0.16x | **0.12x** |
| 2        | 0.45x | 0.24x | 0.14x     |
| 4        | 0.52x | 0.20x | 0.12x     |
| 8        | 0.44x | 0.18x | 0.10x     |

**One** shared read is nearly as damaging as eight. The first touch of a shared
cache line is the whole cost; more touches of the same line are almost free.
So the budget for a per-render path is zero, and "reduce the number of shared
reads" is not a strategy — removing them entirely is.

For contrast, on the same 8 threads: pure Python arithmetic 4.2x, a native
call 4.5x, `math.sqrt` 4.1x, a 2 KB allocation 4.5x. Shared reference counts
are in a category by themselves.

## Every shared touch on the Python render path

Enumerated by reading `render_string` downward, not by testing candidates. Each
site is annotated in the source with a SHARED STATE note.

| site                                                     | what is shared                                    | status                                                                                    |
| -------------------------------------------------------- | ------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `dict(self._globals)`                                    | the dict AND every value in it, copied per render | dict + values pinned; still 0.66x — some values are not GC-tracked and cannot be deferred |
| `self._globals`                                          | engine attribute read                             | engine pinned                                                                             |
| `self._config_snapshot`                                  | engine attribute read                             | snapshot pinned, engine pinned                                                            |
| `self._render_string_native`                             | class lookup builds a bound method per call       | **open — 0.20x**                                                                          |
| `self._compiled_cache.get`                               | shared LRU, formerly under a mutex                | lock removed from the hit path; bypassed entirely by per-thread caches                    |
| `self._string_key_cache`                                 | shared dict                                       | bypassed by per-thread `string_keys`                                                      |
| the template capsule                                     | one handle refcounted by every render             | per-thread handles via `_template_alias`                                                  |
| `_template_render`, `_template_compile`, `_thread_state` | module-level function objects                     | pinned at import                                                                          |
| compiled node tree                                       | read-only, shared by all threads                  | **free — measured identical to per-thread copies**                                        |

## Stage decomposition of the shipped path

Each stage measured independently through the same harness, aggregate speedup:

| stage                                   | 2t    | 4t    | 8t        |
| --------------------------------------- | ----- | ----- | --------- |
| `dict(self._globals)`                   | 0.86x | 0.74x | 0.66x     |
| `_thread_state(self)`                   | 1.49x | 1.77x | 1.00x     |
| `self._render_string_native` lookup     | 0.36x | 0.27x | **0.20x** |
| `_template_render` with a SHARED handle | 0.97x | 0.40x | **0.20x** |
| full `render_string`                    | 1.26x | 1.01x | 0.82x     |

The shared-handle row is the alias finding reproduced; the shipped path uses
per-thread handles and does not pay it. The two live problems are the globals
copy and the method lookup.

The method-lookup row is the important one architecturally: **calling any
method on a shared object costs a bound-method creation per call**, and that
alone caps throughput at 0.20x on 8 threads. No amount of work inside the
method changes it. An API where every render goes through
`engine.method(...)` therefore has a contention floor that can only be removed
by handing callers a per-thread callable instead of an engine.

## Outcome: the lock is gone and it generalised

`_PyMutex_LockTimed` went from 29,640 samples of an 8-thread profile to **1**.
The causes, in the order the profiler surfaced them, were all the same shape —
CPython doing expensive work on a path the engine treated as ordinary:

| removed                            | mechanism                                                                          |
| ---------------------------------- | ---------------------------------------------------------------------------------- |
| `PyDict_SetItemString` and friends | every `*String` setter interns its key under a process-wide lock                   |
| context copying per scope          | `PyDict_Copy` clones a keys object every worker's context shares                   |
| `Namespace` attribute writes       | a Python `__setattr__` slot wrapper, taking the object's lock per field write      |
| getattr on a missing dict key      | `PyObject_GenericGetAttr`, reached for every optional variable a template mentions |
| method resolution                  | `_PyObject_GetMethod` for `.startswith`, `.strip`, `.upper`                        |

It generalises, which is the part one template could never show. Across the
sixteen largest corpus templates, before and after:

| template                 | before             | after              |
| ------------------------ | ------------------ | ------------------ |
| farbodtavakkoli_OTel-2.0 | 31.8 µs, **1.30x** | 22.7 µs, **4.46x** |
| nvidia_Gemma-4-31B       | 27.6 µs, 1.50x     | 19.9 µs, **4.00x** |
| Jiunsong_supergemma4     | 27.0 µs, 1.51x     | 19.3 µs, **4.16x** |
| 0bserverx_Qwen3.8-27B    | 15.4 µs, 2.90x     | 12.7 µs, **5.09x** |
| dphn_Dolphin-Mistral-24B | 8.9 µs, 4.66x      | 7.5 µs, **5.43x**  |
| openai_gpt-oss-20b       | 6.3 µs, 3.76x      | 6.3 µs, **5.41x**  |

Every template improved on BOTH axes, and the relationship that started this —
heavier templates scaling worse — is gone: the slowest template now scales
better than the fastest one did before.

Threads against processes on the heavy template, at worker counts whose spread
was under 5%: 4 workers 3.38x against 3.94x (ratio 0.86), 7 workers 5.19x
against 6.64x (ratio 0.78). Where this began, threads managed 0.96x — adding
them made throughput fall.

## What is still open

With the harness fixed, renders still do not scale:

| threads | ours rend/s | Jinja2 rend/s |
| ------- | ----------- | ------------- |
| 1       | 8,527       | 3,007         |
| 2       | 10,248      | 3,765         |
| 4       | 11,388      | 3,444         |
| 8       | 7,134       | 1,872         |

Those numbers predate the alias finding and are the shared-handle case, which
is now understood. The remaining open item is to implement the per-thread
alias table and re-measure the corpus workload through it.

The output `PyBytes` allocation was also tested and cleared on the way:
`bytes(2048)` per operation scales 4.3x to 8 threads, so allocating the output
is not a limit either.
