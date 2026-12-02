# The performance ramp — measuring thread scale-out

HyperDjango serves on a 24-thread native pool with the GIL off. The number that
decides whether a change is acceptable is therefore not "how fast is one call"
but **"what does aggregate throughput do when the other twenty-three threads
arrive"** — and those two questions have different answers often enough that
answering the first and assuming the second has shipped real regressions here.

A header-map change measured fine on one thread and **−83 %** on twenty-four. A
query-cache change looked like a straight correctness win and cost **−89 %**.
Both passed a single-thread microbenchmark; both passed a wrk median. Neither
was visible until somebody measured at width.

`benchmarks/scaling` makes that measurement standing infrastructure instead of
a harness someone writes when they remember to. It answers two questions:

1. **Did anything get worse?** — `compare`, which is the release gate.
2. **What never scaled in the first place?** — the **ledger**, which is the
   deep-dive queue and is the part nothing else in the repository holds.

## Running it

```bash
# measure the tree you are on
uv run python -m benchmarks.scaling run --label next

# what is registered
uv run python -m benchmarks.scaling list

# before against after, with this machine's noise floor
uv run python -m benchmarks.scaling compare base next --floor base_a base_b

# fold a result into the committed ledger
uv run python -m benchmarks.scaling ledger --from logs/scaling/next.json
```

`uv run hyper bench-scale <verb> …` is the same three verbs through the
platform CLI. The CLI is a delegator, not a home: `benchmarks/` ships in a
source checkout and not in the installed wheel, because a measurement harness
has no business on a production host. From a wheel install the subcommand says
so by name.

Results land in `logs/scaling/<label>.json`. The ledger is committed, at
`benchmarks/scaling/LEDGER.md` and `benchmarks/scaling/ledger.json`.

### Before and after, properly

The measurement discipline is not optional decoration; each piece of it exists
because its absence produced a wrong conclusion.

```bash
# 1. baseline the tree WITHOUT your change
git stash
uv run python -m benchmarks.scaling run --label base --repeats 3 --seconds 1.5
# 2. the same tree again, so the machine's own noise floor is measured
uv run python -m benchmarks.scaling run --label base_again --repeats 3 --seconds 1.5
# 3. your change
git stash pop
uv run python -m benchmarks.scaling run --label next --repeats 3 --seconds 1.5
# 4. the verdict
uv run python -m benchmarks.scaling compare base next --floor base base_again
```

`compare` exits non-zero only when a point was worse than **−2 %** past that
floor **in every round**. Rounds matter: on this platform the same tree against
itself has moved a point by −13 % and +25 % in consecutive rounds, so a single
table cannot tell a regression from the weather. A point whose deltas straddle
zero is the machine talking.

Run it on a **quiet machine**. Nothing else building, no other suite, no other
benchmark. The control curve will tell you if you got that wrong.

## Adding a workload

One file per area under `benchmarks/scaling/workloads/`. A workload is the
smallest slice of a real per-request path you can drive in-process:

```python
from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str


def make_cookie_parse(_index: int):
    header = own_str(COOKIE_HEADER)  # this thread's own input

    def work(_i: int) -> None:
        parse_cookies(header)

    return work


@register
def _cookie_parse() -> ScalingWorkload:
    return ScalingWorkload(
        name="cookie_parse",
        area="http",
        make_work=make_cookie_parse,
        description="native parse of a four-cookie Cookie header",
        covers=("hyperdjango/native/__init__.py",),
    )
```

The contract, and the two ways to get it wrong:

- **`make_work(index)` is called once per thread** and returns _that thread's_
  callable. Everything the closure touches must be that thread's own or a local
  it bound once. Hand every thread the same closure, or let it read a name from
  module scope per call, and the harness contends more than the subject does —
  which is how three wrong conclusions were drawn before the rule was written
  down.
- **The inputs are per-thread copies** (`own_str` / `own_bytes`). A shared
  argument string puts its own reference count in the loop. Python interns
  literals, so writing the literal twice does not give you two objects.
- The **subject** is usually meant to be shared — one router, one engine, one
  settings table is what an application has, and whether reaching it scales is
  the question being asked.
- **What a thread opens, that thread closes.** An event loop, an offloader,
  anything with a file descriptor that `make_work` makes for its thread is
  registered with `at_thread_end(closer)` (`benchmarks.scaling.core`), which
  runs it on that thread when the point ends — after a failure too. A loop
  left for the collector is finalized after its own self-pipe sockets and
  prints `Exception ignored ... Invalid file descriptor: -1`, once per loop
  per point. The runner installs `sys.unraisablehook` for the whole run and
  REFUSES a run that emitted any ignored exception: the count and the first
  traceback (with the workload it happened during) are on the result, `run`
  exits 1 and `--ledger` / `ledger --from` will not fold it.

Other fields: `ops_per_call` for a workload that batches (the reported rate is
then operations, not batches), `needs_database=True` plus `setup`/`teardown`
for anything requiring PostgreSQL (skipped unless `--with-database`), and
`covers`, which is the list of platform modules the workload exercises.

`covers` is enforcement, not documentation. `scripts/test_scaling_registry.py`
holds a fixed list of per-request modules against those declarations: a module
on that list with no workload fails the gate. Adding a hot path to the platform
and not measuring how it scales is then a deliberate edit to the list rather
than an omission nobody notices.

## Reading the ledger

Every entry carries ops/s and speedup at 8 and 24 threads, the speedup as a
**fraction of the machine's own control curve**, a verdict, the commit and host
it was measured on, and a hand-written `deep_dive` note that survives every
re-measurement.

The denominator is always the control, never the thread count. A laptop with
performance and efficiency cores, a 64-core server and a loaded CI runner
disagree about what perfect looks like; 4x is excellent against a 4.2x control
and a finding against a 12x one.

| verdict       | fraction of control at 24 threads | what it means                                                                                                                                 |
| ------------- | --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `scales`      | ≥ 0.75                            | captures the machine's parallelism; a change that moves it off this list is a regression in _shape_ even if its single-thread number improved |
| `partial`     | 0.40 – 0.75                       | something shared is in the path and it costs, but the extra threads still add work                                                            |
| `not scaling` | < 0.40                            | the extra twenty-three threads return less than half of what the machine had to give                                                          |
| `unmeasured`  | —                                 | the run could not measure it; carried rather than dropped, so a workload that silently stops running is visible                               |

Why 0.75: paths built to own their state — a thread-owned template renderer,
native response serialization — land between 0.8 and 1.0 of the control on this
platform, and the remaining quarter is the room left for per-call overhead that
genuinely cannot scale. Why 0.40: every instance found below it so far was a
real shared touch — a contended reference count, a process-wide lock, a
stop-the-world collection — and none was visible in a single-thread benchmark.

### "Not scaling" is a queue, not a failure

This is the point of committing the file. A path that reached 1.6x on
twenty-four threads last release and 1.6x this release is **not a regression**,
so no gate fires on it and no before/after table shows it. Left alone, that is
how a platform ends up with a hot path capped at a quarter of the machine for a
year with nobody holding the list.

So the list is a file, and `LEDGER.md`'s **deep-dive queue** section is it. Each
entry's `deep_dive` note is where the architecture question goes:

```bash
uv run python -m benchmarks.scaling ledger \
    --note template_render_string="the filters, not the loop: …"
```

Working an entry means finding _what_ is shared — usually with
`scripts/profile_*_cprofile.py` for the call counts and a narrower workload to
bisect the construct — fixing it, and re-measuring. The verdict moves on its
own; the note is updated by hand to say what was found.

## What the first full run found

Worth knowing before you read the ledger, because it explains almost every
verdict in it. On a quiet host whose control reached 5.57x at 24 threads, the
twenty-two workloads split cleanly in two, and the line is not where anyone
would guess:

- **Native-dominated paths capture the machine.** Native JSON parse and dump,
  cookie parsing, the WHERE-tree compile and native response serialization all
  land between 94 % and 117 % of the control. One FFI call in, one object out.
- **Python-bytecode-dominated paths do not.** Settings reads, router resolve,
  the serializer plan, public-id encoding, response construction, template
  render and the query-cache hit all land between 2 % and 45 %, and four of
  them go _backwards_ — more threads, less aggregate work.

The collector is not the mechanism: every point recorded **zero** cyclic
collections in its window. What the losing paths have in common is that each
operation touches at least one object the threads share — the value a settings
dict hands back, a plan's closure, a cached model instance, a lock. That is the
same shape `benchmarks/scaling/core.py`'s own control experiment isolates: one
shared touch per operation measured 0.12x on eight threads, and
`get_setting` measures 0.12x on eight threads.

So the deep-dive queue is mostly one question asked in fifteen places, and
`get_setting` — called several times per request and running 9x backwards — is
the cheapest place to answer it.

## What the deep dives settled — the rules a hot path is held to

The queue above was worked through one row at a time, each with a bisect
harness on `benchmarks/scaling/core.py`'s own `measure_scaling`, and every
answer turned out to be one of a small number of shapes. Each is a rule now,
each has a gate in `tests/` or `scripts/` that fails when it is broken, and
the numbers beside them are the measured before and after at 24 threads as a
fraction of the machine's own control.

Re-verified on 3.15.0rc3 (2026-10-09), each shape measured unpinned on 3.14t
and 3.15t and against its reference row: rules 1 and 4 changed (a global
loaded by name is free; a closure is fixed by pinning its cells), rule 16's
function half is obsolete, rule 18 is new, and every other rule holds — the
unpinned shapes read 0.12–0.44x on 3.15 as they did on 3.14, and an import
inside a function reads 0.12x. Rule 9 has no reference row and is carried
unmeasured.

1. **A process-lifetime object a request reads is immortal**
   (`hyperdjango.immortal`). A module-level ordinary object read per request
   is a contended reference count: `get_setting` 2 % → 102 %. A shared table
   is pinned whole — dict, keys, values — and the STORED key's pin is what
   matters, not the key's type. A pin of a value the interpreter already
   keeps immortal — `None`, bools, an int in the small-int cache (-5..1024
   on 3.15), an interned str (every str constant a code object holds) —
   pins nothing and is refused (`tests/test_no_redundant_pins.py`).
2. **Per-thread state lives in a native thread slot** (`hyperdjango.threadstate`),
   never in `threading.local` and never in a `get_ident()`-keyed module table
   read per call. That includes COUNTERS: a shared lock taken per query or per
   request to bump a total is the ceiling of everything above it. The
   performance middleware's per-query and per-request lock held a quarter of
   every server thread's CPU samples; per-thread shards merged when READ took
   the bookstore list endpoint from 6,542 to 14,899 req/s (+128 %).
3. **A ContextVar is right for request scope, and it is pinned** (125 % of
   control pinned; the name load was the cost, not `.get()`).
4. **A shared closure cell does not parallelise unless the cell itself is
   pinned.** Every call copies each cell into its frame, a reference on one
   object all threads share; pinning what the cell holds does not touch it. A
   dataclass-generated `__init__` reads one per field default, and a
   zero-argument `super()` reads the method's `__class__` cell on every call.
   Per-request classes write their own `__init__`; per-request methods name
   their base (`dict.get(self, ...)`: the header map went 4 % → 102 % from
   that one change). A closure built once and called from every thread is
   pinned with its cells — `immortal.pin_closure`, or `immortal.bind` for a
   function with arguments bound in front: 5 % → 104 % of control
   (`bound_closure_call` / `bound_pinned_closure_call`).
5. **Classes on the request path are pinned with their MRO and descriptors**;
   an `isinstance` miss walks `__mro__` (14 % → 640 %); a classmethod or
   staticmethod reached by name allocates per call — a plain function in the
   class body does not.
6. **A request path never copies or unpacks a shared container** (a `**kwargs`
   of a shared dict takes its lock, pinned or not). Attribute writes onto an
   owned instance scale fine and need no slots.
7. **Allocating an instance of a heap type takes a reference on the type.**
   Every stdlib type a request instantiates — `re.Match`, `io.StringIO`,
   `decimal.Decimal`, a zlib compressor — is pinned once
   in `immortal._INTERPRETER_TYPES_ALLOCATED_PER_REQUEST` (each 4–10 % →
   the control from the pin alone); a regex on a request path is replaced by
   string methods where one exists (`isascii() and isidentifier()`).
8. **A pure helper's own floor is measured at width before anything around
   it.** OpenSSL's per-call provider fetch serialises every `hashlib` and
   `hmac` object process-wide; the builtin HACL\* backends scale below 128
   bytes, so `native/_crypto` is the one hash and HMAC authority and chooses
   by size (the API-key hash 30 % → 83 %). `functools.lru_cache` is a critical
   section. `secrets`, `os.urandom` and the `random` module are one shared
   entropy path or one shared `Random`; every per-request draw comes from the
   thread's own generator through the same module (the request-id mint
   25 % → 97 %, the stampede draw 26 % → 62 %).
9. **A C-API descriptor lookup owned by the main thread** queues every
   worker's decref onto its biased-refcount queue — resolve once and pin;
   macOS `printf`-family calls take a process-wide locale lock —
   `PyOS_double_to_string`, never `%g`; a native import per call is two shared
   increfs — bind at init and pin.
10. **An import inside a function is not lazy loading**; it is a per-call trip
    through the import lock (one such import pinned a whole process at a
    third of its throughput from birth; on 3.15 it reads 0.12x). A deferral
    is spelled as a PEP 810 `lazy import` / `lazy from` at the module's top:
    bound when the module loads, imported the first time the name is used,
    the object itself from then on. The inventory of in-function imports is
    EMPTY (`scripts/test_no_nested_imports_on_request_paths.py`), and a lazy
    binding is eager again the moment a module-level statement uses it —
    `scripts/test_lazy_imports_stay_lazy.py` imports each module in a fresh
    interpreter and proves what it defers stays unloaded.
11. **The interpreter's own store parallelises; the shared class it reaches
    may not.** `object.__setattr__` onto an owned instance reads above the
    control; the 8 % measured earlier was the managed-dict store reaching a
    shared, unpinned class. Hydration hands a row's mapping to the instance in
    one assignment.
12. **The reading is the fraction of the same run's control, never a raw rate
    against a baseline taken at another load — nor against a row measured
    on another interpreter or at another commit without saying so** (the
    ledger names each row's interpreter and the interpreter report names
    each row's commit gap; a same-host interleaved A/B settles a disputed
    move). A decode row's ceiling is the
    socket (`db_bind_int_param`), so it is judged by its distance above that
    floor row; a whole-dispatch row is judged against one-application-per-
    thread. Single-thread points swing by half on a loaded host and say
    nothing on their own.
13. **A coroutine takes a reference on its function's qualified name.** An
    `async def` compiled at run time and given a built `__qualname__` — the
    per-class mixin hooks in `mrobind`, the auth mixins' guard `dispatch` —
    hands every call's coroutine an ordinary shared string; pin it where it is
    assigned. `TimestampMixin.save` 58 % → 106–112 % from that string alone,
    where the identical body defined in a module (an interned name) read above
    the control.
14. **A shared map whose entries are evicted cannot be pinned into scaling.**
    The free-threaded dict, looking up a key equal to — never the same object
    as — the stored one, takes a reference on the stored key before comparing
    it and returns the stored value with one; on a cache both are evictable.
    Measured on one shared map: stored keys ordinary 15–22 %, keys immortal
    63–84 %, keys and entries immortal 87–105 % — and with those two immortal,
    an ordinary map 5–8 %. So the process's cache backend and its map ARE
    pinned (rule 1; they would be the whole ceiling otherwise), and the
    remaining cap is a change of store — a native keyed map or a per-thread
    first tier — not of lifetime.
15. **A measured thread starts in an empty context, as a serving one does.**
    A native worker's thread state is built with no context; a plain
    `threading.Thread` on the free-threaded build starts in a copy of its
    starter's, sharing the starter's variable map — and the main thread's
    holds `decimal`'s current context and the `warnings` context, ordinary
    objects. Every `ContextVar.set`/`reset` rebuilds the map's root node and
    takes a reference on each entry in it: the per-request log-context set
    read 13-15 % of control in an inherited context and 112-130 % in an empty
    one, and `app_dispatch_static` 57-95 % against 124-142 %. The harness
    (`run_once`) and every platform worker thread pass
    `context=contextvars.Context()`; platform pools are
    `threadstart.ContextIsolatingExecutor` (threads start empty, each item
    runs in a copy of its submitter's context), as is the default executor
    of every loop the platform keeps for a thread's life.
    `tests/test_threads_start_in_empty_context.py` holds `hyperdjango/` and
    `services/` to it.
16. **A generic class is pinned; a generic function no longer needs to be.**
    A class with `typing.Generic` in its MRO, in either spelling and
    including its subclasses, constructs at 3 % of control unless it is
    pinned, and at 87–111 % pinned: every generic class is `pin_class`ed
    after its definition (`tests/test_generic_definitions_scale.py`). A
    module-level PEP 695 generic function (`def f[T](...)`) compiles as a
    nested code object and gets no deferred reference count; on 3.14 every
    call by name wrote the function's one shared count, 3 % of control
    (`_model_validate[T: BaseModel]` held a validated dict at 25 %), and the
    platform spelled generic functions over module-level `TypeVar`s. 3.15
    loads a global by name without taking a reference, so the PEP 695
    function reads 102 % and the `TypeVar` one 112 %; ruff's UP047 is on and
    the platform uses PEP 695 syntax. What the load still costs is what it
    reads OUT of the object: an attribute or item of an unpinned shared
    object is 0.19x on 3.15 as on 3.14, so rule 1's pins stand. The `typing`
    area's reference rows re-measure both spellings on every sweep.
17. **A metaclass is on the path of every `isinstance` that answers False.**
    Suppose a class's metaclass is not `type` itself, as for every model,
    enum, form and serializer class. Then an `isinstance(x, C)` or
    `issubclass` that is not an exact type match looks `__instancecheck__`
    up on the metaclass. It takes a reference on the metaclass and on the
    descriptor it lands on, which is `type`'s own. With either one left
    ordinary, the check reads 5 % of control at 24 threads, and 92–107 %
    with both pinned. `hyperdjango.immortal` pins `type`'s two descriptors
    and the enum metaclasses; every metaclass the platform defines is pinned
    where it is defined (`tests/test_metaclasses_pinned.py`). The same gate
    holds one stdlib default. Calling an enum class (`Color("red")`) passes
    the enum module's `_not_given` sentinel as a default argument, which read
    3 % until the sentinel was pinned and 95–110 % after.
18. **`functools.partial` is forbidden in our code — anywhere.** No module
    under `hyperdjango/`, `services/`, `scripts/`, `tests/` or `benchmarks/`
    constructs, imports or names one (`tests/test_no_functools_partial.py`,
    no allowlist). What replaces it, by shape: a bound call built once and
    called from every thread — a field validator, an element coercer, a
    model's key splitter — is a closure pinned with its cells (rule 4,
    `immortal.bind` / `pin_closure`; held by
    `tests/test_field_validators_are_pinned_closures.py`). A one-shot callback
    (`on_commit`, `defer_effect`, `on_rollback`, a thread target) is a closure
    — a `lambda` over values nothing rebinds before it runs, or a module-level
    factory taking them as parameters when it is built in a loop
    (`query._discard_later`, `tasks._re_enqueue_later`). A callable built per
    request or statement only to carry arguments is a method of the object
    that holds them (`Request.auser`, `ColumnScope.column` on
    `ModelColumnScope` / `RhsColumnScope`) or the arguments passed beside the
    callee (deferred hydration passes its `DeferredSpec` to
    `from_partial_record`). Measured per call at 24 threads (3.15.0rc3,
    2026-10-10): a closure built per call 103–107 % of control whatever it
    calls, no callable at all 99–112 %.

The whole-dispatch row `app_dispatch_static` — a request built the way the
native boundary builds one, through the router and the middleware chain to a
handler — went from 19 % to 67 % of control across these, and the ledger
records what each row read at each step.

19. **The native JSON writer locks a mutable dict while it walks it; a
    constant body is a frozendict.** On the free-threaded build a borrowed key
    or value out of a dict another thread writes can be freed mid-use, so the
    writer takes each dict's critical section (one per dict, never per item;
    a str-keyed scalar step is read borrowed under it). A per-request dict is
    one uncontended lock; ONE dict every thread serialises queues on it
    (`response_json_shared_body` 62 % -> 23 % of control). A frozendict needs no
    section (`response_json_shared_frozen_body` 61 %): a body, table or
    constant every thread reads is a frozendict, and every module-level table
    nothing writes already is one (`tests/test_shared_tables_are_frozen.py`).
    The section costs a small nested document 25 % single-thread
    (`json_dumps`); CPython's own `json` encoder pays the same on this build.
    Native code never keeps a borrowed reference out of a container another
    thread can mutate (`tests/test_native_borrowed_refs.py`).
20. **A serving process freezes its boot heap out of the collector.** The
    free-threaded collector is not generational: every automatic collection
    stops every thread and walks the whole tracked heap, boot objects
    included. `gcpolicy.freeze_boot_heap()` (native server, ASGI lifespan)
    collects once and `gc.freeze()`s: a full collection 11.65 ms -> 3.03 ms
    with 139,492 boot objects, p99 on database endpoints 17-18 ms -> 9-11 ms.
    Pauses are measured, not assumed: `hyperdjango_gc_pause_seconds`.

## Where this fits

- `docs/profiling.md` — where the time goes. Its step one is Tachyon
  (3.15's sampling profiler) on a live server under load,
  `scripts/profile_live_server.py`: it samples EVERY thread from outside, so
  a lock being spun on shows up as on-CPU time in the function that waits
  (that is how rule 2's middleware lock was found). cProfile, per-thread
  and from inside, cannot see contention at all. This document is what a
  fix is measured with: the row, at 1/8/24 threads, before and after.
- `docs/tuning.md` — the deployment knobs (`THREAD_POOL_SIZE`, pool size) whose
  correct values assume the paths below them scale.
- `scripts/_wrk_bench.py` — wire-speed HTTP benchmarks. Necessary and not
  sufficient: both regressions above passed a wrk median.
- The release checklist's performance rung consumes `compare`'s exit status.
