"""
Monotonic-clock TTL snapshot cache.

A tiny in-process cache for values that are expensive to build but tolerate a
few seconds of staleness: an identity's authorization grants, a resolved
config bundle, any per-key snapshot fetched behind a hot path. ``get(key,
build)`` returns a cached snapshot or awaits the builder on a miss; the entry
expires ``ttl`` seconds later, bounding how long a change (e.g. a revoked
grant) takes to propagate.

Free-threading (3.14t): a plain dict of immutable-by-convention entry objects,
replaced whole. A racing reader sees either the old snapshot or the new one,
never a partial entry, and never a torn ``(expiry, value)`` pair — a stored
entry is fully built before the single dict assignment that publishes it, and
is never mutated afterwards except for the one-bit ``read`` flag, which only
feeds eviction. By default two concurrent misses for the same key may both
build; each stores a complete, self-consistent snapshot and the last writer
wins, which is harmless for cheap snapshot data. Hits take no lock.

Single-flight (``single_flight=True``): for a builder expensive enough that
a burst of misses must not multiply it — a page an unauthenticated caller can
ask for, whose key turns over on a clock boundary so every thread of every
worker misses at once — the first miss of a key builds and every concurrent
miss of that key awaits its result instead of building again. The one build
is published as a :class:`concurrent.futures.Future` under the lock; a waiter
on any thread and any event loop awaits it through
:func:`asyncio.wrap_future`, and a build that raises hands every waiter the
same exception (nothing is cached). One build per key at a time, so the
builds a burst can cause are bounded by the number of distinct keys.

Invalidation-vs-build safety: a build may take a while, and an ``invalidate()``
can fire while it runs (e.g. a grant is revoked mid-rebuild). Storing the
already-stale snapshot afterwards would silently undo that invalidation for a
full TTL. A monotonically-increasing generation counter — bumped by every
``invalidate()`` — is captured before the build and re-checked before the store;
if it moved, the snapshot is returned to the caller but NOT cached, so the next
``get`` rebuilds against current data. The counter bump, the store decision, and
every map mutation are serialized by one lock so the check-then-store is atomic
under free-threading.

Reclaiming: expired entries left behind by keys that never come back would leak
memory forever. Every entry is stamped with the same ``ttl`` from a monotonic
clock and stored in store order, so the expired ones form a PREFIX of the map:
a store reclaims by popping from the front until it meets a live entry, which
costs one dict delete per entry actually reclaimed instead of a scan of the
whole map. The earliest expiry is tracked, so a store whose map holds nothing
expired does no reclaiming work at all.

Eviction: an optional ``max_entries`` hard cap bounds the map so a burst of
distinct keys can't grow it without bound. Eviction is recency-aware — reading
an entry marks it, and a marked entry passed over by the eviction walk is given
one second chance (mark cleared, moved to the back) instead of being dropped —
so a key that traffic keeps touching outlives a flood of cold keys that will
never be seen again. The walk stops as soon as the map is back within the cap,
so the usual one-entry overflow touches a handful of entries, not all of them.

The clock is ``time.monotonic()`` so expiry is immune to wall-clock jumps; it is
injectable (``clock=``) so expiry can be exercised by advancing time instead of
waiting for it.
"""

import asyncio
import inspect
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass

from hyperdjango.immortal import pin_class
from hyperdjango.telemetry.metrics import CounterVec

# The "no entry can have expired yet" sentinel for an empty map: no monotonic
# clock reading ever reaches it, so the reclaim gate simply never opens.
_NEVER: float = float("inf")

# What expiry_of answers for a key with no entry: earlier than every clock
# reading, so it is already past.
_EXPIRED: float = float("-inf")


@dataclass(slots=True)
class _Entry[V]:
    """One cached snapshot: when it expires, the value, and whether it has been
    read since the eviction walk last passed it.

    ``read`` is the only field that changes after the entry is published, and
    only ever False→True (by a reader) or True→False (by the eviction walk,
    under the lock). A lost update costs an entry one second chance and nothing
    else, which is why the read path can set it without taking the lock.
    """

    expiry: float
    value: V
    read: bool = False


pin_class(_Entry)


pin_class(_Entry)


class TTLCache[K, V]:
    """TTL cache of ``V`` snapshots keyed by a hashable ``K``.

    Optionally records hit/miss to a ``CounterVec``: pass ``counter`` plus the
    label-value tuples to increment on hit and miss (ordered to match the
    counter's declared labels — same contract as ``CounterVec.inc_tuple``).

    ``max_entries`` (optional) caps the number of live entries; when a store
    would exceed it, entries are evicted in store order, skipping (once) any
    entry that has been read since the last walk passed it.

    Constraints (by design, not bugs):
      - An entry's expiry is stamped from the ``now`` captured BEFORE the build
        runs, so the effective cached lifetime is ``ttl`` minus the build's own
        duration. A builder that takes longer than ``ttl`` produces an entry
        that is already expired on store — it is returned to the caller but the
        next ``get`` always rebuilds (nothing is ever served from cache).
      - The invalidation generation counter is GLOBAL, not per-key: any
        ``invalidate()`` (even for a different key, or the whole map) that fires
        while other builds are in flight suppresses caching of ALL of those
        in-flight results. They are returned to their callers but not stored;
        the next ``get`` for each rebuilds. This is deliberately conservative —
        it never serves data that an invalidation may have staled.
      - Eviction approximates least-recently-used rather than implementing it:
        one second chance per entry, no per-read reordering. A read does not
        move an entry, it only marks it, so hits stay lock-free.
      - An entry given a second chance moves to the back of the map carrying its
        original expiry, so it may sit behind younger entries that expire later.
        Prefix reclaiming stops at it rather than past it; the entry is dropped
        when the eviction walk next reaches it, or when it becomes the front.
        Only a capped cache reorders, so an uncapped one reclaims exactly.

    ``clock`` is the time source every expiry decision is read from (default
    ``time.monotonic``). It exists so a caller proving TTL behaviour — "the
    entry is reused inside its TTL and rebuilt after it" — can ADVANCE time
    rather than sleep out a real TTL, which is what makes such a check depend
    on how fast and how loaded the machine is. Production passes nothing.
    """

    def __init__(
        self,
        ttl: float,
        *,
        counter: CounterVec | None = None,
        hit_values: tuple[str, ...] = ("hit",),
        miss_values: tuple[str, ...] = ("miss",),
        max_entries: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        single_flight: bool = False,
    ):
        # A non-positive TTL is never valid: every stored entry would be born
        # already-expired (or expire in the past), so the cache would never
        # serve a hit and each get would rebuild. Fail loudly at construction
        # rather than silently degrade to a no-op cache.
        if ttl <= 0:
            raise ValueError(f"ttl must be > 0, got {ttl!r}")
        # A cap of zero (or less) would evict every entry as soon as it is
        # stored — the same silently-useless cache, by another route.
        if max_entries is not None and max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries!r}")
        self._ttl = ttl
        self._clock = clock
        self._counter = counter
        self._hit_values = hit_values
        self._miss_values = miss_values
        self._max_entries = max_entries
        self._entries: dict[K, _Entry[V]] = {}
        # Bumped by every invalidate(); captured before a build and re-checked
        # before the store so an invalidation that races a build wins.
        self._generation = 0
        # Serializes the generation bump, the store decision, and all map
        # mutations so check-then-store is atomic under free-threading.
        self._lock = threading.Lock()
        # The soonest expiry in the map: while the clock is below it nothing can
        # have expired, so a store skips reclaiming entirely. Kept exact by the
        # reclaim walk; an eviction that removes the front entry may leave it
        # pessimistically early, which costs one reclaim call that finds the map
        # already clean and re-reads the true front.
        self._earliest_expiry: float = _NEVER
        self._single_flight = single_flight
        # The build in flight per key (single_flight only), under _lock.
        self._building: dict[K, Future[V]] = {}
        self._waiting = 0

    def waiting(self) -> int:
        """How many callers are awaiting another caller's build right now
        (``single_flight`` only; always 0 otherwise)."""
        with self._lock:
            return self._waiting

    def invalidate(self, key: K | None = None) -> None:
        """Drop one key, or (``key=None``) clear the whole map so the next
        ``get`` for every key rebuilds.

        Bumps the generation counter so any build in flight — which may have
        already read now-stale data — will NOT store its result, keeping a
        revocation from being silently undone for up to one TTL."""
        with self._lock:
            self._generation += 1
            if key is None:
                self._entries = {}
                self._earliest_expiry = _NEVER
            else:
                self._entries.pop(key, None)

    def _sweep_expired(self, now: float) -> None:
        """Drop expired entries from the front of the map, stopping at the first
        live one, and leave ``_earliest_expiry`` exact. Caller holds the lock.

        Store order is expiry order (one TTL, one monotonic clock), so the
        expired entries are a prefix: this costs one delete per entry actually
        reclaimed rather than a scan of every entry in the map."""
        entries = self._entries
        expired: list[K] = []
        # One walk, stopping at the first live entry, so the map beyond the
        # expired prefix is never touched. The keys are collected rather than
        # deleted in place because deleting during iteration invalidates it.
        for key, entry in entries.items():
            if entry.expiry > now:
                self._earliest_expiry = entry.expiry
                break
            expired.append(key)
        else:
            self._earliest_expiry = _NEVER
        for key in expired:
            del entries[key]

    def _evict_to_cap(self, now: float, cap: int) -> None:
        """Bring the map back within ``cap`` entries. Caller holds the lock.

        Walks in store order. An entry that has been read since the last walk
        passed it is given one second chance — its mark is cleared and it moves
        to the back — so the keys traffic actually uses survive a burst of cold
        keys, which first-seen eviction would have let displace them. Expired
        entries met on the way are reclaimed. The walk stops as soon as the map
        is within the cap; the trailing loop only runs in the degenerate case
        where every entry was marked, and then evicts from the front of the map
        the walk has just un-marked."""
        entries = self._entries
        need = len(entries) - cap
        doomed: list[K] = []
        requeue: list[K] = []
        for key, entry in entries.items():
            if len(doomed) >= need:
                break
            if entry.expiry <= now or not entry.read:
                doomed.append(key)
            else:
                entry.read = False
                requeue.append(key)
        for key in doomed:
            del entries[key]
        for key in requeue:
            entries[key] = entries.pop(key)
        while len(entries) > cap:
            del entries[next(iter(entries))]

    def peek(self, key: K) -> V | None:
        """The cached snapshot for ``key`` if it is live, else None — no build.

        The hit half of :meth:`get`, synchronously: the same expiry test, the
        same second-chance mark and the same hit count, and none of the
        coroutine a caller has to allocate and drive to reach :meth:`get`'s
        hit. A miss is NOT counted here — the caller follows a None with
        :meth:`get`, which counts it — so a peek-then-get pair counts exactly
        what one ``get`` would have.

        None means "not cached". A cache whose values can themselves be None
        cannot tell the two apart through this method, and uses :meth:`get`.
        """
        entry = self._entries.get(key)
        if entry is None or entry.expiry <= self._clock():
            return None
        if not entry.read:
            entry.read = True
        if self._counter is not None:
            self._counter.inc_tuple(self._hit_values)
        return entry.value

    def expiry_of(self, key: K) -> float:
        """When the entry for ``key`` expires, on this cache's clock.

        Negative infinity when nothing is cached for it, so a caller keeping a
        derived copy of an entry — which must not outlive the entry it was
        derived from — can take the minimum of several and compare it with
        ``now`` without a special case.
        """
        entry = self._entries.get(key)
        return _EXPIRED if entry is None else entry.expiry

    async def get(self, key: K, build: Callable[[], Awaitable[V] | V]) -> V:
        """Return the cached snapshot for ``key`` if it is still within its TTL,
        otherwise call ``build`` (awaiting it if it returns a coroutine), cache
        the result, and return it.

        If an ``invalidate()`` fires between the miss and the store, the freshly
        built value is returned to this caller but not cached — the next ``get``
        rebuilds against current data."""
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and entry.expiry > now:
            # Mark the entry so the eviction walk gives it a second chance.
            # Written only when it would change, so a hot key's repeat hits are
            # pure reads.
            if not entry.read:
                entry.read = True
            if self._counter is not None:
                self._counter.inc_tuple(self._hit_values)
            return entry.value
        if self._counter is not None:
            self._counter.inc_tuple(self._miss_values)
        if not self._single_flight:
            return await self._build_and_store(key, build, now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.expiry > now:
                # Stored by a build that finished between the lock-free
                # read above and this one.
                return entry.value
            pending = self._building.get(key)
            owner = pending is None
            if owner:
                pending = self._building[key] = Future()
            else:
                self._waiting += 1
        if not owner:
            try:
                return await asyncio.wrap_future(pending)
            finally:
                with self._lock:
                    self._waiting -= 1
        try:
            value = await self._build_and_store(key, build, now)
        except BaseException as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._building.pop(key, None)
        pending.set_result(value)
        return value

    async def _build_and_store(
        self, key: K, build: Callable[[], Awaitable[V] | V], now: float
    ) -> V:
        """Build ``key``'s snapshot and store it — unless an invalidation
        fired meanwhile (returned, not stored)."""
        # Capture the generation BEFORE building so the window fully covers the
        # builder's read of the underlying data.
        with self._lock:
            gen = self._generation
        built = build()
        value: V = await built if inspect.isawaitable(built) else built
        with self._lock:
            if self._generation != gen:
                # An invalidate() fired during the build — the snapshot may be
                # stale. Return it to this caller but do not cache it.
                return value
            # Reclaim expired entries, but only when the map can actually hold
            # one: below the earliest expiry there is nothing to find.
            if now >= self._earliest_expiry:
                self._sweep_expired(now)
            expiry = now + self._ttl
            # Re-storing a key keeps its ORIGINAL position in a dict, which
            # would leave a refreshed entry sitting at the front as if it were
            # the oldest. Drop it first so store order stays expiry order.
            self._entries.pop(key, None)
            self._entries[key] = _Entry(expiry, value)
            if expiry < self._earliest_expiry:
                self._earliest_expiry = expiry
            cap = self._max_entries
            if cap is not None and len(self._entries) > cap:
                self._evict_to_cap(now, cap)
        return value


pin_class(TTLCache)


pin_class(TTLCache)


# A hit reaches get/peek off the class and reads one entry; every store
# allocates one.
for _cache_class in (TTLCache, _Entry):
    pin_class(_cache_class)

del _cache_class
