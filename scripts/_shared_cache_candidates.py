"""
Candidate implementations for a process-wide, thread-shared cache.

HyperDjango serves from ONE process with THREAD_POOL_SIZE (default 24) Zig
worker threads under free-threaded CPython 3.14t. So "shared across all
workers" means "shared across threads in one address space" — no IPC, no
mmap segment, no serialization. The only real question is what synchronisation
discipline survives 24 threads with no GIL.

These are the candidates the benchmark (`bench_shared_cache.py`) and the
correctness gate (`test_shared_cache_candidates.py`) both import. Nothing here
is wired into the framework — this module is the experiment bench. A winner
gets promoted into `hyperdjango/cache.py`.

Two ACCESS PATTERNS are measured separately because they want different
structures:

  KV (session/cookie payloads, decoded tokens, config rows)
      read-dominated, value is an immutable snapshot, staleness bounded by TTL.
      Candidates: LocMemCache (baseline), ShardedLRUCache, LockFreeTTLCache.

  COUNTERS (usage metering, quota accounting, rate windows)
      read-modify-write, write-dominated, read rarely (flush to DB).
      Candidates: LockedCounterTable, ShardedCounterTable,
      ThreadStripedCounterTable, NativeCounterTable.

The free-threading invariants every candidate here relies on:

  * Single operations on a builtin `dict` are atomic under 3.14t (per-object
    locking): `d[k] = v`, `d.get(k)`, `d.pop(k, None)`, `len(d)`, `list(d)`
    each complete without another thread observing a half-state.
  * COMPOUND sequences are NOT atomic: `get` then `move_to_end`, or
    `len` then `popitem`, can interleave. Anything needing a compound
    sequence needs a lock (or a design that avoids the sequence).
  * A value stored as an immutable tuple can never be read torn — the reader
    binds one reference and both halves come from the same snapshot. This is
    what lets `LockFreeTTLCache` carry a TTL with no lock on the read path.
  * `threading.local` is not a usable primitive here at all: an attribute
    WRITE serializes process-wide (measured 880x cliff) and even a READ goes
    through a process-wide mutex. `ThreadStripedCounterTable` therefore finds
    a thread's slot with one `get_ident()` and one lock-free dict read, and
    does plain-attribute traffic on the slot after.
"""

import itertools
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from threading import get_ident
from time import monotonic as _now

from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue

# Sentinel distinguishing "stored None" from "absent". Shared with cache.py's
# convention so a promoted candidate keeps get_or_set semantics identical.
CACHE_MISS: object = object()


# ── KV candidate: sharded LRU ────────────────────────────────────────────────


@dataclass(slots=True)
class _LRUShard:
    """One stripe: an LRU map plus the lock that owns it.

    Deliberately NOT carrying a SortedList expiry index. The index is what
    forces `LocMemCache` to hold its lock across O(log n) pure-Python
    SortedList work on every eviction; lazy expiry (check on read, sweep
    during eviction) costs a comparison on the hot path instead.
    """

    lock: threading.Lock = field(default_factory=threading.Lock)
    data: OrderedDict[str, tuple[JSONValue, float]] = field(default_factory=OrderedDict)


@dataclass(slots=True)
class ShardedLRUCache:
    """LocMemCache semantics (exact LRU, TTL) with striped locks.

    Same eviction policy as the incumbent, so this is a drop-in replacement
    rather than a behaviour change: only the lock granularity differs. Shard
    is chosen by `hash(key)`, which is per-process randomised but stable
    within the process — all that matters is even distribution.

    Capacity is divided evenly across shards, so a pathologically skewed key
    distribution evicts earlier than a global LRU would. With 16 shards and a
    realistic key mix this is noise; it is the price of the striping.
    """

    max_size: int = 10_000
    shard_count: int = 16
    _shards: tuple[_LRUShard, ...] = field(init=False, repr=False)
    _mask: int = field(init=False, repr=False)
    _per_shard_max: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.shard_count & (self.shard_count - 1):
            raise ValueError("shard_count must be a power of two")
        self._shards = tuple(_LRUShard() for _ in range(self.shard_count))
        self._mask = self.shard_count - 1
        self._per_shard_max = max(self.max_size // self.shard_count, 1)

    def _shard(self, key: str) -> _LRUShard:
        return self._shards[hash(key) & self._mask]

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        shard = self._shard(key)
        with shard.lock:
            entry = shard.data.get(key)
            if entry is None:
                return default
            value, expires_at = entry
            if expires_at and expires_at < _now():
                del shard.data[key]
                return default
            shard.data.move_to_end(key)
            return value

    def set(self, key: str, value: JSONValue, ttl: float | None = None) -> None:
        expires_at = _now() + ttl if ttl is not None else 0.0
        shard = self._shard(key)
        with shard.lock:
            shard.data[key] = (value, expires_at)
            shard.data.move_to_end(key)
            while len(shard.data) > self._per_shard_max:
                shard.data.popitem(last=False)

    def delete(self, key: str) -> bool:
        shard = self._shard(key)
        with shard.lock:
            return shard.data.pop(key, CACHE_MISS) is not CACHE_MISS

    def clear(self) -> None:
        for shard in self._shards:
            with shard.lock:
                shard.data.clear()

    def count(self) -> int:
        return sum(len(shard.data) for shard in self._shards)


# ── KV candidate: lock-free reads ────────────────────────────────────────────


@dataclass(slots=True)
class LockFreeTTLCache:
    """No lock on get. No lock on set. One lock on the eviction path only.

    Correctness rests on two free-threading properties:

      * `dict.get` / `dict.__setitem__` / `dict.pop` are individually atomic,
        so concurrent readers and writers never observe a half-built map.
      * the value is an immutable `(value, expires_at)` tuple, so a reader
        that binds the tuple reads a consistent pair even if a writer replaces
        the entry mid-read. There is no window in which the TTL belongs to a
        different value.

    The cost of dropping the lock is the EVICTION POLICY. Exact LRU needs a
    write on every read (`move_to_end`), which reintroduces contention on the
    read path — the very thing being removed. So victims are chosen by
    soonest-expiry instead, with never-expiring entries last. That is a real
    semantic change from LocMemCache and the reason this candidate is not
    automatically the winner.

    Trimming is single-flight: a thread that finds the map over the high-water
    mark tries the trim lock non-blockingly and moves on if another thread is
    already trimming. Trims cut back to `1 - evict_ratio` so the O(n) snapshot
    amortises to ~`1/evict_ratio` touched entries per insert.
    """

    max_size: int = 10_000
    evict_ratio: float = 0.25
    _data: dict[str, tuple[JSONValue, float]] = field(default_factory=dict)
    _trim_lock: threading.Lock = field(default_factory=threading.Lock)
    _trims: int = 0

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        entry = self._data.get(key)
        if entry is None:
            return default
        value, expires_at = entry
        if expires_at and expires_at < _now():
            self._data.pop(key, None)
            return default
        return value

    def set(self, key: str, value: JSONValue, ttl: float | None = None) -> None:
        self._data[key] = (value, _now() + ttl if ttl is not None else 0.0)
        if len(self._data) > self.max_size:
            self._trim()

    def delete(self, key: str) -> bool:
        return self._data.pop(key, CACHE_MISS) is not CACHE_MISS

    def clear(self) -> None:
        self._data.clear()

    def count(self) -> int:
        return len(self._data)

    def _trim(self) -> None:
        if not self._trim_lock.acquire(blocking=False):
            return  # another thread is already trimming; inserts proceed.
        try:
            target = int(self.max_size * (1.0 - self.evict_ratio))
            # `list(dict)` is one atomic C call — safe against concurrent
            # mutation in a way a Python-level `for k in d:` loop is not.
            snapshot = list(self._data.items())
            if len(snapshot) <= target:
                return
            # Never-expiring entries sort last (they are the config-like
            # values a caller explicitly chose not to age out).
            snapshot.sort(key=lambda kv: kv[1][1] or float("inf"))
            for key, _ in snapshot[: len(snapshot) - target]:
                self._data.pop(key, None)
            self._trims += 1
        finally:
            self._trim_lock.release()


# ── Counter candidates ───────────────────────────────────────────────────────


@dataclass(slots=True)
class LockedCounterTable:
    """One lock for the whole table. The naive baseline."""

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _data: dict[str, int] = field(default_factory=dict)

    def incr(self, key: str, delta: int = 1) -> int:
        with self._lock:
            value = self._data.get(key, 0) + delta
            self._data[key] = value
            return value

    def read(self, key: str) -> int:
        with self._lock:
            return self._data.get(key, 0)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._data)


@dataclass(slots=True)
class _CounterShard:
    lock: threading.Lock = field(default_factory=threading.Lock)
    data: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class ShardedCounterTable:
    """Striped by key hash. Contention falls with shard count, exactness kept.

    `incr` still returns the new value, which the thread-striped variant
    cannot do — that return value is what rate limiting needs ("am I over
    the limit *right now*"), so this candidate stays in the running even
    though it is not the fastest.
    """

    shard_count: int = 16
    _shards: tuple[_CounterShard, ...] = field(init=False, repr=False)
    _mask: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.shard_count & (self.shard_count - 1):
            raise ValueError("shard_count must be a power of two")
        self._shards = tuple(_CounterShard() for _ in range(self.shard_count))
        self._mask = self.shard_count - 1

    def incr(self, key: str, delta: int = 1) -> int:
        shard = self._shards[hash(key) & self._mask]
        with shard.lock:
            value = shard.data.get(key, 0) + delta
            shard.data[key] = value
            return value

    def read(self, key: str) -> int:
        shard = self._shards[hash(key) & self._mask]
        with shard.lock:
            return shard.data.get(key, 0)

    def snapshot(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for shard in self._shards:
            with shard.lock:
                out.update(shard.data)
        return out


@dataclass(slots=True)
class _ThreadSlot:
    """A counter map owned by exactly one thread. No lock, ever."""

    data: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class ThreadStripedCounterTable:
    """Shard by THREAD, not by key. Zero contention by construction.

    Every thread increments its own private dict, so `incr` is a plain
    uncontended dict read-modify-write with no lock and no atomic. Reads are
    the expensive side: summing a key means walking every registered thread
    slot. That is the correct trade for usage metering, where writes happen
    per request and reads happen once per flush interval.

    A thread finds its slot by `get_ident()` in the same dict that IS the
    registry, which is what the rest of the platform does: `threading.local`
    is not available to this structure, because on the free-threaded build an
    attribute WRITE to one serializes process-wide and even a READ takes a
    process-wide mutex — the very contention this candidate exists to avoid.

    The limitation is real and disqualifying for some callers: `incr` CANNOT
    return a meaningful running total, because this thread's slot knows only
    its own share. Rate limiting needs that total on every call and therefore
    cannot use this structure.
    """

    _slots: dict[int, _ThreadSlot] = field(default_factory=dict, repr=False)

    def _slot(self) -> _ThreadSlot:
        tid = get_ident()
        slot = self._slots.get(tid)
        if slot is None:
            slot = _ThreadSlot()
            self._slots[tid] = slot  # one insert per thread lifetime
        return slot

    def incr(self, key: str, delta: int = 1) -> None:
        data = self._slot().data
        data[key] = data.get(key, 0) + delta

    def read(self, key: str) -> int:
        # `list(...)` snapshots the registry; each slot dict is read with an
        # atomic `.get`, so a concurrently-incrementing owner thread can only
        # make the total slightly stale, never torn.
        return sum(slot.data.get(key, 0) for slot in list(self._slots.values()))

    def snapshot(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for slot in list(self._slots.values()):
            for key, value in list(slot.data.items()):
                out[key] = out.get(key, 0) + value
        return out


@dataclass(slots=True)
class NativeCounterTable:
    """Dynamic-key counters on the existing Zig metric registry.

    `CounterVec` already is a cross-thread atomic counter table keyed by a
    label tuple: a per-metric `py.RwLock` guards the label HashMap and each
    counter value is an atomic u64. This candidate measures what the native
    ceiling looks like without writing any new Zig.

    Two caveats keep it from being a general answer: every key becomes a
    Prometheus time series (unbounded label cardinality is a real operational
    hazard), and reads go through the exposition path rather than a cheap
    per-key lookup.
    """

    name: str = "hyperdjango_bench_counter_total"
    _vec: _tel_metrics.CounterVec = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._vec = _tel_metrics.CounterVec(
            f"{self.name}_{next(_NATIVE_SEQ)}",
            "Benchmark-only dynamic counter table.",
            label_names=("key",),
        )

    def incr(self, key: str, delta: int = 1) -> None:
        self._vec.inc_tuple((key,), delta)


_NATIVE_SEQ = itertools.count()


# ── Per-key gates: "any thread may serve any user at any time" ───────────────
#
# This is the shape a web worker pool actually has. The KV and counter
# candidates above answer "what is cached" and "what is the total"; neither
# answers "is THIS user allowed RIGHT NOW", which has to be correct no matter
# which thread the request landed on. Thread-striping is structurally wrong
# here: the thread handling request N is not the thread that handled N-1, so
# its slot is empty and the gate would admit every request.
#
# Note the key space does the work that thread-striping cannot: distinct users
# hash to distinct shards, so unrelated users never contend. Contention is only
# between concurrent requests from the SAME user, which is exactly the set that
# must serialize anyway for the answer to be correct.


@dataclass(slots=True)
class _GateShard:
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_seen: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class LastSeenGate:
    """Minimum-interval gate: "at most one request per `interval` seconds".

    The smallest correct primitive for that rule — one float per key, one
    compare, one conditional write. It exists here as the FLOOR: any richer
    limiter (token bucket, sliding window) must justify its cost against this.

    Returns the admit decision from the increment itself, which is the property
    that rules out thread-striping.
    """

    interval: float = 4.0
    shard_count: int = 16
    _shards: tuple[_GateShard, ...] = field(init=False, repr=False)
    _mask: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.shard_count & (self.shard_count - 1):
            raise ValueError("shard_count must be a power of two")
        self._shards = tuple(_GateShard() for _ in range(self.shard_count))
        self._mask = self.shard_count - 1

    def allow(self, key: str) -> bool:
        now = _now()
        shard = self._shards[hash(key) & self._mask]
        with shard.lock:
            previous = shard.last_seen.get(key)
            if previous is not None and (now - previous) < self.interval:
                return False
            shard.last_seen[key] = now
            return True
