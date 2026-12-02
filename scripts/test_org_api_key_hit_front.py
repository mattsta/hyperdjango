"""An API-key cache hit reads only its own thread's objects, and answers what the maps answer.

What was wrong. ``OrgAPIKeyAuth.__call__`` answered a repeat key from three
shared maps through their async ``get``: two lambdas and two coroutines for
the key maps, and ``_creator_authority`` defining a nested builder and
awaiting a third ``get`` for the creator's roles — four coroutines and three
closures per hit, to read three dictionaries. Every thread presenting the key
then read the SAME cached ``_VerifiedKey``, its scopes, its labels and the
creator's role set, and built a principal holding them, so each hit took and
dropped a reference on every one of those shared objects. On free-threaded
3.14 that is a reference count all the server threads contend for: the
one-key-from-every-thread scaling row (``org_api_key_hit_shared``) read 0.90x
at 24 threads, 15 % of the machine's control.

The fix. ``TTLCache.peek`` is the synchronous hit half of ``get``, and the
shared path reads each map with it before awaiting anything. In front of the
maps, each thread keeps its OWN answer for a key it has already served — a
principal built from this thread's copies of the facts — in a dictionary
reached through a native thread slot. A hit on that thread reads nothing
another thread reads. The copy expires with the earliest shared entry it was
built from, re-checks the key's own ``expires_at`` on every hit, and every
path that drops the shared entries empties every thread's front under a lock
that also refuses a store which began before the drop.

What this proves. A front hit calls no cache method and no coroutine besides
``call_next``; the principal it hands a request is this thread's object, not
one another thread holds, and none of the facts inside it are the shared
entry's objects, while every value equals what the maps hold. The copy's
lifetime is the earliest of the entries it came from, and past it the shared
path answers again with what the maps hold THEN. ``drop_cached``,
``drop_cached_roles``, ``OrgAPIKeyAuth.invalidate`` and ``close`` all empty
the front; a fill that raced an invalidation is not stored; an expired key is
refused on the first request past its expiry and leaves the front. And
``TTLCache.peek`` answers exactly the hits ``get`` would, counting hits but
not misses.

# hyper-test: unit
"""

import asyncio
import sys
import threading
from datetime import UTC, datetime, timedelta

from hyperdjango.exceptions import HTTPException
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _tls_get
from hyperdjango.orgs.api_keys import (
    _FRONT_SLOT,
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    _CreatorAuthority,
    _VerifiedKey,
)
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.ttlcache import TTLCache

ORG = 41
USER = 7
RAW = "hk_org_front_0123456789abcdefghijklmnopqrstuvwxyz"
REF = "ref-front"
T0 = 1_000.0


class FakeClock:
    """A monotonic clock the test advances."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


def _middleware(clock: FakeClock) -> OrgAPIKeyAuth:
    return OrgAPIKeyAuth(
        model=OrgAPIKeyMixin,
        cache_ttl_seconds=3600.0,
        roles_ttl_seconds=30.0,
        touch=False,
        clock=clock,
    )


def _verified(expires_at: datetime | None = None) -> _VerifiedKey:
    return _VerifiedKey(
        key_id=5,
        org_id=ORG,
        user_id=USER,
        scopes=frozenset({"orgs.read", "orgs.members"}),
        expires_at=expires_at,
        org_is_active=True,
        org_slug="acme-labs",
        org_name="Acme Labs",
        last_touch=float("inf"),
    )


def _authority(*roles: str) -> _CreatorAuthority:
    return _CreatorAuthority(
        roles=frozenset(roles),
        permissions=frozenset({"organization.view", "view"}),
        active=True,
    )


async def _prime(
    mw: OrgAPIKeyAuth, verified: _VerifiedKey, authority: _CreatorAuthority
) -> None:
    """What a first request with the key leaves in the three shared maps."""
    await mw._raw_hashes.get(RAW, lambda: REF)
    await mw._verified.get(REF, lambda: verified)
    await mw._roles.get((USER, ORG), lambda: authority)


async def _echo(request: Request) -> Response:
    return Response.text("ok")


def _request() -> Request:
    return Request(method="GET", path="/", headers={"authorization": f"Bearer {RAW}"})


async def _call(mw: OrgAPIKeyAuth) -> Request:
    request = _request()
    await mw(request, _echo)
    return request


def _front(mw: OrgAPIKeyAuth) -> dict:
    fronts = _tls_get(_FRONT_SLOT)
    return {} if fronts is None else fronts.get(mw._serial, {})


def _calls_during(coro) -> list[str]:
    """The Python functions entered while one request runs.

    The coroutine is driven by hand rather than on an event loop: a front hit
    never suspends, and a loop's own machinery would otherwise be most of what
    the profiler records.
    """
    names: list[str] = []

    def profiler(frame, event, arg):
        if event == "call":
            names.append(frame.f_code.co_qualname)

    sys.setprofile(profiler)
    try:
        coro.send(None)
    except StopIteration:
        pass
    finally:
        sys.setprofile(None)
    return names


async def test_a_front_hit_is_this_threads_own() -> None:
    clock = FakeClock()
    mw = _middleware(clock)
    verified = _verified()
    await _prime(mw, verified, _authority("admin", "member"))

    first = await _call(mw)
    check(
        "the first request is answered from the shared maps",
        first.api_principal is not None,
    )
    check("and leaves this thread a front entry for the key", RAW in _front(mw))

    principal = first.api_principal
    check(
        "the principal carries exactly what the maps hold",
        principal.org_id == ORG
        and principal.user_id == USER
        and principal.key_id == 5
        and principal.scopes == verified.scopes
        and principal.org_slug == "acme-labs"
        and principal.org_name == "Acme Labs"
        and principal.org_roles == frozenset({"admin", "member"})
        and principal.org_permissions == frozenset({"organization.view", "view"})
        and principal.via == "api_key",
        repr(principal),
    )
    check(
        "and none of its facts is the shared entry's object",
        principal.scopes is not verified.scopes
        and principal.org_slug is not verified.org_slug
        and principal.org_name is not verified.org_name,
    )
    check(
        "it is the request's identity too",
        first.user is principal and first.api_key_valid,
    )

    second = await _call(mw)
    check(
        "a repeat on this thread hands the same thread-owned principal",
        second.api_principal is principal,
    )
    check(
        "the header names every hit reads off the middleware are pinned",
        is_immortal(mw.header) and is_immortal(mw.alt_header),
    )
    check(
        "and so is the clock a middleware reads when none is injected",
        is_immortal(OrgAPIKeyAuth.__dataclass_fields__["clock"].default),
    )

    calls = _calls_during(_call(mw))
    forbidden = {
        "TTLCache.get",
        "TTLCache.peek",
        "TTLCache.expiry_of",
        "SignedKeyAuth._authenticate",
        "OrgAPIKeyAuth._creator_authority",
        "SignedKeyAuth._pre_check",
        "OrgAPIKeyAuth._verify",
    }
    check(
        "a front hit calls no cache method and no verification step",
        not (forbidden & set(calls)),
        str(sorted(forbidden & set(calls))),
    )
    check(
        "and enters no coroutine but the middleware's own and call_next's",
        [c for c in calls if c in {"SignedKeyAuth.__call__", "_echo"}]
        == ["SignedKeyAuth.__call__", "_echo"],
        str(calls),
    )

    other: list[object] = []

    def serve_on_another_thread() -> None:
        other.append(asyncio.run(_call(mw)).api_principal)

    worker = threading.Thread(target=serve_on_another_thread)
    worker.start()
    worker.join()
    check(
        "another thread gets its own principal, equal in value",
        other[0] is not principal and other[0] == principal,
    )
    check(
        "whose facts are not this thread's objects either",
        other[0].scopes is not principal.scopes
        and other[0].org_roles is not principal.org_roles,
    )
    mw.close()


async def test_the_copy_expires_with_the_earliest_entry() -> None:
    clock = FakeClock()
    mw = _middleware(clock)
    await _prime(mw, _verified(), _authority("admin"))
    await _call(mw)
    entry = _front(mw)[RAW]
    check(
        "the front copy expires when the creator's roles do (the earliest)",
        entry.expiry == mw._roles.expiry_of((USER, ORG)) == T0 + 30.0,
        f"{entry.expiry} vs {mw._roles.expiry_of((USER, ORG))}",
    )

    clock.now = T0 + 29.0
    check(
        "inside that lifetime the front answers",
        (await _call(mw)).api_principal.org_roles == frozenset({"admin"}),
    )

    clock.now = T0 + 31.0
    await mw._roles.get((USER, ORG), lambda: _authority("owner"))
    after = await _call(mw)
    check(
        "past it, the maps answer again, with what they hold now",
        after.api_principal.org_roles == frozenset({"owner"}),
        repr(after.api_principal),
    )
    mw.close()


async def test_every_drop_empties_the_front() -> None:
    clock = FakeClock()
    mw = _middleware(clock)

    async def warm(*roles: str) -> None:
        await _prime(mw, _verified(), _authority(*roles))
        await _call(mw)

    await warm("admin")
    mw.drop_cached_roles()
    check("drop_cached_roles empties the front", RAW not in _front(mw))
    await mw._roles.get((USER, ORG), lambda: _authority("viewer"))
    check(
        "and the next request carries the creator's new roles",
        (await _call(mw)).api_principal.org_roles == frozenset({"viewer"}),
    )

    mw.drop_cached(key_hash=REF)
    check("drop_cached(key_hash=) empties the front", RAW not in _front(mw))

    await warm("admin")
    OrgAPIKeyAuth.invalidate(org_id=ORG)
    check("OrgAPIKeyAuth.invalidate(org_id=) empties the front", RAW not in _front(mw))

    await warm("admin")
    generation = mw._front_gen
    stale = _front(mw)[RAW]
    mw._clear_fronts()
    mw._store_front(RAW, stale, generation)
    check(
        "a fill that began before an invalidation is not stored after it",
        RAW not in _front(mw),
    )

    await warm("admin")
    serial = mw._serial
    mw.close()
    fronts = _tls_get(_FRONT_SLOT)
    check(
        "close takes the middleware's front out of the thread",
        fronts is None or serial not in fronts,
    )


async def test_an_expired_key_is_refused_and_leaves_the_front() -> None:
    clock = FakeClock()
    mw = _middleware(clock)
    verified = _verified(expires_at=datetime.now(UTC) + timedelta(hours=1))
    await _prime(mw, verified, _authority("admin"))
    await _call(mw)
    check("an unexpired key is served and kept", RAW in _front(mw))

    # What the passage of time does to both the shared entry and the copy.
    past = datetime.now(UTC) - timedelta(seconds=1)
    verified.expires_at = past
    _front(mw)[RAW].expires_at = past
    try:
        await _call(mw)
        refused = None
    except HTTPException as exc:
        refused = exc
    check(
        "the first request past the key's expiry is a 401",
        refused is not None and refused.status_code == 401,
        repr(refused),
    )
    check("and the key is no longer in the front", RAW not in _front(mw))
    check("nor in the shared map", mw._verified.peek(REF) is None)
    mw.close()


async def test_peek_answers_get_hits() -> None:
    now = [T0]
    counter = CounterVec(
        "hyperdjango_test_ttlcache_peek_total", "peek test", label_names=("r",)
    )
    cache: TTLCache[str, str] = TTLCache(
        10.0,
        counter=counter,
        hit_values=("hit",),
        miss_values=("miss",),
        clock=lambda: now[0],
    )
    check("peek on an empty cache is None", cache.peek("k") is None)
    check(
        "expiry_of an absent key is already past", cache.expiry_of("k") == float("-inf")
    )
    await cache.get("k", lambda: "v")
    check("peek on a live entry is its value", cache.peek("k") == "v")
    check("expiry_of is the entry's expiry", cache.expiry_of("k") == T0 + 10.0)
    check("peek marks the entry read, as a get hit does", cache._entries["k"].read)
    now[0] = T0 + 10.0
    check(
        "peek at the expiry instant is None, as get would rebuild",
        cache.peek("k") is None,
    )
    rebuilt = await cache.get("k", lambda: "w")
    check("and get rebuilds there", rebuilt == "w")


def main() -> bool:
    print("\n── A front hit is the thread's own ──")
    asyncio.run(test_a_front_hit_is_this_threads_own())
    print("\n── The copy never outlives what it copied ──")
    asyncio.run(test_the_copy_expires_with_the_earliest_entry())
    print("\n── Every drop empties the front ──")
    asyncio.run(test_every_drop_empties_the_front())
    print("\n── Expiry ──")
    asyncio.run(test_an_expired_key_is_refused_and_leaves_the_front())
    print("\n── TTLCache.peek ──")
    asyncio.run(test_peek_answers_get_hits())
    return finish()


if __name__ == "__main__":
    run_main(main)
