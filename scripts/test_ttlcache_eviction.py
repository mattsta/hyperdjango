"""
TTLCache: the cap is not a cliff, and it evicts what traffic is not using.

Two defects in the same primitive, both felt hardest at the scale where the
cache matters most.

The cap. Every store past ``max_entries`` ran an unconditional scan of the whole
map to list its expired entries, then evicted in first-seen order — while
holding the lock every concurrent store queues on. At the 4096-entry cap the
organization API-key cache ships with, that scan cost 93 us per store; at 16384
it cost 381 us. Reclaiming now walks only the expired PREFIX of the map (store
order is expiry order: one TTL, one monotonic clock) and only when the earliest
expiry has actually passed, so store cost stops growing with the size of the
map.

The order. Eviction was insertion-ordered, so a burst of cold keys evicted the
hot ones: the busiest integration lost its cache entry to traffic that would
never come back, and every subsequent request paid the database round trip it
was caching. Reading an entry now marks it, and a marked entry is passed over
once by the eviction walk, so the keys traffic keeps touching outlive the flood.

The plan cache. ``orgs.plans._PLAN_CACHE`` — read by the rate-limit tier
resolver on every request of every organization — had no cap at all: one entry
per organization the process had ever served, unbounded in a size no operator
could set. It is capped now, which is only safe because of the two fixes above.

What this proves: a key that is read stays cached across a burst that is orders
of magnitude larger than the cap; the map never exceeds its cap; store cost is
flat in the cap and in the map size rather than linear in it; the plan cache
stops growing; and TTL, invalidation and build semantics are unchanged.

Reverting the eviction order fails the survival checks, reverting the prefix
reclaim fails the scaling checks, and removing the plan cache's cap fails the
bounded-growth check.

# hyper-test: unit
"""

import asyncio
import os
import statistics
import time
from dataclasses import dataclass

from hyperdjango.orgs.models import SubscriptionState
from hyperdjango.orgs.plans import (
    _PLAN_CACHE,
    _PLAN_CACHE_MAX_ENTRIES,
    _SubSnapshot,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.ttlcache import TTLCache

# Cost bounds. Both are CPU time (``process_time_ns``), so a descheduled test
# process does not read as a slow cache, and both sit an order of magnitude
# above what the fixed code costs and well below what the scanning code cost:
# a store at a 16384-entry cap measured 365 us before and ~2 us after, and the
# one store that reclaims an entry from a 50,000-entry map measured 1.78 ms
# before and a few microseconds after. A ratio between two microsecond-scale
# measurements is noise; an absolute ceiling at this distance is not.
_CAP_STORE_BOUND_NS = 50_000
_RECLAIM_STORE_BOUND_NS = 150_000
# The full suite runs files concurrently, so the machine is contended and every
# measurement is slower. Relax rather than measure something meaningless.
_LOAD_FACTOR = 3.0 if os.environ.get("HYPER_TEST_PARALLEL") == "1" else 1.0
_TIMING_REPS = 5

VALUE = object()


@dataclass(slots=True)
class _Clock:
    """A hand-advanced monotonic clock, so TTL behaviour is decided rather than
    waited out."""

    now: float = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _fill(cache: TTLCache[str, object], keys) -> None:
    for key in keys:
        await cache.get(key, lambda: VALUE)


async def _median_store_ns(
    cache: TTLCache[str, object], start: int, iters: int
) -> float:
    """Median CPU nanoseconds for one store into an already-full ``cache``."""
    counter = [start]

    async def batch(n: int) -> None:
        for _ in range(n):
            counter[0] += 1
            await cache.get(f"k{counter[0]:08d}", lambda: VALUE)

    await batch(200)  # warm
    samples = []
    for _ in range(_TIMING_REPS):
        t0 = time.process_time_ns()
        await batch(iters)
        samples.append((time.process_time_ns() - t0) / iters)
    return statistics.median(samples)


# ---------------------------------------------------------------------------
# Recency
# ---------------------------------------------------------------------------


async def _hot_key_survives_burst() -> tuple[bool, str]:
    """A key that is read during a burst of cold keys stays cached."""
    builds = {"hot": 0}

    def build_hot() -> object:
        builds["hot"] += 1
        return VALUE

    cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=4096)
    await cache.get("HOT", build_hot)
    for i in range(5000):
        await cache.get(f"cold{i:06d}", lambda: VALUE)
        if i % 8 == 0:
            await cache.get("HOT", build_hot)
    await cache.get("HOT", build_hot)
    return builds[
        "hot"
    ] == 1, f"HOT rebuilt {builds['hot'] - 1} time(s) during the burst"


async def _hot_key_survives_burst_many() -> tuple[bool, str]:
    """The same, for a working set of hot keys rather than one."""
    hot = [f"hot{i}" for i in range(64)]
    builds = {"n": 0}

    def build() -> object:
        builds["n"] += 1
        return VALUE

    cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=1024)
    for key in hot:
        await cache.get(key, build)
    for i in range(20_000):
        await cache.get(f"cold{i:06d}", lambda: VALUE)
        await cache.get(hot[i % len(hot)], build)
    return builds["n"] == len(hot), (
        f"{builds['n'] - len(hot)} rebuild(s) of a continuously-read working set"
    )


async def _unread_key_is_evicted() -> tuple[bool, str]:
    """The flip side: a key nothing reads does NOT survive, so the cap holds."""
    cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=256)
    await cache.get("COLD", lambda: VALUE)
    for i in range(1000):
        await cache.get(f"x{i:06d}", lambda: VALUE)
    return "COLD" not in cache._entries, "an unread key survived 1000 newer keys"


async def _cap_is_never_exceeded() -> tuple[bool, str]:
    """The map stays within the cap through a mixed read/write burst."""
    cap = 512
    cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=cap)
    worst = 0
    for i in range(6000):
        await cache.get(f"k{i:06d}", lambda: VALUE)
        if i % 3 == 0:
            await cache.get(f"k{i // 2:06d}", lambda: VALUE)
        worst = max(worst, len(cache._entries))
    return worst <= cap, f"map reached {worst} entries with a cap of {cap}"


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


async def _store_cost_flat_in_cap() -> tuple[bool, str]:
    """Store cost at the cap must not grow with the cap."""
    costs = {}
    for cap in (1024, 16384):
        cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=cap)
        await _fill(cache, (f"k{i:08d}" for i in range(cap)))
        costs[cap] = await _median_store_ns(cache, cap, 2000)
    bound = _CAP_STORE_BOUND_NS * _LOAD_FACTOR
    return costs[16384] < bound, (
        f"1024-cap {costs[1024]:,.0f} ns/store, 16384-cap {costs[16384]:,.0f} ns/store "
        f"(bound {bound:,.0f} ns)"
    )


async def _unlucky_store_ns(size: int, reps: int) -> float:
    """Median nanoseconds for the ONE store that finds an entry to reclaim.

    The map is built with staggered expiries and then aged to just past the
    oldest entry's, so exactly one entry of ``size`` can be reclaimed. That is
    the request an uncapped cache makes pay for the whole map: it is the store
    that carries the reclaim, and it holds the lock every concurrent store
    queues behind. Amortizing it away across a batch would hide it."""
    samples = []
    for _ in range(reps):
        clock = _Clock()
        cache: TTLCache[str, object] = TTLCache(ttl=300.0, clock=clock)
        for i in range(size):
            await cache.get(f"k{i:08d}", lambda: VALUE)
            clock.advance(0.001)
        clock.now = 1_000.0 + 300.0 + 0.0005
        t0 = time.process_time_ns()
        await cache.get("probe", lambda: VALUE)
        samples.append(float(time.process_time_ns() - t0))
    return statistics.median(samples)


async def _store_cost_flat_in_map_size() -> tuple[bool, str]:
    """An uncapped cache with one expired entry must not scan the whole map."""
    costs = {
        size: await _unlucky_store_ns(size, _TIMING_REPS) for size in (2_000, 50_000)
    }
    bound = _RECLAIM_STORE_BOUND_NS * _LOAD_FACTOR
    return costs[50_000] < bound, (
        f"2k entries {costs[2_000]:,.0f} ns for the reclaiming store, "
        f"50k entries {costs[50_000]:,.0f} ns (bound {bound:,.0f} ns)"
    )


# ---------------------------------------------------------------------------
# Semantics that must not have changed
# ---------------------------------------------------------------------------


async def _ttl_semantics() -> tuple[bool, str]:
    builds = {"n": 0}

    def build() -> object:
        builds["n"] += 1
        return VALUE

    clock = _Clock()
    cache: TTLCache[str, object] = TTLCache(ttl=10.0, clock=clock)
    await cache.get("k", build)
    await cache.get("k", build)
    if builds["n"] != 1:
        return False, f"a hit inside the TTL rebuilt ({builds['n']} builds)"
    clock.advance(10.5)
    await cache.get("k", build)
    if builds["n"] != 2:
        return False, f"an expired entry was served ({builds['n']} builds)"
    return True, ""


async def _expired_entries_are_reclaimed() -> tuple[bool, str]:
    """Keys that never come back do not accumulate in an uncapped cache."""
    clock = _Clock()
    cache: TTLCache[str, object] = TTLCache(ttl=10.0, clock=clock)
    for i in range(500):
        await cache.get(f"gone{i}", lambda: VALUE)
    clock.advance(11.0)
    await cache.get("fresh", lambda: VALUE)
    return len(cache._entries) == 1, (
        f"{len(cache._entries)} entries left after 500 expired and one store"
    )


async def _invalidate_during_build_not_cached() -> tuple[bool, str]:
    cache: TTLCache[str, int] = TTLCache(ttl=300.0)
    builds = {"n": 0}

    async def build() -> int:
        builds["n"] += 1
        cache.invalidate("k")
        return builds["n"]

    first = await cache.get("k", build)
    second = await cache.get("k", build)
    return (first, second) == (1, 2), (
        f"a result built across an invalidate was cached: {first}, {second}"
    )


async def _invalidate_all_clears() -> tuple[bool, str]:
    cache: TTLCache[str, object] = TTLCache(ttl=300.0, max_entries=64)
    for i in range(32):
        await cache.get(f"k{i}", lambda: VALUE)
    cache.invalidate()
    if cache._entries:
        return False, f"{len(cache._entries)} entries survived a full invalidate"
    await cache.get("k0", lambda: VALUE)
    return len(cache._entries) == 1, "the cache did not restart cleanly"


def _degenerate_caps_refused() -> tuple[bool, str]:
    """A cap below one is a cache that can hold nothing — refuse it loudly."""
    for bad in (0, -1):
        try:
            TTLCache(ttl=10.0, max_entries=bad)
        except ValueError:
            continue
        return False, f"max_entries={bad} was accepted"
    return True, ""


# ---------------------------------------------------------------------------
# The plan cache
# ---------------------------------------------------------------------------


async def _plan_cache_is_bounded() -> tuple[bool, str]:
    """The module-global plan cache stops growing at its documented ceiling."""
    if _PLAN_CACHE._max_entries != _PLAN_CACHE_MAX_ENTRIES:
        return False, f"plan cache cap is {_PLAN_CACHE._max_entries!r}"
    snapshot = _SubSnapshot(
        plan="free", state=SubscriptionState.ACTIVE, seats=1, exists=True
    )
    try:
        for org_id in range(_PLAN_CACHE_MAX_ENTRIES + 2_000):
            await _PLAN_CACHE.get(org_id, lambda: snapshot)
        held = len(_PLAN_CACHE._entries)
    finally:
        _PLAN_CACHE.invalidate()
    return held <= _PLAN_CACHE_MAX_ENTRIES, (
        f"{held:,} entries held for {_PLAN_CACHE_MAX_ENTRIES + 2_000:,} organizations"
    )


_ASYNC_CASES = (
    ("a read key survives a 5000-key cold burst", _hot_key_survives_burst),
    (
        "a read working set survives a 20000-key cold burst",
        _hot_key_survives_burst_many,
    ),
    ("an unread key is evicted", _unread_key_is_evicted),
    ("the cap is never exceeded", _cap_is_never_exceeded),
    ("TTL expiry and reuse unchanged", _ttl_semantics),
    ("expired entries are reclaimed", _expired_entries_are_reclaimed),
    ("invalidate during build is not cached", _invalidate_during_build_not_cached),
    ("invalidate() clears the whole map", _invalidate_all_clears),
    ("the plan cache is bounded", _plan_cache_is_bounded),
    ("store cost is flat in the cap", _store_cost_flat_in_cap),
    ("store cost is flat in the map size", _store_cost_flat_in_map_size),
)

_SYNC_CASES = (("a cap below one is refused", _degenerate_caps_refused),)


async def main() -> bool:
    print("\n-- TTLCache eviction, reclaiming and the plan cache cap --\n")
    for name, case in _ASYNC_CASES:
        ok, detail = await case()
        check(name, ok, detail)
    for name, sync_case in _SYNC_CASES:
        ok, detail = sync_case()
        check(name, ok, detail)
    return finish()


def _main() -> bool:
    return asyncio.run(main())


if __name__ == "__main__":
    run_main(_main)
