# Shared State Under Free-Threading

Investigation notes behind the shard auto-tune and the shape of any future
process-wide cache. Reproduce everything here with:

```bash
uv run python scripts/bench_shared_cache.py          # full matrix
uv run hyper-test shared_cache_candidates shard_sizing
```

Artifacts land in `logs/bench_shared_cache.{json,txt}`.

## The question

HyperDjango serves from **one process** with `THREAD_POOL_SIZE` (default 24)
Zig worker threads under free-threaded CPython 3.14t. "A cache every worker
shares" therefore means one object in one address space — no IPC, no mmap
segment, no serialization. The open question was what synchronisation
discipline survives 24 threads with no GIL.

The expected answer was "shard the locks". The measurements say otherwise.

## Finding 1: the cliff is reference counting, not locks

Two probes, identical operation, identical string value. The only difference is
whether the shared global is an interned literal (immortal, refcount ops are
no-ops) or a runtime-built heap string (live refcount):

| prefix global read per op | 1t     | 10t        | scaling   |
| ------------------------- | ------ | ---------- | --------- |
| interned literal          | 11.9 M | **62.5 M** | **4.99x** |
| heap string               | 11.6 M | **2.19 M** | **0.18x** |

Under 3.14t, **every refcounted object touched per operation is a contended
atomic on that object's header**, and the cache line ping-pongs across cores.
Locks are a second-order concern.

The practical rule: on a hot path, count the _distinct shared objects_ touched
per operation, not the locks taken. Values that can be resolved once and hoisted
out of the loop are free; a shared mutable container read per-op is not.

This also explains why more shards keep helping past the thread count (Finding 3) — shards reduce how often two threads touch the _same_ object at all.

## Finding 2: `make_cache_key` costs more than the lock it precedes

`LocMemCache.get` calls `make_cache_key` on every operation, before it reaches
its lock. Decomposed at 10 threads:

| link                          | 1t     | 10t     | scaling |
| ----------------------------- | ------ | ------- | ------- |
| `make_cache_key` (full chain) | 1.93 M | 0.218 M | 0.11x   |
| `_cache_namespace` (memo)     | 2.05 M | 0.198 M | 0.10x   |
| `get_setting` x2              | 2.33 M | 0.197 M | 0.08x   |
| `DEFAULTS.get` x2 (direct)    | 6.72 M | 0.793 M | 0.12x   |
| concat only (interned)        | 11.9 M | 62.5 M  | 4.99x   |

`DEFAULTS.get` collapsing as hard as `get_setting` rules out call overhead —
it is Finding 1 again, on the settings dict.

`_cache_namespace()` memoises, but polls `get_setting` twice **to validate the
memo it already holds**, even though `conf.py` documents
`register_settings_changed_hook` as existing precisely so that "downstream
modules (e.g. cache.py's namespace memo) drop derived caches without polling
get_setting() on every hot-path call".

**Not yet fixed, and not a free win.** A memo-first rewrite measured 4.78 M at
1t (2.5x better) but still 0.17x scaling, because the memoised namespace is
itself a heap string. And several tests (`test_settings_integration.py`,
`test_ft_cow_cache_r7.py`) mutate `DEFAULTS` via `patch.dict`, which cannot
signal through the hook — so it is a test-contract change, not a one-liner.

## Finding 3: shard by KEY, never by thread

Candidate structures, 24 threads:

| structure                    | 1t     | 24t        | scaling   | can answer per-key, now? |
| ---------------------------- | ------ | ---------- | --------- | ------------------------ |
| `LocMemCache` (incumbent KV) | 0.82 M | 0.32 M     | 0.39x     | n/a                      |
| sharded LRU x16              | 1.96 M | 1.22 M     | 0.62x     | n/a                      |
| lock-free TTL map            | 4.77 M | 1.90 M     | 0.40x     | n/a                      |
| counter, one global lock     | 3.82 M | 1.29 M     | 0.34x     | yes                      |
| counter, sharded by key x16  | 2.74 M | 0.64 M     | 0.23x     | yes                      |
| counter, sharded by THREAD   | 5.27 M | **6.21 M** | **1.18x** | **no**                   |
| Zig `CounterVec`             | 3.92 M | 2.63 M     | 0.67x     | yes                      |

Thread-striping is the only structure that gains with threads — and it is
**structurally disqualified** for anything user-scoped. A web worker pool
assigns any thread to any user, so the thread serving a user's second request
is not the one that served the first; its slot is empty and a gate built on it
would admit everything. It is valid only for pure aggregates that nobody reads
per-request (total requests served, flushed on an interval).

Key-striping is the correct discipline: distinct users hash to distinct shards,
so the only contention left is between concurrent requests from the _same_ key —
exactly the set that must serialize for the answer to be correct.

The Zig `CounterVec` line is the interesting one: 0.67x scaling because the
counter value lives outside CPython's refcount domain and only the handle is
Python. That is the empirical case for pushing shared state into Zig rather
than sharding Python harder, if this ever needs another step.

## What shipped

`conf.resolve_shard_count()` — shard count auto-tuned from `THREAD_POOL_SIZE`,
wired into `InMemoryRateLimitBackend` and `WebSocketRateLimiter`, replacing a
hardcoded 16 in both. **+105% at 24 threads**, degradation to positive scaling.
See `docs/tuning.md` for the sweep and the settings surface.

## What did not ship, and why

- **A shared-memory (mmap) cache.** Solves cross-_process_ sharing, which this
  architecture does not have: one process, threads share the heap. Revisit only
  if multi-process serving is ever added (`SO_REUSEPORT` + a worker launcher),
  which would also break per-process query-cache invalidation.
- **Replacing `LocMemCache`.** Sharding it buys 2.4x and dropping its lock buys
  5.8x at one thread, but none of the candidates _scale_ — Finding 1 caps them
  all. Worth doing only behind a profile showing it on a real request path.
- **A simpler rate-limit primitive.** A stripped-down last-seen gate lands at
  the same 1.23 M/s at 24 threads as the full token bucket once shard counts
  match. The algorithm is free; only the shard count mattered.
