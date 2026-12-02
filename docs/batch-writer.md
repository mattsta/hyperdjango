# Batch Writer & TTL Cache

Two small in-process primitives for high-throughput services: a batched,
never-drop row writer (`hyperdjango.batchwriter.BatchWriter`) and a
monotonic-clock TTL snapshot cache (`hyperdjango.ttlcache.TTLCache`). Both are
free-threading-safe (Python 3.15t).

## Batch writer

An append-only insert stream — audit trails, access logs, event ledgers —
would otherwise pay one `INSERT` per row. `BatchWriter` buffers rows in memory
and persists them in size- or interval-triggered batches: the common write
pays a list append, and a periodic background flush (or a burst that fills the
batch) pays one multi-row `INSERT`. Rows are never silently dropped — when a
flush fails the **whole batch is re-buffered** (not retried row by row) for a
later flush, with a short inline-retry backoff so a still-down database is not
hammered on every append. The periodic background flush is the retry path.

The persister is caller-supplied and model-agnostic: any
`async def persist(rows) -> None`, typically a model's `bulk_create`.

```python
from hyperdjango.batchwriter import BatchWriter
from .models import AccessLog

async def _persist(rows: list[AccessLog]) -> None:
    await AccessLog.objects.bulk_create(rows)

audit = BatchWriter(_persist, flush_batch=500, flush_interval_seconds=0.25, name="audit")

# In a request handler — build the row, hand it over:
await audit.record(AccessLog(identity=who, action="read", outcome="allow", ...))

# Before a read that must see its own writes:
await audit.flush_pending()
```

### Bounded buffer (`max_pending`)

Re-buffering a failed flush keeps rows safe across a transient blip, but a
_persistent_ outage — every flush fails and re-buffers while new rows keep
arriving — could otherwise grow the in-memory buffer without limit. `max_pending`
caps the rows held in memory (default: `flush_batch × 40`). Once the buffer is at
the cap, the **oldest** rows are dropped to admit newer ones, every one counted
in `hyperdjango_ledger_rows_dropped_total`. The ledger logs one `ERROR` when it
starts dropping and one `WARNING` with the number lost when a committed write
leaves it below the cap again — one pair per outage, not a line per drop (an
outage starting within a minute of the last line is only counted, and carried
into the next line). Never-drop therefore holds _within the bound_: rows are lost
only under a sustained outage that overflows the cap, and the loss is the oldest
rows, always counted and always reported.

```python
# Hold at most 100k rows in memory before shedding the oldest under a
# prolonged outage.
audit = BatchWriter(_persist, flush_batch=500, max_pending=100_000, name="audit")
```

### The in-transaction invariant

A flush must **never** run on a database connection that is inside an open
transaction. `record()` is called from request handlers, and a handler may be
inside `async with db.transaction():` — if the size trigger flushed inline
there, a later `ROLLBACK` in that same block would silently destroy the entire
buffered batch, including the denial/access rows that must survive _precisely
when_ a request fails.

So `BatchWriter` **defers** any inline flush whenever a transaction is active
on the default database: the rows stay buffered and are drained by the periodic
background flush, which runs on a task-worker thread with its own autocommit
connection where no request transaction is ever open. Detection reads the same
per-thread / per-task transaction state the database layer itself consults, so
it is exact — not a heuristic. `flush_pending()` honors the same guard; a read
endpoint is not normally inside a transaction, so read-your-writes is
unaffected in practice.

### Self-management

`install(app)` wires the writer's own periodic flush onto the framework task
scheduler and its own drain onto the app's shutdown hook, so you never babysit
it:

```python
audit.install(app)  # dedicated scheduler thread, or…
audit.install(app, scheduler=my_sched)  # reuse the app's existing scheduler
```

With `install`, the periodic flush fires every `flush_interval_seconds` seconds and the
shutdown hook drains the buffer on the way down. `flush_pending()` remains
available for read-your-writes call sites.

### Background-only writers (`inline_flush=False`)

By default the one `record()` that trips a trigger pays the INSERT round trip.
A writer built with `inline_flush=False` never flushes from `record()`: the
recording request pays a list append and nothing else, and only the periodic
flush (with `install`), the shutdown drain and `flush_pending()` write. For
telemetry on a request path whose budget is zero synchronous database round
trips — the marketplace's attempt timings are written this way:

```python
timings = BatchWriter(
    persist_timings,
    name="marketplace.attempt_timings",
    max_pending=100_000,
    inline_flush=False,
)
timings.install(app)
timings.pin_process_lifetime()  # the process's one writer: see below
```

Because `record()` on such a writer never reads the depth, its buffer is
**sharded**: each recording thread appends under its own shard's lock, and the
shared buffer's lock is taken once per shard-full (256 rows) rather than once
per row. The periodic flush `install` schedules is `flush_background()`, which
takes what is buffered without waiting on a thread that is appending at that
instant (its rows go with that thread's next spill or the next flush);
`flush_pending()` still takes everything, for read-your-writes and the
shutdown drain. `pin_process_lifetime()` pins a module-level writer and its
buffer, so every request's `record()` reads no shared reference count
(free-threading rule 1) — call it where the process's writer is made, never
on a writer a test builds and drops.

### Durable drop records (`persist_drops`)

`hyperdjango_ledger_rows_dropped_total` is one process's count since it
started. A writer built with `persist_drops` also tallies what its bound
drops and, after the next flush that **succeeds** (the database is back), hands
the tally to `persist_drops` as a `hyperdjango.batchwriter.DroppedRows` — the
writer's name, the rows, the first and last drop's instants — so the loss is
recorded where every process's losses can be read together, after the process
that suffered them is gone. A report that fails is merged back and reported
with the next flush; `dropped_unreported()` says what is still held. The
marketplace records its attempt writer's drops as `WriterDrop` rows, which its
`marketplace.timing_writer_drops` doctor check reads.

Free-threading: the pending list is guarded by a lock and swapped out
atomically; the persist round-trip runs _outside_ the lock so concurrent
recorders never serialize on database latency, and a racing recorder either
lands in the batch being swapped out or in the fresh list — never a torn half
of one.

## TTL cache

`TTLCache` caches values that are expensive to build but tolerate a few seconds
of staleness — an identity's authorization grants, a resolved config bundle,
any per-key snapshot fetched behind a hot path. `get(key, build)` returns a
cached snapshot or awaits the builder on a miss; the entry expires `ttl`
seconds later, bounding how long a change (e.g. a revoked grant) takes to
propagate.

```python
from hyperdjango.ttlcache import TTLCache

grants: TTLCache[int, CallerGrants] = TTLCache(ttl=15.0)


async def caller_grants(identity) -> CallerGrants:
    return await grants.get(identity.id, lambda: _load_grants(identity))


grants.invalidate(identity.id)  # drop one key on an explicit revocation
grants.invalidate()  # drop everything
```

The builder may be sync or async. The clock is `time.monotonic()`, so expiry is
immune to wall-clock jumps. A non-positive `ttl` raises at construction: every
entry would be born already expired, so the cache would never serve a hit —
better refused loudly than silently degraded to a no-op.

### Bounded map (`max_entries`)

Expired entries left behind by keys that never come back are reclaimed from the
front of the map, which costs one delete per entry actually reclaimed rather
than a scan of the whole map. That bounds the _dead_ entries, not the live
ones: a burst of distinct keys inside one TTL still grows it. `max_entries` is
the hard cap that stops that.

```python
# At most 4096 live snapshots, whatever the key traffic looks like.
grants: TTLCache[int, CallerGrants] = TTLCache(ttl=15.0, max_entries=4096)
```

Eviction is **recency-aware**, not first-seen. Reading an entry marks it, and a
marked entry that the eviction walk passes gets one second chance — its mark is
cleared and it moves to the back — so the keys traffic actually uses survive a
flood of cold ones that will never be seen again. The walk stops as soon as the
map is back within the cap, so the usual one-entry overflow touches a handful
of entries rather than all of them. It approximates least-recently-used rather
than implementing it: a read marks an entry without moving it, which is what
keeps hits lock-free. A cap below 1 is refused at construction, for the reason
a non-positive TTL is.

In the platform, the organization layer's two caches are the worked examples:
the subscription snapshot at 25,000 entries and the verified-API-key snapshot
at 4,096.

**Hit/miss accounting** is optional — pass a `CounterVec` and the label-value
tuples to increment on hit and miss:

```python
from hyperdjango.telemetry.metrics import CounterVec

lookups = CounterVec("grant_cache_total", "Grant-cache lookups.", ("result",))
grants = TTLCache(ttl=15.0, counter=lookups, hit_values=("hit",), miss_values=("miss",))
```

An `invalidate()` that fires while a build is in flight wins: a generation
counter is captured before the build and re-checked before the store, and if it
moved the fresh snapshot is returned to its caller but not cached, so the next
`get` rebuilds against current data. The counter is global rather than per-key,
so any invalidation suppresses the caching of every build in flight —
deliberately conservative, because the alternative is silently undoing a
revocation for a full TTL.

Free-threading: a plain dict of entries replaced whole. A racing reader sees
either the old snapshot or the new one, never a partial entry and never a torn
expiry/value pair — an entry is fully built before the single assignment that
publishes it, and is never mutated afterwards except for the one-bit read flag
that feeds eviction, whose lost update costs an entry one second chance and
nothing else. Two concurrent misses for the same key may both build (there is
no single-flight); each stores a complete, self-consistent snapshot and the
last writer wins, which is harmless for snapshot data.
