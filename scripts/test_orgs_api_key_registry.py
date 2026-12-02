# hyper-test: unit
"""A middleware nothing can reach stops being notified, and stops being held.

OrgAPIKeyAuth keeps every live instance in a WeakValueDictionary so a
revocation can reach each one's cache, and so an instance that goes out of
scope — a test's, a replaced middleware stack's — takes its caches, its model
and its database connection with it. That is what the map was weak FOR.

It did not work. Each instance also registered its own bound method as a
session-invalidation hook, and a bound method holds a strong reference to the
instance it is bound to. The hook registry never dropped it, so no
OrgAPIKeyAuth was ever collected, the weak map never lost an entry, and both
the hook list and the registry grew by one per instance for the life of the
process. Every RBAC change then fanned out to every middleware ever built,
including all the dead ones.

The registry key made that worse than it looked. It was id(), and an id is
recycled the moment an object is collected: once instances could die, a new
middleware could land on a dead one's key — inheriting its entry or being
erased by its weakref callback. A serial number is never reused, so one entry
names one middleware for the life of the process.

This proves: the hook list grows once for the module, not once per instance; a
dropped middleware leaves the registry; close() releases one without waiting
for the collector and leaves nothing serveable behind; and a revocation and an
RBAC change each still reach every middleware that is actually live.

Run: uv run hyper-test orgs_api_key_registry
"""

import asyncio
import gc
import time

from hyperdjango.auth.permissions import (
    _session_invalidation_hooks,
    invalidate_user_sessions,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.orgs.api_keys import (
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    _live_middlewares,
    _VerifiedKey,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, run_main

CACHE_TTL_SECONDS = 600.0

HASH_A = "a" * 64
HASH_B = "b" * 64
ROLES_KEY = (11, 22)
ROLES_VALUE = frozenset({"svc"})


class RegistryKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key model, so a middleware can be constructed at all."""

    class Meta:
        table = "oakr_test_keys"

    class TokenConfig:
        keys = [SigningKey(secret="orgs-api-key-registry-secret-0123456789", version=1)]
        key_display_prefix = "sk_oakr_"

    id: int = Field(primary_key=True, auto=True)


def _entry(org_id: int) -> _VerifiedKey:
    """A cached verification to prime a middleware with."""
    return _VerifiedKey(
        key_id=1,
        org_id=org_id,
        user_id=None,
        scopes=frozenset({"read"}),
        expires_at=None,
        org_is_active=True,
        org_slug=f"org-{org_id}",
        org_name=f"Org {org_id}",
        last_touch=time.monotonic(),
    )


def _new() -> OrgAPIKeyAuth:
    return OrgAPIKeyAuth(
        model=RegistryKey, cache_ttl_seconds=CACHE_TTL_SECONDS, db=object()
    )


async def _prime(middleware: OrgAPIKeyAuth, key_hash: str, org_id: int) -> None:
    """Fill both of a middleware's caches so a drop is visible as an absence."""
    await middleware._verified.get(key_hash, lambda: _entry(org_id))
    await middleware._roles.get(ROLES_KEY, lambda: ROLES_VALUE)


def _cached(middleware: OrgAPIKeyAuth) -> int:
    return len(middleware._verified._entries)


def _cached_roles(middleware: OrgAPIKeyAuth) -> int:
    return len(middleware._roles._entries)


async def main() -> bool:
    # Everything is measured as a delta: this module shares both registries
    # with whatever else the process has imported.
    gc.collect()
    base_registry = len(_live_middlewares)
    base_hooks = len(_session_invalidation_hooks)

    print("\n── One hook for the module, not one per middleware ──")
    batch = [_new() for _ in range(20)]
    check(
        "twenty middlewares are twenty registry entries",
        len(_live_middlewares) == base_registry + 20,
        f"{base_registry} -> {len(_live_middlewares)}",
    )
    check(
        "twenty middlewares add at most one invalidation hook",
        len(_session_invalidation_hooks) - base_hooks <= 1,
        f"{base_hooks} -> {len(_session_invalidation_hooks)}",
    )

    print("\n── A dropped middleware is released ──")
    hooks_before_drop = len(_session_invalidation_hooks)
    batch.clear()
    del batch
    gc.collect()
    check(
        "the registry is back to where it started",
        len(_live_middlewares) == base_registry,
        f"expected {base_registry}, holding {len(_live_middlewares)}",
    )
    check(
        "dropping them removed no hook and left none behind",
        len(_session_invalidation_hooks) == hooks_before_drop,
        f"{hooks_before_drop} -> {len(_session_invalidation_hooks)}",
    )

    print("\n── A revocation reaches every live middleware ──")
    first = _new()
    second = _new()
    await _prime(first, HASH_A, 1)
    await _prime(second, HASH_A, 2)
    check(
        "both middlewares start with the key cached",
        _cached(first) == 1 and _cached(second) == 1,
        f"{_cached(first)}, {_cached(second)}",
    )
    OrgAPIKeyAuth.invalidate(key_hash=HASH_A)
    check(
        "the revocation dropped it from both",
        _cached(first) == 0 and _cached(second) == 0,
        f"{_cached(first)}, {_cached(second)}",
    )

    print("\n── An RBAC change reaches every live middleware ──")
    await _prime(first, HASH_B, 1)
    await _prime(second, HASH_B, 2)
    check(
        "both middlewares start with the roles cached",
        _cached_roles(first) == 1 and _cached_roles(second) == 1,
        f"{_cached_roles(first)}, {_cached_roles(second)}",
    )
    await invalidate_user_sessions(ROLES_KEY[0])
    check(
        "the RBAC change dropped the roles from both",
        _cached_roles(first) == 0 and _cached_roles(second) == 0,
        f"{_cached_roles(first)}, {_cached_roles(second)}",
    )
    check(
        "it left the verified keys alone: roles are not authorization to exist",
        _cached(first) == 1 and _cached(second) == 1,
        f"{_cached(first)}, {_cached(second)}",
    )

    print("\n── close() releases one now, not when the collector gets to it ──")
    registry_before_close = len(_live_middlewares)
    second.close()
    check(
        "the closed middleware is out of the registry immediately",
        len(_live_middlewares) == registry_before_close - 1,
        f"{registry_before_close} -> {len(_live_middlewares)}",
    )
    check(
        "a closed middleware serves nothing from memory",
        _cached(second) == 0 and _cached_roles(second) == 0,
        f"{_cached(second)}, {_cached_roles(second)}",
    )
    # Both start empty, so what the fan-out removes is the whole difference.
    first.drop_cached()
    second.drop_cached()
    await _prime(second, HASH_A, 2)
    await _prime(first, HASH_A, 1)
    OrgAPIKeyAuth.invalidate(key_hash=HASH_A)
    check(
        "a revocation still reaches the middleware that is open",
        _cached(first) == 0,
        f"entries={_cached(first)}",
    )
    check(
        "and no longer reaches the one that was closed",
        _cached(second) == 1,
        f"entries={_cached(second)}",
    )

    first.close()
    second.close()
    gc.collect()
    check(
        "nothing this file built is still registered",
        len(_live_middlewares) == base_registry,
        f"expected {base_registry}, holding {len(_live_middlewares)}",
    )

    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
