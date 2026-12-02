"""
Tests for tiered rate limiting (per-group rate limit tiers).

- TieredRateLimitMiddleware with in-memory backend
- Tier resolution from group hierarchy
- Default tier for anonymous users
- Tier caching and cache invalidation
- Tier headers in responses
- Integration with RBAC groups

The RBAC tables are created once for the file and emptied between cases with
the suite's row-level reset (``reset_tables``), never dropped and recreated
per case: per-case DDL makes a file's time the host's DDL cost rather than the
rows a case writes.
"""

# hyper-test: db_isolated

import asyncio
import sys
from dataclasses import dataclass

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    RBAC_MODELS,
    SessionUser,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.ratelimit import TieredRateLimitMiddleware, _rate_limit_hits_total
from hyperdjango.response import Response
from hyperdjango.security import get_security_log, set_security_log
from hyperdjango.telemetry import disable, enable
from hyperdjango.testkit import isolated_database_url
from hyperdjango.testkit.tablereset import reset_tables

# A password the validators accept: create_user validates what it is given.
FIXTURE_PASSWORD = "Quartz-Lantern-8261"

DB_URL = isolated_database_url()
results = []
test_funcs = []


def test(name):
    def decorator(func):
        test_funcs.append((name, func))
        return func

    return decorator


def check(label, condition):
    results.append((label, condition))
    symbol = "\u2713" if condition else "\u2717"
    print(f"  {symbol} {label}")


@dataclass(slots=True)
class Fixture:
    """The file's one database handle, opened and provisioned by ``main``."""

    db: Database | None = None


FIXTURE = Fixture()


async def setup():
    """A fresh checker over the (empty) RBAC tables. Returns (db, checker)."""
    db = FIXTURE.db
    return db, PermissionChecker(db)


async def teardown(db):
    """Empty every RBAC table and restart its identities for the next case."""
    await reset_tables(db, RBAC_MODELS)


@dataclass
class FakeRequest:
    user: object = None
    client_ip: str = "127.0.0.1"
    # Parity with Request: anything reading a request's organization reads the
    # principal first, so the fake must carry the attribute rather than make
    # the code under test probe for it.
    api_principal: object = None


@dataclass
class FakeUser:
    id: int = 1
    username: str = "test"
    is_active: bool = True
    is_superuser: bool = False
    org_id: int | None = None

    @property
    def is_authenticated(self) -> bool:
        """A double stands in for a signed-in caller, like the real types."""
        return True


TIERS = {
    "free": {"max_requests": 5, "window": 60},
    "pro": {"max_requests": 50, "window": 60},
    "enterprise": {"max_requests": 500, "window": 60},
}

# ═══════════════════════════════════════════════════════════════════════════
# Basic Tier Resolution
# ═══════════════════════════════════════════════════════════════════════════


@test("tier: anonymous user gets default tier")
async def test_anonymous_default():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free")
    req = FakeRequest(user=None)
    tier = await mw.get_user_tier(req)
    check("anonymous gets free tier", tier == "free")


@test("tier: user without group gets default tier")
async def test_no_group_default():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)

        req = FakeRequest(user=FakeUser(id=alice.id))
        tier = await mw.get_user_tier(req)
        check("user without group gets free", tier == "free")
    finally:
        await teardown(db)


@test("tier: user with tiered group gets group tier")
async def test_group_tier():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = $1 WHERE id = $2",
            "pro",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))
        tier = await mw.get_user_tier(req)
        check("user gets pro tier", tier == "pro")
    finally:
        await teardown(db)


@test("tier: the most urgent group (lowest priority number) wins")
async def test_most_urgent_group():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)

        free_group = await checker.create_group("free_users", priority=99)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'free' WHERE id = $1",
            free_group.id,
        )
        await checker.add_user_to_group(alice.id, free_group.id)

        enterprise_group = await checker.create_group("enterprise_users", priority=0)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'enterprise' WHERE id = $1",
            enterprise_group.id,
        )
        await checker.add_user_to_group(alice.id, enterprise_group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))
        tier = await mw.get_user_tier(req)
        check("the most urgent group wins (enterprise)", tier == "enterprise")
    finally:
        await teardown(db)


@test("tier: group without tier is skipped")
async def test_skip_no_tier():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)

        # Group with no tier set
        plain_group = await checker.create_group("editors", priority=90)
        await checker.add_user_to_group(alice.id, plain_group.id)

        # Group with tier but less urgent
        pro_group = await checker.create_group("pro_users", priority=95)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))
        tier = await mw.get_user_tier(req)
        check("skips group without tier, uses pro", tier == "pro")
    finally:
        await teardown(db)


@test("tier: unknown tier in DB falls back to default")
async def test_unknown_tier():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        group = await checker.create_group("weird_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'nonexistent' WHERE id = $1",
            group.id,
        )
        await checker.add_user_to_group(alice.id, group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))
        tier = await mw.get_user_tier(req)
        check("unknown tier falls back to default", tier == "free")
    finally:
        await teardown(db)


# ═══════════════════════════════════════════════════════════════════════════
# Tier Caching
# ═══════════════════════════════════════════════════════════════════════════


@test("tier: result is cached")
async def test_tier_caching():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1", group.id
        )
        await checker.add_user_to_group(alice.id, group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))

        # First call populates cache
        tier1 = await mw.get_user_tier(req)
        check("first call returns pro", tier1 == "pro")

        # Second call should hit cache (no DB)
        tier2 = await mw.get_user_tier(req)
        check("second call still pro", tier2 == "pro")
        check("user in cache", alice.id in mw._tier_cache._entries)
    finally:
        await teardown(db)


@test("tier: cache invalidation per user")
async def test_cache_invalidation_user():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free")
    await mw._tier_cache.get(1, lambda: "pro")
    await mw._tier_cache.get(2, lambda: "enterprise")

    mw.clear_tier_cache(user_id=1)
    check("user 1 cleared", 1 not in mw._tier_cache._entries)
    check("user 2 still cached", 2 in mw._tier_cache._entries)


@test("tier: cache invalidation all")
async def test_cache_invalidation_all():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free")
    await mw._tier_cache.get(1, lambda: "pro")
    await mw._tier_cache.get(2, lambda: "enterprise")

    mw.clear_tier_cache()
    check("all cleared", len(mw._tier_cache._entries) == 0)


# ═══════════════════════════════════════════════════════════════════════════
# Rate Limiting Behavior
# ═══════════════════════════════════════════════════════════════════════════


@test("ratelimit: free tier enforced")
async def test_free_tier_limit():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free")
    req = FakeRequest(user=None)  # anonymous -> free tier (5 requests/60s)

    responses = []
    for i in range(7):

        async def next_handler(r):
            from hyperdjango.response import Response

            return Response.json({"ok": True})

        resp = await mw(req, next_handler)
        responses.append(resp)

    ok_count = sum(1 for r in responses if r.status == 200)
    limited_count = sum(1 for r in responses if r.status == 429)
    check("5 allowed", ok_count == 5)
    check("2 rate limited", limited_count == 2)


@test("ratelimit: pro tier has higher limit")
async def test_pro_tier_limit():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1", group.id
        )
        await checker.add_user_to_group(alice.id, group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=FakeUser(id=alice.id))

        # Pro tier allows 50 requests. Send 7 — all should pass.
        responses = []
        for i in range(7):

            async def next_handler(r):
                from hyperdjango.response import Response

                return Response.json({"ok": True})

            resp = await mw(req, next_handler)
            responses.append(resp)

        ok_count = sum(1 for r in responses if r.status == 200)
        check("all 7 pass for pro tier", ok_count == 7)
    finally:
        await teardown(db)


@test("ratelimit: tier header in response")
async def test_tier_header():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free")
    req = FakeRequest(user=None)

    async def next_handler(r):
        from hyperdjango.response import Response

        return Response.json({"ok": True})

    resp = await mw(req, next_handler)
    check("has x-ratelimit-tier header", "x-ratelimit-tier" in resp.headers)
    check("tier is free", resp.headers["x-ratelimit-tier"] == "free")
    check("has x-ratelimit-limit header", "x-ratelimit-limit" in resp.headers)
    check("limit is 5", resp.headers["x-ratelimit-limit"] == "5")


@test("ratelimit: 429 response includes tier info")
async def test_429_tier():
    from hyperdjango.ratelimit import TieredRateLimitMiddleware

    # Use tiny limit
    tiny_tiers = {"test": {"max_requests": 1, "window": 60}}
    mw = TieredRateLimitMiddleware(tiers=tiny_tiers, default_tier="test")
    req = FakeRequest(user=None)

    async def next_handler(r):
        from hyperdjango.response import Response

        return Response.json({"ok": True})

    # First passes
    resp1 = await mw(req, next_handler)
    check("first request OK", resp1.status == 200)

    # Second rate limited
    resp2 = await mw(req, next_handler)
    check("second request 429", resp2.status == 429)
    check("429 has tier header", resp2.headers.get("x-ratelimit-tier") == "test")


@dataclass
class _RecordingLog:
    """A security log that keeps what it was told."""

    events: list[tuple[str, str]]

    async def log_from_request(self, event, request, *, detail: str = "") -> None:
        self.events.append((event.value, detail))


@test("ratelimit: a tier's 429 is counted and on the security trail")
async def test_429_recorded():
    tiny_tiers = {"tiny": {"max_requests": 1, "window": 60}}
    mw = TieredRateLimitMiddleware(tiers=tiny_tiers, default_tier="tiny")
    req = FakeRequest(user=None, client_ip="10.9.9.9")
    recorded = _RecordingLog([])
    previous = get_security_log()
    set_security_log(recorded)
    enable()
    try:
        before = _rate_limit_hits_total.value(("memory",)) or 0

        async def next_handler(r):
            return Response.json({"ok": True})

        await mw(req, next_handler)
        refused = await mw(req, next_handler)
        after = _rate_limit_hits_total.value(("memory",)) or 0
    finally:
        disable()
        set_security_log(previous)
    check(
        "a plan tier's refusal is counted and recorded, naming the tier",
        refused.status == 429
        and after == before + 1
        and recorded.events == [("rate_limit_hit", "tier tiny: 1/60s exceeded")],
    )


# ═══════════════════════════════════════════════════════════════════════════
# User Dict Support
# ═══════════════════════════════════════════════════════════════════════════


@test("tier: dict user supported")
async def test_dict_user():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1", group.id
        )
        await checker.add_user_to_group(alice.id, group.id)

        mw = TieredRateLimitMiddleware(tiers=TIERS, default_tier="free", db=db)
        req = FakeRequest(user=SessionUser({"id": alice.id, "username": "alice"}))
        tier = await mw.get_user_tier(req)
        check("dict user resolved to pro", tier == "pro")
    finally:
        await teardown(db)


# ═══════════════════════════════════════════════════════════════════════════
# The tier column comes from the Group model
# ═══════════════════════════════════════════════════════════════════════════


@test("tier column: RBAC provisioning alone puts it on hyper_groups")
async def test_tier_column_from_rbac_provisioning():
    db, checker = await setup()
    try:
        # The file's tables came from ensure_rbac_tables() alone. If the
        # limiter still had to ALTER the table in, this would find no column.
        rows = await db.query("SELECT rate_limit_tier FROM hyper_groups")
        check("column exists and queryable", isinstance(rows, list))
    finally:
        await teardown(db)


@test("tier column: a group written through the model keeps its tier")
async def test_tier_column_roundtrip():
    db, checker = await setup()
    try:
        from hyperdjango.auth.user import Group

        await Group(name="paid_users", rate_limit_tier="pro", priority=5).save()
        stored = await db.query_val(
            "SELECT rate_limit_tier FROM hyper_groups WHERE name = $1", "paid_users"
        )
        check("stored tier reads back", stored == "pro")
    finally:
        await teardown(db)


# ═══════════════════════════════════════════════════════════════════════════
# Group Model
# ═══════════════════════════════════════════════════════════════════════════


@test("group model: has rate_limit_tier field")
async def test_group_model_field():
    from hyperdjango.auth.user import Group

    # Fields could be strings or Field objects — check annotations
    annotations = Group.__annotations__
    check("Group has rate_limit_tier annotation", "rate_limit_tier" in annotations)


@test("group model: rate_limit_tier defaults to empty string")
async def test_group_model_default():
    from hyperdjango.auth.user import Group

    check("default is empty string", Group.rate_limit_tier.default == "")


# ═══════════════════════════════════════════════════════════════════════════
# Integration with export/import
# ═══════════════════════════════════════════════════════════════════════════


@test("export: includes rate_limit_tier in groups")
async def test_export_tier():
    db, checker = await setup()
    try:
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )

        policy = await checker.export_policy()
        groups = policy["groups"]
        check("1 group exported", len(groups) == 1)
        check("group name is pro_users", groups[0]["name"] == "pro_users")
        # The tier is part of the group's policy: an export that dropped it
        # would restore every tiered group as the default tier.
        check("the export carries the tier", groups[0]["rate_limit_tier"] == "pro")
    finally:
        await teardown(db)


# ═══════════════════════════════════════════════════════════════════════════
# Tier resolver (an organization's plan sets the tier)
# ═══════════════════════════════════════════════════════════════════════════
#
# The resolver exists because a tier can belong to the ORGANIZATION a request
# acts inside, not to the user making it. The per-user tier cache cannot hold
# such a tier — one user acting in two organizations would carry the first
# organization's limits into the second — so these checks pin both halves: the
# resolver wins when it has an opinion, and its answer is never cached.


def tier_from_org(mapping: dict[int | None, str | None]):
    """A resolver that reads the request's organization out of ``mapping``."""

    async def resolve(request):
        principal = request.api_principal
        org_id = principal.org_id if principal is not None else None
        if org_id is None and request.user is not None:
            org_id = request.user.org_id
        return mapping.get(org_id)

    return resolve


@test("resolver: a resolved tier wins over the group tier")
async def test_resolver_wins():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(
            tiers=TIERS,
            default_tier="free",
            db=db,
            tier_resolver=tier_from_org({7: "enterprise"}),
        )
        req = FakeRequest(user=FakeUser(id=alice.id, org_id=7))
        check(
            "org plan tier beats the group tier",
            await mw.get_user_tier(req) == "enterprise",
        )
    finally:
        await teardown(db)


@test("resolver: None falls through to the group tier")
async def test_resolver_falls_through():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(
            tiers=TIERS,
            default_tier="free",
            db=db,
            tier_resolver=tier_from_org({}),
        )
        req = FakeRequest(user=FakeUser(id=alice.id, org_id=7))
        check("no opinion yields the group tier", await mw.get_user_tier(req) == "pro")

        # A resolver that answers for a request with no user at all still wins:
        # an API-key request has an organization but no session user.
        mw.tier_resolver = tier_from_org({None: "enterprise"})
        check(
            "a resolved tier applies without any user",
            await mw.get_user_tier(FakeRequest(user=None)) == "enterprise",
        )
    finally:
        await teardown(db)


@test("resolver: an undefined tier resolves to the default, not the group tier")
async def test_resolver_unknown_tier():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(
            tiers=TIERS,
            default_tier="free",
            db=db,
            tier_resolver=tier_from_org({7: "platinum"}),
        )
        req = FakeRequest(user=FakeUser(id=alice.id, org_id=7))
        check(
            "a tier this limiter does not define is not a licence to fall back",
            await mw.get_user_tier(req) == "free",
        )
    finally:
        await teardown(db)


@test("resolver: one user's two organizations do not share a cached tier")
async def test_resolver_no_cross_org_leak():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import (
            RuleBasedRateLimitMiddleware,
            TieredRateLimitMiddleware,
        )

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        resolver = tier_from_org({1: "enterprise", 2: "free"})

        for label, mw in (
            (
                "tiered",
                TieredRateLimitMiddleware(
                    tiers=TIERS, default_tier="free", db=db, tier_resolver=resolver
                ),
            ),
            (
                "rule-based",
                RuleBasedRateLimitMiddleware(
                    tiers=TIERS, default_tier="free", db=db, tier_resolver=resolver
                ),
            ),
        ):
            in_org1 = FakeRequest(user=FakeUser(id=alice.id, org_id=1))
            in_org2 = FakeRequest(user=FakeUser(id=alice.id, org_id=2))
            first = await mw.get_user_tier(in_org1)
            second = await mw.get_user_tier(in_org2)
            back = await mw.get_user_tier(in_org1)
            check(f"{label}: first organization's tier", first == "enterprise")
            check(
                f"{label}: the same user in another organization is not cached over",
                second == "free",
            )
            check(f"{label}: and back again", back == "enterprise")
            check(
                f"{label}: no resolver tier was written into the per-user cache",
                alice.id not in mw._tier_cache._entries,
            )
    finally:
        await teardown(db)


@test("resolver: a cached group tier never outranks a resolved one")
async def test_resolver_beats_cached_group_tier():
    db, checker = await setup()
    try:
        from hyperdjango.ratelimit import TieredRateLimitMiddleware

        alice = await checker.create_user("alice", FIXTURE_PASSWORD)
        pro_group = await checker.create_group("pro_users", priority=5)
        await db.execute(
            "UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE id = $1",
            pro_group.id,
        )
        await checker.add_user_to_group(alice.id, pro_group.id)

        mw = TieredRateLimitMiddleware(
            tiers=TIERS, default_tier="free", db=db, tier_resolver=tier_from_org({})
        )
        # Warms the per-user cache with the group tier.
        check(
            "group tier is cached first",
            await mw.get_user_tier(FakeRequest(user=FakeUser(id=alice.id))) == "pro",
        )
        mw.tier_resolver = tier_from_org({3: "enterprise"})
        check(
            "the resolver is consulted before the cache",
            await mw.get_user_tier(FakeRequest(user=FakeUser(id=alice.id, org_id=3)))
            == "enterprise",
        )
    finally:
        await teardown(db)


@test("org_key: principal outranks the session organization, then user, then IP")
async def test_org_key_precedence():
    from hyperdjango.orgs.principal import OrgPrincipal
    from hyperdjango.ratelimit import org_key

    principal = OrgPrincipal(
        org_id=77, user_id=1, scopes=frozenset({"read"}), via="api_key"
    )
    check(
        "api principal wins",
        org_key(FakeRequest(user=FakeUser(id=1, org_id=5), api_principal=principal))
        == "org:77",
    )
    check(
        "the session organization is next",
        org_key(FakeRequest(user=FakeUser(id=1, org_id=5))) == "org:5",
    )
    check(
        "no organization falls back to the user",
        org_key(FakeRequest(user=FakeUser(id=1))) == "user:1",
    )
    check(
        "no user falls back to the client address",
        org_key(FakeRequest(user=None, client_ip="10.0.0.9")) == "ip:10.0.0.9",
    )


# ═══════════════════════════════════════════════════════════════════════════
# Runner
# ═══════════════════════════════════════════════════════════════════════════


async def main():
    print(f"\n{'=' * 60}")
    print("Tiered Rate Limiting Tests")
    print(f"{'=' * 60}\n")

    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    # The one DDL of the file. rate_limit_tier is declared by the Group
    # model, so the RBAC provisioning that builds hyper_groups is all of it.
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    FIXTURE.db = db
    try:
        await run_cases()
    finally:
        await db.disconnect()
    report()


async def run_cases():
    for name, func in test_funcs:
        print(f"\n[TEST] {name}")
        try:
            await func()
        except Exception as e:
            check(f"EXCEPTION: {e}", False)
            import traceback

            traceback.print_exc()


def report():
    passed = sum(1 for _, ok in results if ok)
    failed = sum(1 for _, ok in results if not ok)
    total = len(results)

    print(f"\n{'=' * 60}")
    print(f"Results: {passed}/{total} passed, {failed} failed")
    print(f"{'=' * 60}")

    if failed:
        print("\nFailed:")
        for label, ok in results:
            if not ok:
                print(f"  \u2717 {label}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
