"""The rate-limit tier cache is bounded and it expires.

Both tiered limiters cache the tier they resolved for a user, because resolving
one costs a join against the RBAC tables and a tier changes rarely. The map they
cached it in was a plain ``dict[int, str]`` with no ceiling and no lifetime:

  - unbounded — a process serving a large user base held one entry for every
    user id it had ever seen, for the life of the process, in a number no
    operator could observe and no setting could cap. The in-memory bucket map
    two hundred lines away already had ``RATELIMIT_MAX_BUCKETS`` for exactly
    this reason; the tier map was the one that did not.
  - immortal — an entry written before a tier changed somewhere this process
    cannot see (a raw SQL update, an admin acting on another server) stood until
    a restart. The invalidation hooks cover writes made HERE; nothing covered
    the rest.

It is now ``TTLCache``, the platform's bounded expiring map and the same one the
organizations package's API-key caches take, sized by
``RATELIMIT_TIER_CACHE_MAX_ENTRIES`` and aged out by ``RATELIMIT_TIER_CACHE_TTL_SECONDS``.

This test proves, for both limiters: feeding far more distinct users than the
bound leaves the map at or under the bound rather than holding them all; an
entry stops being served once its TTL has passed (time is advanced, not slept);
and the invalidation path that the tier-change hooks drive still evicts one user
and still clears every user. The tier a limiter answers with is unchanged
throughout — a bounded cache that dropped an entry re-resolves it.

Reverting the cache to a plain dict fails the bound checks (the map holds every
user) and the expiry check (the stale tier is served forever).

Run: uv run hyper-test ratelimit_tier_cache_bounded
"""

# hyper-test: unit

import asyncio
from dataclasses import dataclass
from unittest.mock import patch

from hyperdjango.conf import DEFAULTS
from hyperdjango.ratelimit import (
    RuleBasedRateLimitMiddleware,
    TieredRateLimitMiddleware,
    _drop_cached_tiers,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.ttlcache import TTLCache

TIERS: dict[str, dict[str, int]] = {
    "free": {"max_requests": 10, "window": 60},
    "pro": {"max_requests": 100, "window": 60},
}

BOUND = 16


@dataclass
class FakeUser:
    id: int
    is_authenticated: bool = True


@dataclass
class FakeRequest:
    user: FakeUser
    client_ip: str = "127.0.0.1"
    path: str = "/"
    method: str = "GET"
    api_principal: object = None


@dataclass
class CountingDb:
    """Answers the tier query and counts how many times it was asked.

    The count is the observable that says whether the cache is being used: a
    repeat request for a cached user must not reach the database again.
    """

    tier: str = "pro"
    calls: int = 0

    async def query_one(self, sql: str, *params: object) -> dict[str, str]:
        self.calls += 1
        return {"rate_limit_tier": self.tier}


def _entries(
    middleware: TieredRateLimitMiddleware | RuleBasedRateLimitMiddleware,
) -> dict[int, object]:
    """The live map of cached tiers, whatever holds it.

    A ``TTLCache`` keeps it in ``_entries``; a plain dict IS it. The detector
    has to read whichever the limiter actually uses, or reverting the fix would
    make it raise instead of reporting the checks it exists to report.
    """
    cache = middleware._tier_cache
    if isinstance(cache, TTLCache):
        return cache._entries
    return cache


async def _resolve(middleware, user_id: int) -> str:
    return await middleware.get_user_tier(FakeRequest(user=FakeUser(id=user_id)))


async def test_the_map_cannot_grow_past_its_bound(label: str, middleware) -> None:
    db = middleware.db
    overflow = BOUND * 6
    for user_id in range(overflow):
        tier = await _resolve(middleware, user_id)
        if tier != "pro":
            check(f"{label}.bound.every user still resolves its real tier", False, tier)
            return
    check(f"{label}.bound.every user still resolves its real tier", True, "")
    check(
        f"{label}.bound.the map holds at most the configured bound",
        len(_entries(middleware)) <= BOUND,
        f"{len(_entries(middleware))} entries after {overflow} distinct users",
    )
    check(
        f"{label}.bound.and it is actually caching, not simply dropping everything",
        db.calls < overflow * 2,
        f"{db.calls} queries for {overflow} resolutions",
    )


async def test_an_entry_stops_being_served_once_its_ttl_passes(
    label: str, middleware, clock: list[float]
) -> None:
    db = middleware.db
    db.tier = "pro"
    first = await _resolve(middleware, 9001)
    before = db.calls
    again = await _resolve(middleware, 9001)
    check(
        f"{label}.ttl.inside the lifetime the cached tier is reused",
        first == "pro" and again == "pro" and db.calls == before,
        f"{first} / {again} / {db.calls - before} extra queries",
    )

    # The tier changes somewhere this process cannot see — no signal, no hook.
    db.tier = "free"
    still = await _resolve(middleware, 9001)
    check(
        f"{label}.ttl.and an outside change is not noticed while it lasts",
        still == "pro",
        still,
    )

    clock[0] += float(DEFAULTS["RATELIMIT_TIER_CACHE_TTL_SECONDS"]) + 1.0
    after = await _resolve(middleware, 9001)
    check(
        f"{label}.ttl.past the lifetime the outside change is picked up",
        after == "free",
        after,
    )


async def test_invalidation_still_evicts(label: str, middleware) -> None:
    await _resolve(middleware, 1)
    await _resolve(middleware, 2)
    check(
        f"{label}.invalidate.both users are cached to begin with",
        1 in _entries(middleware) and 2 in _entries(middleware),
        repr(sorted(_entries(middleware))),
    )

    middleware.clear_tier_cache(user_id=1)
    check(
        f"{label}.invalidate.one user is dropped and the other is not",
        1 not in _entries(middleware) and 2 in _entries(middleware),
        repr(sorted(_entries(middleware))),
    )

    await _resolve(middleware, 1)
    middleware.clear_tier_cache()
    check(
        f"{label}.invalidate.clearing every user empties the map",
        len(_entries(middleware)) == 0,
        repr(sorted(_entries(middleware))),
    )


async def test_the_registered_fanout_reaches_the_bounded_map(
    label: str, middleware
) -> None:
    """The hook the tier-change signals drive calls clear_tier_cache on each
    live limiter. It has to keep working against the new map."""
    await _resolve(middleware, 4242)
    _drop_cached_tiers(4242)
    check(
        f"{label}.fanout.a tier-change notification evicts that user",
        4242 not in _entries(middleware),
        repr(sorted(_entries(middleware))),
    )

    await _resolve(middleware, 4243)
    _drop_cached_tiers(None)
    check(
        f"{label}.fanout.and a group-wide notification evicts everyone",
        len(_entries(middleware)) == 0,
        repr(sorted(_entries(middleware))),
    )


def _install_test_clock(middleware, clock: list[float]) -> None:
    """Swap the cache for an identical one reading a clock this test advances.

    Same construction the middleware performs, with the one injectable the cache
    exposes for exactly this: proving expiry without sleeping out a real
    five-minute TTL. A limiter whose map has no notion of time is left exactly
    as it is, so the expiry checks below judge it rather than a substitute.
    """
    if not isinstance(middleware._tier_cache, TTLCache):
        return
    middleware._tier_cache = TTLCache(
        ttl=float(DEFAULTS["RATELIMIT_TIER_CACHE_TTL_SECONDS"]),
        max_entries=BOUND,
        clock=lambda: clock[0],
    )


async def run_tests() -> None:
    bounds = {
        "RATELIMIT_TIER_CACHE_MAX_ENTRIES": BOUND,
        "RATELIMIT_TIER_CACHE_TTL_SECONDS": DEFAULTS[
            "RATELIMIT_TIER_CACHE_TTL_SECONDS"
        ],
    }
    for label, cls in (
        ("tiered", TieredRateLimitMiddleware),
        ("rule_based", RuleBasedRateLimitMiddleware),
    ):
        print(f"\n── {label} ──")
        with patch.dict(DEFAULTS, bounds):
            middleware = cls(tiers=TIERS, default_tier="free", db=CountingDb())
        await test_the_map_cannot_grow_past_its_bound(label, middleware)

        clock = [1000.0]
        _install_test_clock(middleware, clock)
        await test_an_entry_stops_being_served_once_its_ttl_passes(
            label, middleware, clock
        )
        middleware.clear_tier_cache()
        await test_invalidation_still_evicts(label, middleware)
        await test_the_registered_fanout_reaches_the_bounded_map(label, middleware)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
