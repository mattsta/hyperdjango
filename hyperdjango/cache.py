"""
Cache framework with pluggable backends.

Backends:
- LocMemCache: in-process dict with LRU eviction (single-server, fast)
- DatabaseCache (``hyperdjango.database_cache``): PostgreSQL UNLOGGED table
  (multi-server, persistent across restarts). It lives in its own module
  because its table is a model and this module sits below the model layer.

PostgreSQL UNLOGGED tables skip WAL writes and provide
fast ephemeral storage with multi-server coordination via shared DB.

Usage:
    from hyperdjango.cache import LocMemCache, cached
    from hyperdjango.database_cache import DatabaseCache

    # In-memory (development)
    cache = LocMemCache(max_size=1000)

    # PostgreSQL UNLOGGED (production, multi-server). Its table, hyper_cache,
    # is created by `hyper setup` from DatabaseCacheEntry
    # (hyperdjango.query_cache_versions), like every other table.
    cache = DatabaseCache(db)

    # Key-value API
    await cache.set("user:42", {"name": "Alice"}, ttl=300)
    user = await cache.get("user:42")
    await cache.delete("user:42")

    # Decorator
    @cached(ttl=60)
    async def get_expensive_data(user_id):
        ...
"""

import functools
import inspect
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hyperdjango.boundedmap import BoundedMap
from hyperdjango.clock import unix_time
from hyperdjango.conf import get_setting
from hyperdjango.database import transaction_db
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.keybuilder import injective_join
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.native._crypto import md5_hex
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import thread_slot
from hyperdjango.types import JSONValue

# cache_adapters imports this module at its top; a LAZY import (PEP 810)
# names the adapter registry back without a cycle at module load.
lazy from hyperdjango.cache_adapters import get_adapter

if TYPE_CHECKING:
    # Named in annotations only: the class imports this module, and this
    # module is loaded while the model layer its table needs is still loading.
    from hyperdjango.database_cache import DatabaseCache

# ── Native telemetry metrics (P5.2) ────────────────────────────────────────

#: Both counter vectors are PINNED. Each is reached by name on every cache
#: read, and a module-level name whose value is an ordinary object hands every
#: thread a reference count they all share — measured here as the larger half
#: of what caps a shared in-process cache, bigger than the mutex the read path
#: used to take. They are eligible by the one rule that matters: a metric
#: object is registered once while this module is imported and read until the
#: process exits. The set is bounded by program text at the two declared here.
_cache_ops = immortal(
    _tel_metrics.CounterVec(
        "hyperdjango_cache_operations_total",
        "Cache reads by backend and outcome (hit/miss/expired) — the hit rate.",
        label_names=("backend", "result"),
    )
)

# What the cache is DOING, alongside whether its reads hit. The read outcome
# alone covered `get` and nothing else: a set, a delete, a clear and — most
# diagnostically — an LRU eviction were all uncounted. Eviction rate is the one
# number that separates "this cache is too small" from "invalidation storm",
# and it did not exist.
#
# `op` is a closed set and `backend` names a backend kind, never a key: a key
# is caller-chosen and unbounded, which is the label that takes a scrape down.
_cache_op_kinds = immortal(
    _tel_metrics.CounterVec(
        "hyperdjango_cache_ops_total",
        "Cache operations by backend and operation kind, evictions included.",
        label_names=("backend", "op"),
    )
)

#: Backend label values. Short kind names rather than class names, matching
#: what `hyperdjango_cache_operations_total` already reports, so one dashboard
#: variable selects a backend across both series.
LOCMEM_BACKEND = "locmem"
DATABASE_BACKEND = "database"

OP_GET = "get"
OP_SET = "set"
OP_DELETE = "delete"
OP_CLEAR = "clear"
OP_INCR = "incr"
OP_EVICT = "evict"

#: The label tuples the in-process backend hands its counters, built once and
#: pinned. Building ``(LOCMEM_BACKEND, "hit")`` per read allocated a tuple and
#: took a reference count on each of the two shared strings inside it — three
#: contended touches, twice, on every read. There are nine of them and the
#: list is fixed by program text.
_LOCMEM_HIT = immortal((LOCMEM_BACKEND, "hit"))
_LOCMEM_MISS = immortal((LOCMEM_BACKEND, "miss"))
_LOCMEM_EXPIRED = immortal((LOCMEM_BACKEND, "expired"))
_LOCMEM_GET = immortal((LOCMEM_BACKEND, OP_GET))
_LOCMEM_SET = immortal((LOCMEM_BACKEND, OP_SET))
_LOCMEM_DELETE = immortal((LOCMEM_BACKEND, OP_DELETE))
_LOCMEM_CLEAR = immortal((LOCMEM_BACKEND, OP_CLEAR))
_LOCMEM_INCR = immortal((LOCMEM_BACKEND, OP_INCR))
_LOCMEM_EVICT = immortal((LOCMEM_BACKEND, OP_EVICT))


def record_cache_op(backend: str, op: str) -> None:
    """Count one cache operation.

    Exposed for the cache backends that live outside this module — the tiered
    and stampede-protected adapters — so every backend reports through one
    series instead of each growing its own.
    """
    _cache_op_kinds.inc_tuple((backend, op))


# Sentinel for distinguishing None cache values from cache misses. One
# instance for the life of the process, pinned: it is compared by identity on
# every get_or_set and on every @cached call, and the load of the name is what
# a reference count would be taken on.
_CACHE_MISS = immortal(object())

# ─── LocMemCache ───────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _CacheEntry:
    """One cached value, when it expires, and whether it has been read.

    A single object rather than a ``(value, expires_unix)`` tuple because the
    recency signal has to be WRITABLE without touching the map: ``referenced``
    is the CLOCK bit a reader sets in place, where reordering the map would
    have meant taking the backend's lock.

    ``expires_unix`` of zero means "never", which is the common case and costs
    nothing to test — zero is a small integer and those are immortal, so the
    comparison that decides it takes no reference count at all.
    """

    value: JSONValue
    expires_unix: float
    referenced: bool = False


# ─── The per-thread front ─────────────────────────────────────────────────────
#
# A hit on a map every thread shares cannot scale however much of it is pinned.
# The free-threaded dict, handed a key that is equal to the stored one but not
# the same object — a key built per request always is — takes a reference on
# the STORED key before comparing, and hands the stored entry back with a
# reference taken on it; every thread reading that key writes both counts, and
# both objects are evictable, so neither may be pinned. Measured on the
# thousand-key hit: the shared backend 20 % of the machine's control at 24
# threads, the same lookups in a dictionary the reading thread owns 106 %.
#
# So an installed backend keeps, for each thread that reads it, a dictionary of
# that thread's own answers, reached through a native thread slot. A key stored
# there is the reading thread's own string and the record it maps to is the
# thread's own object holding the thread's own copy of the expiry, so a hit
# writes no reference count another thread writes. What it hands back is the
# stored VALUE, the same object the shared map would have handed back.
#
# What the front may never do is answer differently from the map. One
# invariant carries that, and every mutation keeps it under the backend's lock:
# **a key is in a thread's front only while the map holds, under that key, the
# very entry the front record was copied from.** A fill copies under the lock
# and only if the map still holds the entry the read found; every path that
# replaces, removes or changes an entry in place — set over an existing key,
# incr, delete, clear, eviction, the expiry sweep — drops the key from every
# thread's front in the same critical section. A new key cannot be in any
# front, so a set of one drops nothing. The owner thread removes its own
# records without the lock: removing never breaks the invariant.

_FRONT_SLOT: int = thread_slot("cache.locmem_front")

#: Keys one thread's front holds for one backend. Past it the thread's oldest
#: answer is dropped and the next read of that key goes through the shared map,
#: which is what every read cost before the front existed. The values a front
#: refers to are the map's own, so this bounds records, not payloads.
FRONT_MAX_ENTRIES = 1024

#: Hits one front record answers before the next one goes to the shared entry
#: and sets its CLOCK reference bit. A key served only from fronts would
#: otherwise look unread to the eviction hand and be evicted first — the
#: hottest key in the process treated as the coldest. One shared touch per
#: this many hits per thread keeps the bit honest at a sixty-fourth of the cost.
FRONT_REFRESH_HITS = 64


@dataclass(slots=True, init=False)
class _FrontEntry:
    """One key's answer as one thread's front holds it.

    ``value`` is the stored value itself. ``expires_unix`` is this thread's own
    copy of the entry's expiry (zero: never), so the TTL test reads an object no
    other thread references. ``left`` counts the hits until the next one goes
    to ``shared`` — the map's entry this was copied from — to set its reference
    bit. The ``__init__`` is written out: a generated one reads a shared
    closure cell per defaulted field.
    """

    value: JSONValue
    expires_unix: float
    left: int
    shared: _CacheEntry

    def __init__(self, entry: _CacheEntry) -> None:
        self.value = entry.value
        # A new float: the entry's is an object every thread's copy would share.
        self.expires_unix = entry.expires_unix + 0.0
        self.left = FRONT_REFRESH_HITS
        self.shared = entry


class LocMemCache:
    """In-process cache with approximate-LRU (CLOCK) eviction. Single-server only.

    **Reads take no lock and write nothing shared.** ``get`` is one atomic
    ``dict.get`` — individually atomic under free-threaded 3.14 — followed by
    an expiry comparison and, at most once per entry per eviction sweep, the
    setting of that entry's reference bit. Nothing is reordered, no counter is
    bumped, and no mutex is held, so twenty-four worker threads reading one
    backend do not serialise behind each other.

    An INSTALLED backend (``pin_process_lifetime``) goes one step further: a
    thread's repeat read of a key is answered from that thread's own front
    (``_FrontEntry``) and touches nothing another thread touches. The first read
    of a key on a thread — and the first after the key was written, deleted or
    evicted — reads the shared map and then takes the lock once, briefly, to
    leave its answer in the front.

    That is the whole reason the eviction policy is CLOCK (second chance) and
    not exact LRU. Exact LRU has to record the order of READS, which means a
    write to a structure every thread shares on every hit; measured on this
    platform, the mutex that write needs cut a shared backend to a fraction of
    what the same class reaches when each thread has its own. CLOCK keeps the
    property that matters — a value that is being read survives eviction — by
    recording one bit per entry instead of a total order. The hand sweeps on
    INSERT, where the lock is already held: it walks from the oldest entry and
    takes the first that has expired or has not been read, so an entry under
    read is passed over while anything colder exists. A walk that finds every
    entry read clears every bit and takes the oldest — one revolution of
    second chances spent.

    Expiry is lazy. An entry past its TTL reads as a miss from the moment it
    expires, on every thread, but its memory is reclaimed by the eviction hand
    or by ``count()`` rather than by the reader — because reclaiming it on the
    read path would mean a reader mutating the map, which is the thing this
    shape exists to avoid. What bounds the map is ``max_size``, which holds
    whether or not anything has expired.

    ``clock`` is the time source every TTL decision is read from (default
    ``hyperdjango.clock.unix_time``, the platform's wall clock in epoch
    seconds: the clock a test moves, one C call per read as ``time.time`` was).
    It exists so a caller that needs to prove TTL behaviour —
    "this entry is a hit before its TTL and a miss after it", including through
    the tiers of a ``TwoTierCache`` or a ``QueryCacheManager`` — can ADVANCE
    time instead of waiting out a real one. Waiting is what makes such a check
    depend on how fast (and how loaded) the machine is: a runner that oversleeps
    expires an entry the test still expects to be live. Production passes
    nothing and gets the wall clock.

    ``is_process_shared`` is False. Everything this backend holds lives in one
    process's memory, so any fact derived from its contents — a query cache's
    table-version counters, for instance — is true for this process only. A
    subsystem that needs a fact to hold across processes must not derive it
    from here.
    """

    is_process_shared: bool = False

    def __init__(
        self,
        max_size: int | None = None,
        *,
        clock: Callable[[], float] = unix_time,
    ):
        # Taken by every path that MUTATES the map — set, delete, clear, incr,
        # the eviction sweep. Never by a read.
        self._lock = threading.Lock()
        self._clock = clock
        # A builtin dict, not an OrderedDict: single operations on a builtin
        # dict are individually atomic under free-threaded 3.14, which is what
        # lets a reader call `get` with no lock while another thread is
        # inserting. Insertion order is the CLOCK hand's traversal order.
        self._cache: dict[str, _CacheEntry] = {}
        # Per-key locks held across a `get_or_set` computation, so a thousand
        # callers that miss the same key compute it once. Created on the miss
        # path only, and dropped again once nobody holds one.
        self._compute_locks: dict[str, threading.Lock] = {}
        # Every thread's front for this backend, so a mutation can reach them
        # all (appended under ``_lock``, once per thread). Only an INSTALLED
        # backend keeps fronts — ``pin_process_lifetime`` turns them on — since
        # each thread's slot then refers to the backend for the life of the
        # thread, which is harmless only for a backend that is already
        # process-lifetime. A backend a test builds and drops never has one.
        self._fronts: list[BoundedMap[str, _FrontEntry]] = []
        self._fronted = False
        if max_size is not None:
            self.max_size = max_size
        else:
            max_bytes = get_setting("CACHE_MAX_BYTES")
            # Estimate ~1 KB per entry as a rough heuristic
            self.max_size = max(max_bytes // 1024, 1)
        self._is_async = False

    def pin_process_lifetime(self) -> None:
        """Declare this backend the process's own, and pin it and its containers.

        A backend that every request thread reads is handed to each read as
        ``self``, and the read loads ``self._cache`` off it: two reference
        counts, on two objects every thread shares, per hit. Each is a cap of
        its own. Measured on a shared map whose stored keys and entries cost
        nothing, the lookup read at 97-99 % of the machine's control with the
        map pinned and at 5-8 % with it ordinary.

        **What pinning does not fix.** A hit still reads at a fraction of the
        per-thread backend's rate, pinned or not, and the cause is inside the
        map rather than around it. The free-threaded dict, looking a key up in
        a dict another thread may be writing, takes a reference on the STORED
        key string before comparing it whenever the key it was handed is equal
        but not the same object — which a key built per request always is — and
        returns the stored entry with a reference taken on it. Both are shared
        by every thread reading that key, and both are evictable, so neither
        may be pinned. Measured with everything else held equal: stored keys
        ordinary, 15-22 % of control; keys immortal, 63-84 %; keys and entries
        immortal, 87-105 %. Removing those two is a change of store, not of
        lifetime — which is why installing a backend also turns on its
        per-thread fronts (see ``_FrontEntry``): a hit a thread has served
        before is answered from that thread's own dictionary.

        What is pinned is what lives exactly as long as the backend does: the
        backend, its map, the per-key compute-lock map, the lock, the clock and
        the bound. The map is a CONTAINER that lives for the process; the
        entries in it are evicted, overwritten and cleared, and are never
        pinned — an evictable entry is exactly what rule two of
        :mod:`hyperdjango.immortal` keeps out of reach. ``set``, ``clear`` and
        eviction mutate the pinned map in place, which stays legal, and every
        entry they drop is freed as it would have been.

        Called by what INSTALLS a backend as the process's cache —
        :func:`set_cache`, the default :func:`get_cache` builds, and the query
        cache's manager when it is installed — never by the constructor, so a
        backend a test builds and drops is freed like any other object. The
        cost of the declaration is the one pinning always has: a backend that
        was installed and later replaced stays in memory with whatever it still
        holds, bounded by its ``max_size``, once per installation.

        Idempotent.
        """
        immortal(self)
        immortal(self._cache)
        immortal(self._compute_locks)
        immortal(self._fronts)
        immortal(self._lock)
        immortal(self._clock)
        immortal(self.max_size)
        self._fronted = True

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        """Get a value by key. Returns default if missing or expired.

        No lock, and no write to anything shared beyond a single reference bit
        that is written only when it is not already set — so an entry being
        read by every thread at once is, in its steady state, read-only.

        On an installed backend a key this thread has read before is answered
        from the thread's own front, touching nothing another thread touches;
        a first read goes to the shared map and leaves the answer in the front.
        """
        full_key = make_cache_key(key)
        _cache_op_kinds.inc_tuple(_LOCMEM_GET)
        if self._fronted:
            fronts = _tls_get(_FRONT_SLOT)
            if fronts is not None:
                front = fronts.get(self)
                if front is not None:
                    held = front.get(full_key)
                    if held is not None:
                        expires_unix = held.expires_unix
                        if expires_unix > 0 and self._clock() > expires_unix:
                            # This thread's own record; removing it needs no
                            # lock. The map answers the expiry below.
                            front.pop(full_key, None)
                        else:
                            left = held.left
                            if left:
                                held.left = left - 1
                            else:
                                # While the record is in the front, ``shared``
                                # is the map's entry for this key.
                                held.left = FRONT_REFRESH_HITS
                                shared = held.shared
                                if not shared.referenced:
                                    shared.referenced = True
                            _cache_ops.inc_tuple(_LOCMEM_HIT)
                            return held.value
        entry = self._cache.get(full_key)
        if entry is None:
            _cache_ops.inc_tuple(_LOCMEM_MISS)
            return default
        expires_unix = entry.expires_unix
        if expires_unix > 0 and self._clock() > expires_unix:
            # Left in the map for the eviction hand to reclaim: a reader that
            # deleted here would be mutating the map, which is what the lock
            # used to be for. It reads as a miss from now on, on every thread.
            _cache_ops.inc_tuple(_LOCMEM_EXPIRED)
            return default
        if not entry.referenced:
            entry.referenced = True
        if self._fronted:
            return self._fill_front(full_key, entry)
        _cache_ops.inc_tuple(_LOCMEM_HIT)
        return entry.value

    def _fill_front(self, full_key: str, entry: _CacheEntry) -> JSONValue:
        """Answer a shared hit and keep the answer in this thread's front.

        The record is copied under the lock and only if the map still holds
        ``entry`` under ``full_key``: a mutation that replaced or removed it
        after the lock-free read above is then either already visible here (and
        nothing is stored) or happens after this critical section (and drops
        what is stored). The value handed back is the one copied, so this
        caller and the front agree.
        """
        fronts = _tls_get(_FRONT_SLOT)
        if fronts is None:
            fronts = {}
            _tls_set(_FRONT_SLOT, fronts)
        front = fronts.get(self)
        with self._lock:
            if self._cache.get(full_key) is not entry:
                value = entry.value
            else:
                if front is None:
                    # Holds itself to FRONT_MAX_ENTRIES, oldest out first.
                    front = BoundedMap(FRONT_MAX_ENTRIES)
                    fronts[self] = front
                    self._fronts.append(front)
                held = _FrontEntry(entry)
                front[full_key] = held
                value = held.value
        _cache_ops.inc_tuple(_LOCMEM_HIT)
        return value

    def _drop_from_fronts(self, full_key: str) -> None:
        """Remove ``full_key`` from every thread's front. Caller holds ``_lock``."""
        for front in self._fronts:
            front.pop(full_key, None)

    def set(self, key: str, value: JSONValue, ttl: int | None = None):
        """Set a value with optional TTL in seconds."""
        full_key = make_cache_key(key)
        entry = _CacheEntry(value, self._clock() + ttl if ttl is not None else 0.0)
        evicted = 0
        with self._lock:
            # Make room BEFORE inserting, so the map is never momentarily over
            # its bound — `count()` and `len(cache._cache)` are read without
            # the lock, and a bound that holds only between two statements of
            # a critical section is not a bound anyone can observe holding.
            if full_key not in self._cache:
                while self._cache and len(self._cache) >= self.max_size:
                    self._evict_one()
                    evicted += 1
            else:
                # The entry a front copied is being replaced.
                self._drop_from_fronts(full_key)
            # A key already present keeps its position in the hand's traversal
            # order, and starts again with a clear reference bit: a value that
            # was just written has not been read yet.
            self._cache[full_key] = entry
        # Counted outside the lock so the metric FFI never runs while another
        # thread is waiting for the cache.
        _cache_op_kinds.inc_tuple(_LOCMEM_SET)
        if evicted:
            _cache_op_kinds.inc_tuple(_LOCMEM_EVICT, evicted)

    def incr(self, key: str, delta: int = 1) -> int:
        """Add ``delta`` to a stored integer and return its new value.

        Atomic: the read, the addition and the write happen under the one lock
        that every mutation of this backend takes, so concurrent callers can
        never lose an increment the way a caller doing ``get`` then ``set``
        would. A key that is missing, expired, or holds something that is not
        an integer starts again at ``delta``.

        The counter it maintains is this PROCESS's counter — ``is_process_shared``
        is False — so a deployment that needs one number across its processes
        wants ``DatabaseCache.incr``, not this.
        """
        full_key = make_cache_key(key)
        now = self._clock()
        with self._lock:
            entry = self._cache.get(full_key)
            expired = (
                entry is not None
                and entry.expires_unix > 0
                and now > entry.expires_unix
            )
            if entry is None or expired or not isinstance(entry.value, int):
                value = delta
                if entry is None:
                    while self._cache and len(self._cache) >= self.max_size:
                        self._evict_one()
                self._cache[full_key] = _CacheEntry(value, 0.0)
            else:
                value = entry.value + delta
                entry.value = value
            # Replaced or changed in place: either way a front's copy is old.
            self._drop_from_fronts(full_key)
        _cache_op_kinds.inc_tuple(_LOCMEM_INCR)
        return value

    def delete(self, key: str) -> bool:
        """Delete a key. Returns True if it existed."""
        full_key = make_cache_key(key)
        _cache_op_kinds.inc_tuple(_LOCMEM_DELETE)
        with self._lock:
            if self._cache.pop(full_key, None) is None:
                return False
            self._drop_from_fronts(full_key)
            return True

    def clear(self):
        """Clear all cached entries."""
        _cache_op_kinds.inc_tuple(_LOCMEM_CLEAR)
        with self._lock:
            self._cache.clear()
            self._compute_locks.clear()
            for front in self._fronts:
                front.clear()

    async def aget(self, key: str, default: JSONValue = None) -> JSONValue:
        """Async spelling of :meth:`get`.

        Every cache backend answers ``aget``/``aset``/``aclear``, whether its
        storage is local or remote, so a caller in async code reaches any
        backend the same way instead of branching on ``_is_async`` and then
        being wrong for the one backend that does neither (a sync ``get`` that
        raises for an async tier).
        """
        return self.get(key, default)

    async def aset(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        """Async spelling of :meth:`set`."""
        self.set(key, value, ttl)

    async def aclear(self) -> None:
        """Async spelling of :meth:`clear`."""
        self.clear()

    def has(self, key: str) -> bool:
        """Check if a key exists and is not expired.

        Lock-free, for the same reason ``get`` is: this answers a question
        about the map, it does not change it.
        """
        entry = self._cache.get(make_cache_key(key))
        if entry is None:
            return False
        return not (entry.expires_unix > 0 and self._clock() > entry.expires_unix)

    def count(self) -> int:
        """Count non-expired entries.

        Reclaims what has expired first, which is one of the two places the
        memory of an expired entry is actually returned (the other is the
        eviction hand). Diagnostic rather than hot — the admin cache dashboard
        and tests are what ask.
        """
        with self._lock:
            self._cleanup()
            return len(self._cache)

    def _evict_one(self) -> None:
        """Drop exactly one entry. Caller must hold ``_lock``.

        The CLOCK hand, walking insertion order from the oldest. The victim is
        the first entry it meets that has either EXPIRED — dead weight, and
        evicting it costs a caller nothing — or has not been read since the
        bits were last cleared. An entry that is being read is therefore
        passed over for as long as anything colder exists, which is the
        property exact LRU was maintaining a total order to get.

        When the walk finds every bit set the hand has come all the way round:
        one revolution of second chances is spent, every bit is cleared, and
        the oldest entry is the victim. That full pass is the only O(n) case
        and it can only happen when every resident entry was read since the
        last one, which is a workload that is barely evicting at all.
        """
        now = self._clock()
        victim: str | None = None
        for candidate, entry in self._cache.items():
            if not entry.referenced or (
                entry.expires_unix > 0 and now > entry.expires_unix
            ):
                victim = candidate
                break
        if victim is None:
            for entry in self._cache.values():
                entry.referenced = False
            victim = next(iter(self._cache))
        del self._cache[victim]
        self._drop_from_fronts(victim)

    def _cleanup(self):
        """Remove expired entries. Caller must hold _lock."""
        now = self._clock()
        for key, entry in list(self._cache.items()):
            if entry.expires_unix > 0 and now > entry.expires_unix:
                del self._cache[key]
                self._drop_from_fronts(key)

    def get_or_set(self, key: str, default_func, ttl: int | None = None) -> JSONValue:
        """Get value or compute and set it if missing.

        Single-flight: when many callers miss the same key at once, ONE of them
        runs ``default_func`` and the rest wait for its answer, rather than
        every one of them computing the same expensive thing. Each key gets its
        own lock, created on the miss path and dropped again once nobody holds
        it, so a miss on one key never delays a miss on another and a hit never
        touches any of this.

        Correctly handles None values — a sentinel distinguishes a miss from a
        stored ``None``. An exception from ``default_func`` propagates to the
        caller that raised it and leaves nothing cached; whichever caller takes
        the lock next tries again.
        """
        value = self.get(key, default=_CACHE_MISS)
        if value is not _CACHE_MISS:
            return value
        full_key = make_cache_key(key)
        with self._lock:
            compute_lock = self._compute_locks.get(full_key)
            if compute_lock is None:
                compute_lock = threading.Lock()
                self._compute_locks[full_key] = compute_lock
        try:
            with compute_lock:
                # The caller that computed it has already stored it, so every
                # caller that waited finds it here and none of them recompute.
                value = self.get(key, default=_CACHE_MISS)
                if value is _CACHE_MISS:
                    value = default_func()
                    self.set(key, value, ttl)
        finally:
            with self._lock:
                # Only when nobody is inside: a lock another caller is holding
                # has to stay reachable, or that caller's waiters would build a
                # second one and compute twice.
                if not compute_lock.locked():
                    self._compute_locks.pop(full_key, None)
        return value


# The three classes on the read path. Every hit finds ``get`` on the backend's
# class and reads one entry or one front record, and every write or first read
# allocates one; all are class statements executed at import, so they live for
# the process.
pin_class(LocMemCache)
pin_class(_CacheEntry)
pin_class(_FrontEntry)

# ─── DatabaseCache ─────────────────────────────────────────────────────────────

#: The table DatabaseCache keeps its entries in, described by
#: ``hyperdjango.query_cache_versions.DatabaseCacheEntry`` so ``hyper setup``
#: creates it like every other table.
DATABASE_CACHE_TABLE = "hyper_cache"

#: Where the shared query-cache version counters live — a table of their own,
#: described by ``hyperdjango.query_cache_versions.QueryCacheVersion`` (see
#: ``DatabaseCache.counter_incr`` for why not in ``hyper_cache``).
QUERY_CACHE_VERSIONS_TABLE = "hyper_query_cache_versions"


#: How often a database-backed store reaps its expired rows, by default.
DEFAULT_REAP_INTERVAL_SECONDS = 300.0


@dataclass(slots=True)
class PeriodicReap:
    """When a table of expiring rows next deletes the expired ones.

    The database-backed cache and rate limiter write a row per key (the
    limiter, one per key per second) and read past the expired ones, but
    nothing deleted them: ``cleanup()`` was documented "call periodically"
    and nothing called it, so the tables grew for as long as the process
    served. The store now reaps from its own write path, at most once per
    ``interval_seconds`` per process — one monotonic read and compare per
    write, next to that write's round trip — so the table is bounded by what
    one interval writes without any job an application has to remember to
    schedule.

    The first reap is one interval after construction, not on the first
    write, so a cold start does not pay for a sweep. Two threads that find it
    due at once may both run it; the DELETE is idempotent.
    """

    interval_seconds: float
    next_monotonic: float = 0.0

    def __post_init__(self) -> None:
        if not self.interval_seconds > 0:
            raise ValueError(
                f"reap interval must be a positive number of seconds, "
                f"got {self.interval_seconds!r}"
            )
        self.next_monotonic = time.monotonic() + self.interval_seconds

    def due(self) -> bool:
        """True once per interval: the caller that sees it runs the reap."""
        now = time.monotonic()
        if now < self.next_monotonic:
            return False
        self.next_monotonic = now + self.interval_seconds
        return True


# ─── Cache Decorator ───────────────────────────────────────────────────────────

# Global cache instance (set by app configuration)
_default_cache: LocMemCache | DatabaseCache | None = None
_default_cache_lock = threading.Lock()


def _install_default_cache(cache: LocMemCache | DatabaseCache | None) -> None:
    """Publish ``cache`` as the process's cache. Caller holds the lock.

    An in-process backend is pinned as it is published: from here on every
    ``@cached`` call and every direct ``get_cache()`` user reads it, on every
    request thread. A ``DatabaseCache`` is not — it owns a database handle,
    which rule two of :mod:`hyperdjango.immortal` keeps out of reach.
    """
    global _default_cache
    if isinstance(cache, LocMemCache):
        cache.pin_process_lifetime()
    if cache is not None:
        # The process's cache is an authority: what one process deletes or
        # overwrites must be gone for every other. Recorded so the doctor can
        # refuse a per-process one under several server processes.
        install_authority(AuthorityRole.CACHE, cache)
    _default_cache = cache


def get_cache() -> LocMemCache | DatabaseCache:
    """Get the global cache instance.

    When no cache has been explicitly set, uses CACHE_BACKEND setting
    to determine the default ("memory" returns LocMemCache).

    Lock-free once a cache is installed: the published name is read first and
    the lock is taken only to build the default, so an ``@cached`` call does
    not serialise every request thread behind one mutex to find its backend.
    """
    cache = _default_cache
    if cache is not None:
        return cache
    with _default_cache_lock:
        if _default_cache is None:
            # Build it ONCE and memoize under the lock — a fresh instance per
            # call would make the default cache a silent no-op (every get()
            # misses, every set() writes to a discarded object).
            _install_default_cache(_build_default_cache())
        return _default_cache


def _build_default_cache() -> LocMemCache | DatabaseCache:
    """Construct the default cache from the CACHE_BACKEND setting.

    "memory" (and any backend with no registered adapter — e.g. an unconfigured
    "database", which needs an explicit set_cache(DatabaseCache(db)) call) falls
    back to the in-process LocMemCache. A backend name registered via
    register_adapter() is instantiated through the adapter registry, so a
    configured backend is actually used instead of being silently ignored.
    """
    backend = get_setting("CACHE_BACKEND")
    if backend and backend != "memory":
        adapter_cls = get_adapter(backend)
        if adapter_cls is not None:
            # Registered default adapters are expected to be constructible with
            # no arguments; a misconfigured one raising here is a real error and
            # is deliberately not swallowed.
            return adapter_cls()
    return LocMemCache()


def set_cache(cache: LocMemCache | DatabaseCache | None):
    """Set the global cache instance, or clear it with ``None``.

    An in-process backend installed here is the process's cache from now on
    and is pinned (see :meth:`LocMemCache.pin_process_lifetime`). ``None``
    puts the module back to building its default on the next
    :func:`get_cache`.
    """
    with _default_cache_lock:
        _install_default_cache(cache)


def cached(
    ttl: int | None = None,
    key_prefix: str = "",
    cache: LocMemCache | DatabaseCache | None = None,
):
    """Decorator to cache function results.

    Works with both sync and async functions.
    Cache key is derived from function name + arguments.

    The result is stored by the cache's own ``set``, so it is held to that
    cache's rule: over a ``LocMemCache`` any result is cached as itself; over a
    ``DatabaseCache`` or a ``TwoTierCache`` with one as L2 a result that is not
    a JSON value (a Decimal, a datetime, a model instance ...) is refused — the
    decorated call has run, nothing is cached, and the ValueError/TypeError
    naming the value reaches the caller instead of the result.

    A result computed while this flow has a transaction open, on any handle, is
    returned but NOT stored. It may carry that transaction's uncommitted
    writes, and a cache shared with other requests (or other processes) would
    publish them before COMMIT — and keep serving them for the whole TTL after
    a rollback erased them. A lookup inside a transaction still reads the
    cache: a hit returns committed data, which is what a cache is for.

    Usage:
        @cached(ttl=60)
        async def get_user(user_id):
            return await db.query_one("SELECT * FROM users WHERE id = $1", user_id)

        @cached(ttl=300, key_prefix="stats")
        def compute_stats(date_range):
            ...
    """

    def decorator(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            effective_ttl = ttl if ttl is not None else get_setting("CACHE_TTL_SECONDS")
            c = cache or get_cache()
            cache_key = _make_key(key_prefix or func.__name__, args, kwargs)

            # aget/aset, which every backend answers the same way: a
            # TwoTierCache reports itself sync (its L1 is) while its L2 may be
            # async, and its sync get/set cannot reach an async L2.
            result = await c.aget(cache_key, default=_CACHE_MISS)
            if result is not _CACHE_MISS:
                return result

            result = await func(*args, **kwargs)
            if transaction_db() is None:
                await c.aset(cache_key, result, effective_ttl)
            return result

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            effective_ttl = ttl if ttl is not None else get_setting("CACHE_TTL_SECONDS")
            c = cache or get_cache()
            cache_key = _make_key(key_prefix or func.__name__, args, kwargs)
            result = c.get(cache_key, default=_CACHE_MISS)
            if result is not _CACHE_MISS:
                return result
            result = func(*args, **kwargs)
            if transaction_db() is None:
                c.set(cache_key, result, effective_ttl)
            return result

        if inspect.iscoroutinefunction(func):
            return async_wrapper
        return sync_wrapper

    return decorator


# The "prefix:vN:" namespace, memoised PER THREAD in a native thread slot.
#
# make_cache_key runs on every cache operation, and the f-string it would
# otherwise build each time is worth avoiding — but a memo held in a
# module-level name is worth avoiding more. That memo was one shared tuple and
# one shared string, and reading either of them takes a reference count that
# every worker thread contends for; measured against a lock-free read of the
# backend itself, the module-level singletons on this path cost MORE than the
# mutex the read path used to take.
#
# A thread slot is this thread's own storage, reached from the thread pointer
# with no Python object on the path, so the memo is read with nothing shared
# touched at all. Correctness does not depend on invalidation: both settings
# are re-read on EVERY call (``get_setting`` resolves off a pinned table) and
# the memo is accepted only when both are the same OBJECTS it was built from,
# so a change by any mechanism — get_setting, a direct DEFAULTS patch, an env
# override, a testkit override — is picked up by the next call on every
# thread. There is no window in which one thread serves a stale namespace,
# and no torn pair is possible because a thread only ever reads the tuple it
# wrote itself.
_NAMESPACE_SLOT = thread_slot("cache.key_namespace")


def _cache_namespace() -> str:
    """Return the 'prefix:vN:' namespace for the settings in force right now."""
    prefix = get_setting("CACHE_KEY_PREFIX")
    version = get_setting("CACHE_VERSION")
    memo = _tls_get(_NAMESPACE_SLOT)
    if memo is not None and memo[0] is prefix and memo[1] is version:
        return memo[2]
    namespace = f"{prefix}:v{version}:" if prefix else f"v{version}:"
    _tls_set(_NAMESPACE_SLOT, (prefix, version, namespace))
    return namespace


def make_cache_key(key: str) -> str:
    """Apply global CACHE_KEY_PREFIX and CACHE_VERSION to a cache key.

    All cache backends should use this to namespace and version keys.
    """
    return _cache_namespace() + key


def _make_key(
    prefix: str, args: tuple[JSONValue, ...], kwargs: dict[str, JSONValue]
) -> str:
    """Generate a cache key from function name + arguments.

    The encoding is INJECTIVE: distinct (args, kwargs) always map to distinct
    keys. The previous ``":".join(str(arg))`` scheme collided across argument
    boundaries and types — ``f("a:b")`` vs ``f("a", "b")`` and ``f(1)`` vs
    ``f("1")`` produced the SAME key, so one call could return another call's
    cached value (a correctness bug and, when the arguments carry tenant/user
    identity, a cross-argument data leak). Two defenses:
      * ``repr`` (not ``str``) distinguishes ``1`` from ``"1"`` and quotes
        strings, and the arg/kwarg counts fix the section boundary;
      * length-prefixing every component (``len:value``) makes any embedded
        ``:``/``=``/``|`` harmless, so no content can forge a boundary.
    """
    # repr() (not str()) distinguishes 1 from "1" and quotes strings; the
    # arg/kwarg counts fix the section boundary; injective_join length-prefixes
    # each component so an embedded separator can never forge a boundary.
    parts = [prefix, f"a{len(args)}", f"k{len(kwargs)}"]
    parts.extend(repr(arg) for arg in args)
    parts.extend(f"{k}={v!r}" for k, v in sorted(kwargs.items()))
    raw = injective_join(parts)
    if len(raw) > 200:
        # Hash long keys (the length-prefixed raw form is still injective, so
        # the hash inherits the collision resistance up to md5's).
        h = md5_hex(raw.encode())
        raw = f"{prefix}:{h}"
    return make_cache_key(raw)
