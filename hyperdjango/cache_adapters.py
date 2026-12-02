"""
Distributed cache adapter system.

Extends the cache framework with production-ready distributed caching patterns:

- CacheAdapter: Base protocol for pluggable cache backends
- ConsistentHashRing: Distribute keys across multiple cache nodes
- StampedeProtection: Probabilistic early expiration (XFetch algorithm)
- TwoTierCache: L1 (in-process LocMemCache) + L2 (shared DatabaseCache)
- CacheMiddleware: Full-page response caching

uses LocMemCache (L1) + DatabaseCache/PostgreSQL UNLOGGED (L2).
Custom adapters can be registered for any backend.

Usage:
    from hyperdjango.cache_adapters import (
        TwoTierCache, StampedeProtection, ConsistentHashRing,
        CacheMiddleware, register_adapter, get_adapter,
    )

    # Two-tier: fast local + shared database
    cache = TwoTierCache(
        l1=LocMemCache(max_size=1000),
        l2=DatabaseCache(db),
        l1_ttl=10,  # Local cache for 10s
    )
    await cache.set("key", value, ttl=300)
    result = await cache.get("key")  # Tries L1, falls back to L2

    # Stampede protection
    cache = StampedeProtection(backend=LocMemCache(), beta=1.0)
    # Early probabilistic expiry prevents thundering herd on popular keys

    # Consistent hashing across multiple cache nodes
    ring = ConsistentHashRing(nodes={"node1": cache1, "node2": cache2})
    node = ring.get_node("user:42")  # Deterministic routing

    # Full-page caching middleware
    app.use(CacheMiddleware(cache, ttl=60, exclude=["/admin", "/api/auth"]))

    # Custom adapter registration
    register_adapter("custom", CustomAdapter)
    adapter = get_adapter("custom")
"""

import asyncio
import contextlib
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Protocol

from hyperdjango._hyperdjango_native import (
    _hashring_add_node,
    _hashring_build,
    _hashring_free,
    _hashring_get_node,
    _hashring_get_node_instance,
    _hashring_get_stats,
    _hashring_hash_key,
    _hashring_new,
    _hashring_remove_node,
)

# Native hash ring functions (Zig compiled, ketama-compatible)
from hyperdjango.cache import (
    _CACHE_MISS,
    OP_CLEAR,
    OP_DELETE,
    OP_GET,
    OP_SET,
    LocMemCache,
    record_cache_op,
)
from hyperdjango.cachecontrol import split_directive_names
from hyperdjango.clock import unix_time
from hyperdjango.conf import get_setting as _get_setting
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.keybuilder import injective_join
from hyperdjango.logging import logger as _logger
from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.native import _tls_get, _tls_set, parse_cookies
from hyperdjango.native._crypto import md5_hex, random_unit
from hyperdjango.pathprefix import PathPrefixes
from hyperdjango.response import Response as _Response
from hyperdjango.threadstate import thread_slot
from hyperdjango.types import JSONValue

#: The clock and the logarithm the XFetch decision reads on every cache hit,
#: bound once and pinned. Reached through their modules they are two shared
#: loads per hit — the module object, then the builtin it holds — each a
#: reference every reading thread takes on one ordinary object. The clock is
#: the platform's (``hyperdjango.clock.unix_time``, pinned there): the one the
#: backend's TTLs are read on and a test moves.
_now = unix_time
_log = immortal(math.log)


def _response_sets_cookie(response) -> bool:
    """True if the response issues a cookie, by either spelling.

    ``set_cookie()`` records the cookie in the structured ``_cookies`` list and
    mirrors it into the ``set-cookie`` header; a handler may also assign that
    header directly. Both spellings mean the same thing to a shared cache.
    """
    # dynamic-attr: `response` is the middleware chain's return value — a
    # hyperdjango Response carries the structured `_cookies` list, but a Django
    # HttpResponse arriving through the serving bridge does not, so the
    # attribute is not statically present on every object reaching this line.
    if getattr(response, "_cookies", None):
        return True
    return any(k.lower() == "set-cookie" for k in response.headers)


# ---------------------------------------------------------------------------
# Cache Adapter Protocol
# ---------------------------------------------------------------------------


class CacheAdapter(Protocol):
    """Protocol for pluggable cache backends.

    All cache backends must implement this interface.
    The sync methods may be sync or async depending on the backend; the
    ``a``-prefixed spellings are always awaitable, whatever the storage is, so
    async callers reach every backend the same way.

    ``is_process_shared`` says whether what this backend holds is visible to
    other processes. A subsystem that derives a fact from cached contents — how
    fresh an entry is, how many of something there are — must ask this before
    deciding where that fact may live: derived from a backend that answers
    False, the fact is true for one process only.
    """

    is_process_shared: bool

    def get(self, key: str, default: JSONValue = None) -> JSONValue: ...
    def set(self, key: str, value: JSONValue, ttl: int | None = None): ...
    def delete(self, key: str) -> bool: ...
    def clear(self): ...
    def has(self, key: str) -> bool: ...
    async def aget(self, key: str, default: JSONValue = None) -> JSONValue: ...
    async def aset(
        self, key: str, value: JSONValue, ttl: int | None = None
    ) -> None: ...
    async def aclear(self) -> None: ...


# ---------------------------------------------------------------------------
# Consistent Hash Ring
# ---------------------------------------------------------------------------


class ConsistentHashRing:
    """Distribute cache keys across multiple nodes using consistent hashing.

    Uses native Zig implementation with ketama-compatible MD5 hashing.
    Batch sort (O(N log N)) instead of insort per point (O(N²)).
    Contiguous sorted array for cache-friendly binary search lookups.

    Inspired by uhashring but reimplemented in Zig for 10-50x faster lookups.

    Usage:
        ring = ConsistentHashRing(nodes={"shard1": cache1, "shard2": cache2})
        cache = ring.get_node("user:42")  # Returns cache1 or cache2 deterministically
        await cache.set("user:42", data)
    """

    def __init__(
        self,
        nodes: dict[str, CacheAdapter] | None = None,
        replicas: int = 4,
        vnodes: int = 40,
        weight_fn: Callable[[str], int] | None = None,
    ):
        self._nodes: dict[str, CacheAdapter] = {}
        self._weights: dict[str, int] = {}
        self._weight_fn = weight_fn
        # Set before the native call, not from it: the ring refuses a replica
        # or vnode count it cannot represent, and __del__ runs on the
        # half-built object either way.
        self._handle: int | None = None
        self._handle = _hashring_new(replicas, vnodes)
        # Guards the multi-step ring mutations (two Python dicts + the native
        # add/build/remove sequence) so a reader never lands mid-build on a
        # half-resorted array and two mutators never interleave.
        self._lock = threading.Lock()

        if nodes:
            for name, backend in nodes.items():
                # weight=None → add_node applies self._weight_fn (or 1).
                self.add_node(name, backend)

    def __del__(self):
        if self._handle is not None:
            with contextlib.suppress(Exception):
                _hashring_free(self._handle)

    def add_node(self, name: str, backend: CacheAdapter, weight: int | None = None):
        """Add a cache node to the ring.

        When ``weight`` is not given, the ring's ``weight_fn`` (if any) is
        consulted so a dynamically added shard receives the same weight-scaled
        vnode count it would have gotten at construction time; without a
        ``weight_fn`` the weight defaults to 1.
        """
        if weight is None:
            weight = self._weight_fn(name) if self._weight_fn is not None else 1
        # The dict updates + native add/build must be one indivisible step so a
        # concurrent get_node never observes the node in a dict but absent from
        # a not-yet-rebuilt native array (or vice versa). The native side goes
        # FIRST and is undone if the rebuild refuses, so a ring that turned an
        # add down is a ring the add never touched — a name left in the dicts
        # by a refused add is a node `node_count` reports and `get_node` can
        # never reach.
        with self._lock:
            _hashring_add_node(self._handle, name, weight, 0, backend)
            try:
                _hashring_build(self._handle)
            except Exception:
                _hashring_remove_node(self._handle, name)
                raise
            self._nodes[name] = backend
            self._weights[name] = weight

    def remove_node(self, name: str):
        """Remove a cache node from the ring."""
        with self._lock:
            self._nodes.pop(name, None)
            self._weights.pop(name, None)
            _hashring_remove_node(self._handle, name)

    def get_node(self, key: str) -> CacheAdapter | None:
        """Get the cache backend responsible for the given key."""
        # Hold the lock across the native handle read so a lookup cannot land
        # mid-build while add_node/remove_node is mutating the ring.
        with self._lock:
            if not self._nodes:
                raise RuntimeError("No nodes in consistent hash ring")

            instance = _hashring_get_node_instance(self._handle, key)
            if instance is not None:
                return instance
            # Fallback to name lookup if instance wasn't stored
            name = _hashring_get_node(self._handle, key)
            if name is not None:
                return self._nodes.get(name)
            return None

    def get_node_name(self, key: str) -> str:
        """Get the name of the node responsible for the given key."""
        with self._lock:
            if not self._nodes:
                raise RuntimeError("No nodes in consistent hash ring")

            name = _hashring_get_node(self._handle, key)
            return name if name is not None else ""

    @property
    def node_count(self) -> int:
        return len(self._nodes)

    @property
    def node_names(self) -> list[str]:
        with self._lock:
            return list(self._nodes.keys())

    def get_stats(self) -> dict[str, int | dict[str, int]]:
        """Get ring statistics including per-node point distribution."""
        with self._lock:
            return _hashring_get_stats(self._handle)

    @staticmethod
    def hash_key(key: str) -> int:
        """Hash a key to a ketama-compatible 32-bit integer."""
        return _hashring_hash_key(key)


# ---------------------------------------------------------------------------
# Stampede Protection (XFetch algorithm)
# ---------------------------------------------------------------------------


def _pin_backend(backend: CacheAdapter) -> None:
    """Declare an adapter's backend process-lifetime when it may be pinned.

    An in-process ``LocMemCache`` is pinned with the adapter that holds it, and
    gets its per-thread fronts. A ``DatabaseCache`` owns a database handle,
    which rule two of :mod:`hyperdjango.immortal` keeps out of reach — the same
    line ``hyperdjango.cache._install_default_cache`` draws.
    """
    if isinstance(backend, LocMemCache):
        backend.pin_process_lifetime()


class StampedeProtection:
    """Cache with probabilistic early expiration to prevent thundering herd.

    Uses the XFetch algorithm: as a cached value approaches expiry, each
    request has an increasing probability of recomputing it. This spreads
    cache regeneration across multiple requests instead of all hitting at once.

    Usage:
        cache = StampedeProtection(backend=LocMemCache(), beta=1.0)
        cache.set("key", value, ttl=300, compute_time_ms=50)
        result = cache.get("key")  # May return None early to trigger recompute
    """

    def __init__(self, backend: CacheAdapter, beta: float = 1.0):
        self._backend = backend
        self.beta = beta  # Higher = more aggressive early expiry

    def pin_process_lifetime(self) -> None:
        """Declare this adapter the process's own: pinned, with its backend.

        An adapter a service builds at import is read by every request thread
        — ``self._backend`` on every get — a shared object whose attributes
        every thread takes a reference on unless it is pinned. Called by
        the code that owns the adapter for the life of the process, never by
        the constructor, so one a test builds and drops is freed. Idempotent.
        """
        immortal(self)
        _pin_backend(self._backend)

    @property
    def is_process_shared(self) -> bool:
        """Decided by the wrapped backend — this class only changes WHEN a
        value is treated as expired, never WHERE it is stored."""
        return self._backend.is_process_shared

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        """Get a cached value, with probabilistic early expiry.

        Returns None before actual expiry if XFetch decides this request
        should recompute the value (preventing stampede).
        """
        entry = self._backend.get(f"_xf:{key}")
        if entry is None:
            return default

        value, expires_at, compute_time = entry
        now = _now()

        if now >= expires_at:
            return default  # Actually expired

        # XFetch: probabilistic early expiry
        # P(recompute) = beta * compute_time * ln(random) + expires_at <= now
        remaining = expires_at - now
        if compute_time > 0 and remaining > 0:
            threshold = compute_time * self.beta * _log(random_unit() + 1e-10)
            if now - threshold >= expires_at:
                return default  # Trigger early recompute

        return value

    def set(
        self, key: str, value: JSONValue, ttl: int = 300, compute_time_ms: float = 0
    ):
        """Cache a value with stampede protection metadata.

        Args:
            compute_time_ms: How long it took to compute this value (in ms).
                Used by XFetch to scale early expiry probability.
        """
        expires_at = _now() + ttl
        compute_time = compute_time_ms / 1000.0  # Convert to seconds
        # Store as (value, expiry, compute_time) — the backend handles TTL
        self._backend.set(f"_xf:{key}", (value, expires_at, compute_time), ttl + 60)

    def delete(self, key: str) -> bool:
        return self._backend.delete(f"_xf:{key}")

    def clear(self):
        self._backend.clear()

    def has(self, key: str) -> bool:
        return self.get(key) is not None


# ---------------------------------------------------------------------------
# Two-Tier Cache (L1 local + L2 shared)
# ---------------------------------------------------------------------------

#: Backend label for the two-tier adapter's own operations. Its tiers count
#: their own work under their own backend labels, so `backend="twotier"` is the
#: rate a caller asked this cache for something, not a sum over the tiers.
TWOTIER_BACKEND = "twotier"


@dataclass(slots=True)
class _TierTally:
    """One thread's counts for one :class:`TwoTierCache`.

    Every get used to rebind a shared integer on the cache (``self._l1_hits
    += 1``): a write to an object every request thread holds, and a lossy one
    — two threads interleaving the read and the store drop a count. Each
    thread counts here instead, on a record no other thread writes, and
    ``get_stats`` sums the records — the query cache's ``_CacheTally`` shape,
    per cache.
    """

    l1_hits: int = 0
    l2_hits: int = 0
    misses: int = 0
    l2_errors: int = 0


#: This thread's tallies, one per TwoTierCache it has used: a plain dict only
#: this thread reads. It holds the cache, so a cache a thread has used lives as
#: long as that thread — bounded by the caches a process builds, the trade
#: ``time_bucket_cached`` makes for its tables.
_TIER_TALLY_SLOT: int = thread_slot("cache_adapters.two_tier_tallies")


class TwoTierCache:
    """Two-tier cache: fast L1 (in-process) + shared L2 (database).

    - L1: LocMemCache — sub-microsecond, process-local
    - L2: DatabaseCache — shared across servers, survives restarts

    On get: check L1 first, fall back to L2, promote to L1 on hit.
    On set: write L2, then L1 — L2 refuses a value it cannot hold before L1
    is touched.
    On delete: remove from L2, then from L1.

    A promotion never resurrects a value a write in this process replaced. A
    get that misses L1 reads L2 and then copies what it read into L1; a delete
    or set that lands between the read and the copy used to be undone by the
    copy — the old value went back into L1 and was served for ``l1_ttl``
    after the delete had returned. Every write bumps a write epoch AFTER its
    L2 step and BEFORE its L1 step, and a get promotes only when the epoch it
    read before its L2 read is still current: a write that could have made
    the L2 read stale has bumped it by then, and the write's own L1 step comes
    after the promotion it did not stop.

    L1 has a shorter TTL to limit staleness across processes.

    Whether this cache is process-shared is decided by L2, because L1 is a
    per-process copy of what L2 already holds. A subsystem that keeps a derived
    fact where its values live therefore keeps it in L2 — reading such a fact
    through L1 would put it back in one process's memory, which is exactly what
    asking L2 avoids.
    """

    def __init__(
        self,
        l1: CacheAdapter,
        l2: CacheAdapter,
        l1_ttl: int = 10,
        fail_silently: bool = False,
    ):
        self.l1 = l1  # Fast local cache (LocMemCache)
        self.l2 = l2  # Shared cache (DatabaseCache or any CacheAdapter)
        self.l1_ttl = l1_ttl  # L1 TTL (shorter = more consistent, longer = faster)
        self.fail_silently = (
            fail_silently  # When True, L2 exceptions log a warning and fall through
        )
        # Counted per thread (_TierTally) and summed by get_stats; a reset
        # records the sums as the new baseline instead of writing every tally.
        self._tallies: list[_TierTally] = []
        self._tallies_lock = threading.Lock()
        self._baseline = _TierTally()
        # Bumped by every write between its L2 and L1 steps (see the class
        # docstring). Writers bump under the lock so no bump is lost; a get
        # reads it bare, twice, on the L1-miss path only.
        self._write_epoch = 0
        self._write_epoch_lock = threading.Lock()
        # This adapter's own get()/set() are sync (they dispatch on the tier),
        # so a caller branching on _is_async must take the sync branch and use
        # aget()/aset() when it is in async code.
        self._is_async = False

    def pin_process_lifetime(self) -> None:
        """Declare this cache the process's own: pinned, with both tiers.

        As :meth:`StampedeProtection.pin_process_lifetime`: called by the code
        that owns the cache for the process, never by the constructor. The
        hit/miss counts are per thread (:class:`_TierTally`). Idempotent.
        """
        immortal(self)
        immortal(self._write_epoch_lock)
        immortal(self._tallies)
        immortal(self._tallies_lock)
        _pin_backend(self.l1)
        _pin_backend(self.l2)

    def _tally(self) -> _TierTally:
        """This thread's tally for this cache, made on its first use."""
        tallies = _tls_get(_TIER_TALLY_SLOT)
        if tallies is None:
            tallies = {}
            _tls_set(_TIER_TALLY_SLOT, tallies)
        else:
            tally = tallies.get(self)
            if tally is not None:
                return tally
        tally = _TierTally()
        with self._tallies_lock:
            self._tallies.append(tally)
        tallies[self] = tally
        return tally

    def _counts(self) -> _TierTally:
        """Every thread's counts since the last reset, summed."""
        total = _TierTally()
        for tally in self._tallies:
            total.l1_hits += tally.l1_hits
            total.l2_hits += tally.l2_hits
            total.misses += tally.misses
            total.l2_errors += tally.l2_errors
        base = self._baseline
        return _TierTally(
            l1_hits=total.l1_hits - base.l1_hits,
            l2_hits=total.l2_hits - base.l2_hits,
            misses=total.misses - base.misses,
            l2_errors=total.l2_errors - base.l2_errors,
        )

    def _reset_counts(self) -> None:
        """Start the counts over: the current sums become the baseline."""
        self._baseline = _TierTally()
        current = self._counts()
        self._baseline = current

    @property
    def is_process_shared(self) -> bool:
        """True when L2 is shared — L1 is only a local copy of L2's contents."""
        return self.l2.is_process_shared

    def _bump_write_epoch(self) -> None:
        with self._write_epoch_lock:
            self._write_epoch += 1

    def _promote(self, key: str, value: JSONValue, epoch: int) -> None:
        """Copy an L2 hit into L1 unless a write landed since it was read."""
        if self._write_epoch != epoch:
            return
        try:
            self.l1.set(key, value, self.l1_ttl)
        # blind-except: promoting an L2 hit into L1 is a best-effort optimization; a promotion failure must not fail a get that already holds a valid L2 result.
        except Exception as e:
            _logger.warning("TwoTierCache: L1 promote failed: {err}", err=e)

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        """Get from L1, fall back to L2, promote to L1 on L2 hit.

        If fail_silently=True and L2 raises, the exception is logged as a
        warning and the result is treated as a cache miss (returns default).
        Otherwise L2 exceptions propagate to the caller.
        """
        record_cache_op(TWOTIER_BACKEND, OP_GET)
        # Try L1. A miss is the sentinel, never None: None is a value a
        # caller can store, and reading it as a miss handed back `default`
        # for a key that holds None.
        result = self.l1.get(key, _CACHE_MISS)
        if result is not _CACHE_MISS:
            self._tally().l1_hits += 1
            return result

        # Try L2 — optionally catch errors
        epoch = self._write_epoch
        try:
            result = self.l2.get(key, _CACHE_MISS)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend error to a cache miss, and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 get({key!r}) failed, returning default: {err}",
                key=key,
                err=e,
            )
            self._tally().misses += 1
            return default

        if asyncio.iscoroutine(result):
            raise RuntimeError(
                "TwoTierCache.get() called with async L2 backend. "
                "Use await cache.aget() instead."
            )
        if result is not _CACHE_MISS:
            self._tally().l2_hits += 1
            self._promote(key, result, epoch)
            return result

        self._tally().misses += 1
        return default

    async def aget(self, key: str, default: JSONValue = None) -> JSONValue:
        """Async get — L1 is sync, L2 may be async.

        If fail_silently=True and L2 raises, logs a warning and falls through
        to default.
        """
        record_cache_op(TWOTIER_BACKEND, OP_GET)
        # Try L1 (always sync); a stored None is a hit (see get).
        result = self.l1.get(key, _CACHE_MISS)
        if result is not _CACHE_MISS:
            self._tally().l1_hits += 1
            return result

        # Try L2 (may be async for DatabaseCache)
        epoch = self._write_epoch
        try:
            if self.l2._is_async:
                result = await self.l2.get(key, _CACHE_MISS)
            else:
                result = self.l2.get(key, _CACHE_MISS)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend error to a cache miss, and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 aget({key!r}) failed, returning default: {err}",
                key=key,
                err=e,
            )
            self._tally().misses += 1
            return default

        if result is not _CACHE_MISS:
            self._tally().l2_hits += 1
            self._promote(key, result, epoch)
            return result

        self._tally().misses += 1
        return default

    def set(self, key: str, value: JSONValue, ttl: int | None = None):
        """Write to L2, then to L1.

        L2 is written FIRST because L2 decides which values this cache can
        hold: a ``DatabaseCache`` holds JSON's own values only and refuses any
        other (a Decimal, a datetime, NaN ...) with a ValueError or TypeError
        naming it. That refusal is the caller's error, not an L2 outage, so it
        propagates whatever ``fail_silently`` says and L1 is never written —
        writing L1 first left it answering the object for ``l1_ttl`` seconds
        while every other process, and this one after expiry, had nothing (or,
        before the refusal existed, the value's text).

        With fail_silently=True, any OTHER L2 write error is logged and does
        not propagate — L1 is still written, as a best-effort local copy.
        """
        if self.l2._is_async:
            # A sync call cannot run an async L2's write: the coroutine was
            # dropped unawaited, so L2 never saw the value — never refused it —
            # while L1 held it.
            raise RuntimeError(
                "TwoTierCache.set() called with async L2 backend. "
                "Use await cache.aset() instead."
            )
        record_cache_op(TWOTIER_BACKEND, OP_SET)
        try:
            self.l2.set(key, value, ttl)
        except TypeError, ValueError:
            # A refusal of the value itself — never degraded to best-effort.
            raise
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend write error to best-effort (L1 is still written), and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 set({key!r}) failed: {err}", key=key, err=e
            )
        self._bump_write_epoch()
        self.l1.set(key, value, self.l1_ttl)

    async def aset(self, key: str, value: JSONValue, ttl: int | None = None):
        """Async set — write to L2, then to L1.

        Same ordering, refusal and fail_silently semantics as set().
        """
        record_cache_op(TWOTIER_BACKEND, OP_SET)
        try:
            if self.l2._is_async:
                await self.l2.set(key, value, ttl)
            else:
                self.l2.set(key, value, ttl)
        except TypeError, ValueError:
            # A refusal of the value itself — never degraded to best-effort.
            raise
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend write error to best-effort (L1 is still written), and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 aset({key!r}) failed: {err}", key=key, err=e
            )
        self._bump_write_epoch()
        self.l1.set(key, value, self.l1_ttl)

    def delete(self, key: str) -> bool:
        """Remove from L2, then from L1.

        L2 first, then the write epoch, then L1: a concurrent get that read the
        old value from L2 before it was deleted either sees the bumped epoch and
        does not promote it, or promotes it before this L1 delete removes it
        (see the class docstring). Deleting L1 first left a window in which that
        get put the deleted value back into L1 for ``l1_ttl``.

        With fail_silently=True, L2 delete errors are logged but the method still
        returns based on the L1 result (L1 is the source of truth locally).
        """
        if self.l2._is_async:
            # The coroutine would be dropped unawaited: L1 would forget the key
            # while L2 — every other process's copy — kept serving it.
            raise RuntimeError(
                "TwoTierCache.delete() called with async L2 backend. "
                "Use await cache.adelete() instead."
            )
        record_cache_op(TWOTIER_BACKEND, OP_DELETE)
        try:
            r2 = self.l2.delete(key)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend delete error to best-effort (L1 is the local source of truth), and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 delete({key!r}) failed: {err}", key=key, err=e
            )
            r2 = False
        self._bump_write_epoch()
        r1 = self.l1.delete(key)
        return r1 or r2

    async def adelete(self, key: str) -> bool:
        """Async delete — L2 (possibly async), then the epoch, then L1.

        Same ordering and fail_silently semantics as :meth:`delete`.
        """
        record_cache_op(TWOTIER_BACKEND, OP_DELETE)
        try:
            if self.l2._is_async:
                r2 = await self.l2.delete(key)
            else:
                r2 = self.l2.delete(key)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend delete error to best-effort (L1 is still cleared), and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 adelete({key!r}) failed: {err}", key=key, err=e
            )
            r2 = False
        self._bump_write_epoch()
        r1 = self.l1.delete(key)
        return r1 or r2

    def clear(self):
        """Clear both tiers — L2 first, for the same reason as delete()."""
        if self.l2._is_async:
            # The coroutine would be dropped unawaited: L1 would be emptied
            # while L2 — every other process's copy — kept every entry.
            raise RuntimeError(
                "TwoTierCache.clear() called with async L2 backend. "
                "Use await cache.aclear() instead."
            )
        record_cache_op(TWOTIER_BACKEND, OP_CLEAR)
        try:
            self.l2.clear()
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend clear error to best-effort, and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning("TwoTierCache: L2 clear failed: {err}", err=e)
        self._bump_write_epoch()
        self.l1.clear()
        self._reset_counts()

    def has(self, key: str) -> bool:
        if self.l1.has(key):
            return True
        if self.l2._is_async:
            # An async L2 hands back a coroutine, which is truthy: every key
            # missing from L1 would read as present.
            raise RuntimeError(
                "TwoTierCache.has() called with async L2 backend. "
                "Use await cache.ahas() instead."
            )
        try:
            return self.l2.has(key)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend has() error to a negative result, and re-raises when the flag is off.
        except Exception as e:
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 has({key!r}) failed: {err}", key=key, err=e
            )
            return False

    async def ahas(self, key: str) -> bool:
        """Async spelling of :meth:`has` — L1 first, then L2 (possibly async)."""
        if self.l1.has(key):
            return True
        try:
            if self.l2._is_async:
                return bool(await self.l2.has(key))
            return self.l2.has(key)
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend has() error to a negative result, and re-raises when the flag is off.
        except Exception as e:
            if not self.fail_silently:
                raise
            _logger.warning(
                "TwoTierCache: L2 ahas({key!r}) failed: {err}", key=key, err=e
            )
            return False

    async def aclear(self) -> None:
        """Async spelling of :meth:`clear` — L2 first (possibly async), then the
        write epoch, then L1, for the same reason as :meth:`delete`."""
        record_cache_op(TWOTIER_BACKEND, OP_CLEAR)
        try:
            if self.l2._is_async:
                await self.l2.clear()
            else:
                self.l2.clear()
        # blind-except: L2 is a pluggable secondary tier; fail_silently intentionally degrades any L2 backend clear error to best-effort (L1 is already cleared), and re-raises when the flag is off.
        except Exception as e:
            self._tally().l2_errors += 1
            if not self.fail_silently:
                raise
            _logger.warning("TwoTierCache: L2 aclear failed: {err}", err=e)
        self._bump_write_epoch()
        self.l1.clear()
        self._reset_counts()

    # ── Shared monotonic counters ──────────────────────────────────────────
    #
    # Counters go straight to L2 in BOTH directions. Serving one from L1 would
    # answer from a per-process copy, which is the process-local answer these
    # counters exist to replace; caching one in L1 would hand that stale answer
    # to every later reader in this process for the L1 TTL.

    async def counter_incr(self, key: str, database: str) -> int:
        """Add one to a shared counter in L2 and return its new value."""
        return await self.l2.counter_incr(key, database)

    async def counter_read_many(self, keys: list[str]) -> dict[str, int]:
        """Read shared counters from L2 in one round trip."""
        return await self.l2.counter_read_many(keys)

    def get_stats(self) -> dict[str, int | float]:
        """Get two-tier cache statistics."""
        counts = self._counts()
        total = counts.l1_hits + counts.l2_hits + counts.misses
        return {
            "l1_hits": counts.l1_hits,
            "l2_hits": counts.l2_hits,
            "misses": counts.misses,
            "l2_errors": counts.l2_errors,
            "total_requests": total,
            "l1_hit_rate": counts.l1_hits / total if total else 0.0,
            "l2_hit_rate": counts.l2_hits / total if total else 0.0,
            "overall_hit_rate": (counts.l1_hits + counts.l2_hits) / total
            if total
            else 0.0,
        }


# ---------------------------------------------------------------------------
# Cache Middleware (full-page response caching)
# ---------------------------------------------------------------------------


class CacheMiddleware:
    """Full-page response caching middleware.

    Caches GET responses for configured TTL. Skips non-GET methods,
    authenticated users (if configured), and excluded paths.

    Usage:
        app.use(CacheMiddleware(cache, ttl=60, exclude=["/admin"]))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it keys on method, path and query and skips any "
            "response that sets a cookie, so it is correct wherever it sits."
        )
    )

    def __init__(
        self,
        cache: CacheAdapter,
        ttl: int = 60,
        exclude: list[str] | None = None,
        cache_authenticated: bool = False,
        vary_headers: list[str] | None = None,
    ):
        self.cache = cache
        self.ttl = ttl
        # Matched on a segment boundary: "/admin" excludes /admin/... and never
        # /administrator.
        self.exclude = PathPrefixes.of(exclude or (), what="CacheMiddleware exclude")
        self.cache_authenticated = cache_authenticated
        self.vary_headers = vary_headers or []

    async def __call__(self, request, call_next):
        # Only cache GET requests
        if request.method != "GET":
            return await call_next(request)

        # Skip excluded paths
        if self.exclude.matches(request.path):
            return await call_next(request)

        # Skip authenticated users unless explicitly allowed
        user = request.user
        if not self.cache_authenticated:
            if user is not None and user.is_authenticated:
                return await call_next(request)

        # Auth-state fail-safe (independent of middleware ordering): if the
        # request carries a session cookie but request.user is unresolved
        # (None) — e.g. CacheMiddleware is ordered OUTSIDE the auth middleware,
        # so auth has not run yet — we cannot prove the request is anonymous
        # (nor build a correct per-user key). Serving or storing a path-only
        # anonymous entry here would leak a logged-in user's personalized page
        # to everyone. Treat the request as uncacheable.
        if user is None and self._has_session_cookie(request):
            return await call_next(request)

        # Build cache key
        cache_key = self._make_key(request)

        # Check cache
        if self.cache._is_async:
            cached = await self.cache.get(cache_key)
        else:
            cached = self.cache.get(cache_key)

        if cached is not None:
            body, status, content_type = cached
            resp = (
                _Response.html(body, status=status)
                if "html" in content_type
                else _Response.text(body, status=status)
            )
            resp.headers["X-Cache"] = "HIT"
            return resp

        # Execute request
        response = await call_next(request)

        # Cache the response
        # dynamic-attr: response is the middleware chain's return value — a hyperdjango Response (.status) or a Django HttpResponse (.status_code); the status attribute name is not statically pinned
        status = getattr(response, "status", getattr(response, "status_code", 500))

        # Parse Cache-Control directives case-insensitively and
        # whitespace-tolerantly. Never cache a response the origin marked
        # private / no-cache / no-store.
        cc_value = response.headers.get("cache-control", "") or response.headers.get(
            "Cache-Control", ""
        )
        cc_directives = split_directive_names(cc_value)
        is_public = "public" in cc_directives
        no_store = bool(cc_directives & {"private", "no-cache", "no-store"})

        # Refuse to cache responses with `Vary: *` — the response is unique per
        # request, so caching it can leak content across users. Tokens are
        # stripped before comparison so " * " is still recognized.
        vary_value = response.headers.get("vary", "") or response.headers.get(
            "Vary", ""
        )
        # bounded: Vary is a RESPONSE header — one field name per header this
        # process decided the response varies on, not anything a client sent
        vary_tokens = [tok.strip() for tok in vary_value.split(",") if tok.strip()]
        # bounded: one pass over the field names of our own Vary header
        vary_star = any(tok == "*" for tok in vary_tokens)

        # The cache key (`_make_key`) only discriminates on `self.vary_headers`.
        # If the response declares it varies on some OTHER request header
        # (e.g. Accept-Language, Cookie, Accept-Encoding), two requests that
        # differ only in that header collide on one key — we'd serve the wrong
        # variant. Refuse to cache unless every declared Vary field is one we
        # already fold into the key. Authorization is always folded into the
        # key by `_make_key` (hashed) whenever present, so a response that
        # varies on Authorization is safely keyed per-token — hence it is a
        # covered field and never treated as uncovered.
        _covered = {h.lower() for h in self.vary_headers}
        _covered.add("authorization")
        # bounded: the same field names of our own Vary header
        vary_uncovered = any(tok.lower() not in _covered for tok in vary_tokens)

        # A response to a request that carried an Authorization header may be
        # user-specific. Unless it is explicitly public, it must vary on
        # Authorization (so a shared cache never serves one user's response to
        # another) and we do not store it in our own page cache.
        has_authorization = bool(
            request.headers.get("authorization") or request.headers.get("Authorization")
        )
        authz_sensitive = has_authorization and not is_public
        # bounded: the same field names of our own Vary header
        if authz_sensitive and not any(
            tok.lower() == "authorization" for tok in vary_tokens
        ):
            vary_tokens.append("Authorization")
            response.headers["Vary"] = ", ".join(vary_tokens)

        # A response that issues a cookie is per-client by construction: the
        # cookie value (session id, CSRF token) is minted for THIS client, and
        # the body almost always embeds it — a login form carries the same CSRF
        # token it just set. Storing that body under a path-only key hands
        # client A's token to every later client, breaking their form posts and
        # disclosing the token. We refuse unconditionally rather than only when
        # the origin declared `Vary: Cookie`: the response is per-client whether
        # or not it said so, and a request that happens to carry an unrelated
        # cookie must not open the hole either.
        sets_cookie = _response_sets_cookie(response)

        cacheable = (
            200 <= status < 300
            and not vary_star
            and not vary_uncovered
            and not no_store
            and not authz_sensitive
            and not sets_cookie
        )
        if cacheable:
            # dynamic-attr: response is the middleware chain's return value — a hyperdjango Response exposes .body; other response-like objects may not
            body = getattr(response, "body", b"")
            if isinstance(body, bytes):
                body = body.decode("utf-8", errors="replace")
            content_type = response.headers.get("content-type", "text/html")
            cache_data = (body, status, content_type)

            if self.cache._is_async:
                await self.cache.set(cache_key, cache_data, self.ttl)
            else:
                self.cache.set(cache_key, cache_data, self.ttl)

            response.headers["X-Cache"] = "MISS"

        return response

    def _make_key(self, request) -> str:
        """Build a cache key from request path + query string + vary headers + user.

        Includes user identity when cache_authenticated=True to prevent
        serving one user's cached page to another user.
        """
        parts = [request.path]
        qs = request.query_string
        if qs:
            parts.append(qs)
        for header in self.vary_headers:
            val = request.headers.get(header, "")
            if val:
                parts.append(f"{header}={val}")
        # Fold the Authorization request value into the key (hashed — never the
        # plaintext token) whenever present. This makes per-token caching of a
        # `Cache-Control: public` + `Vary: Authorization` response safe: each
        # bearer gets a distinct key, so one user's response can never be
        # cross-served to a different token under a path-only key.
        authz = request.headers.get("authorization") or request.headers.get(
            "Authorization"
        )
        if authz:
            ah = md5_hex(authz.encode())
            parts.append(f"authz={ah}")
        # Include user identity for authenticated caching
        if self.cache_authenticated:
            user = request.user
            if user is not None:
                uid = user.id
                if uid is not None:
                    parts.append(f"user={uid}")
        # INJECTIVE join (single authority): the untrusted components (path,
        # query_string, vary-header values) can all contain the separator, so a
        # plain "|".join let a crafted request FORGE the trust-bearing suffix —
        # an unauthenticated "/p?x=1|user=5" produced the SAME key as
        # authenticated user 5's "/p?x=1", cross-serving/poisoning their page.
        # injective_join length-prefixes each component so an embedded separator
        # is data, never a boundary.
        raw = injective_join(parts)
        if len(raw) > 200:
            h = md5_hex(raw.encode())
            return f"page:{h}"
        return f"page:{raw}"

    def _has_session_cookie(self, request) -> bool:
        """True if the request carries the configured session cookie.

        Signals a client that may be authenticated even though this middleware
        cannot see its resolved identity (request.user is None). The raw Cookie
        header is read by the one cookie parser (``native.parse_cookies``, what
        ``Request.cookies`` and the session middleware read), so a cookie this
        check sees is the cookie the session middleware resolves, and it does
        not depend on any request.cookies property being present.
        """
        cookie_header = request.headers.get("cookie") or request.headers.get(
            "Cookie", ""
        )
        if not cookie_header:
            return False
        return _get_setting("SESSION_COOKIE_NAME") in parse_cookies(cookie_header)


# ---------------------------------------------------------------------------
# Adapter Registry
# ---------------------------------------------------------------------------

_adapter_registry: Registry[str, type] = Registry(
    subject="cache adapter", call="register_adapter"
)


def register_adapter(name: str, adapter_class: type, *, replace: bool = False):
    """Register a custom cache adapter by name.

    Usage:
        register_adapter("custom", CustomAdapter)

    Duplicate policy: the same class under the same name is a no-op, and a
    different one under a bound name raises unless ``replace=True``.
    """
    _adapter_registry.register(name, adapter_class, replace=replace)


def get_adapter(name: str) -> type | None:
    """Get a registered cache adapter class by name."""
    return _adapter_registry.get(name)


def list_adapters() -> list[str]:
    """List all registered adapter names."""
    return _adapter_registry.names()
