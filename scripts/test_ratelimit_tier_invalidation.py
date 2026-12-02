"""A user's rate-limit tier changes when their tier changes, not at restart.

Both tiered limiters cache the group-derived tier in a ``dict[int, str]`` keyed
by user id, with no TTL and no bound. ``clear_tier_cache()`` existed on both and
was called by nothing outside a test: no hook, no signal, no caller. Nothing that
changes a tier told the cache.

So a customer who upgrades is throttled at the tier they left. The upgrade adds
them to a group, or raises their group's ``rate_limit_tier``; the write lands,
their sessions are dropped, they log back in — and the very first request
resolves their tier from a map populated before the upgrade, which nothing will
ever empty. The limit they are paying for arrives when the process restarts.

The tier now moves with the write. An RBAC membership change already fans out
through the session-invalidation hook, so the limiters take that notification —
the mechanism the organization key cache already uses for the same reason. A
group's own tier edit, and a membership row written directly through the ORM,
arrive on ``post_save``/``post_delete``. A group edit names no user, so it drops
every cached tier: one query per user to rebuild, and the only conservative
answer available from a signal.

Every drop is deferred to COMMIT when a transaction is open. Inside one, the new
tier is invisible to everybody else until COMMIT, so dropping the cache inline
leaves a window where another request reads the PRE-write row and caches it —
behind a drop that has already run and cannot remove it. The stale tier then
stands for the life of the process, which is the failure this invalidation
exists to prevent, reintroduced by the invalidation itself.

The checks below change a tier each of the three ways and assert what the NEXT
resolution returns. The transaction check plants exactly one reader in the
pre-COMMIT window, on its own connection pool so it genuinely cannot see the
uncommitted write, rather than racing it. Reverting the notifications leaves
every post-change resolution answering with the tier the user used to have.

The RBAC tables are created once for the file and emptied between checks
with the suite's row-level reset (``reset_tables``), never dropped and
recreated per check.

Run: uv run hyper-test ratelimit_tier_invalidation

# hyper-test: db_isolated
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    RBAC_MODELS,
    Group,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.ratelimit import (
    InMemoryRateLimitBackend,
    RuleBasedRateLimitMiddleware,
    TieredRateLimitMiddleware,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_tables

DB_URL = isolated_database_url()

TIERS: dict[str, dict[str, int]] = {
    "free": {"max_requests": 5, "window": 60},
    "pro": {"max_requests": 50, "window": 60},
    "enterprise": {"max_requests": 500, "window": 60},
}


@dataclass
class FakeUser:
    id: int
    username: str = "customer"
    is_active: bool = True
    is_superuser: bool = False
    org_id: int | None = None

    @property
    def is_authenticated(self) -> bool:
        return True


@dataclass
class FakeRequest:
    user: object = None
    client_ip: str = "127.0.0.1"
    api_principal: object = None


async def _fresh_rbac(db: Database) -> PermissionChecker:
    await reset_tables(db, RBAC_MODELS)
    return PermissionChecker(db)


# ── 1. a membership change ──────────────────────────────────────────────────


async def test_joining_a_tier_group_takes_effect_now(db: Database) -> None:
    checker = await _fresh_rbac(db)
    user = await checker.create_user("upgrader", "pass1234")
    pro = Group(name="paid", rate_limit_tier="pro", priority=10)
    await pro.save()

    mw = TieredRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    req = FakeRequest(user=FakeUser(id=user.id))

    before = await mw.get_user_tier(req)
    check("membership.starts on the default tier", before == "free", repr(before))

    await checker.add_user_to_group(user.id, pro.id)
    after = await mw.get_user_tier(req)
    check(
        "membership.the upgrade is in force on the next request",
        after == "pro",
        f"{after!r} — the tier resolved before the upgrade, and nothing dropped it",
    )

    await checker.remove_user_from_group(user.id, pro.id)
    downgraded = await mw.get_user_tier(req)
    check(
        "membership.and so is the downgrade",
        downgraded == "free",
        f"{downgraded!r} — a cancelled subscription still spending the paid limit",
    )


async def test_the_rule_based_limiter_is_notified_too(db: Database) -> None:
    """The second limiter keeps the same cache and needed the same notice."""
    checker = await _fresh_rbac(db)
    user = await checker.create_user("ruleuser", "pass1234")
    pro = Group(name="paid", rate_limit_tier="pro", priority=10)
    await pro.save()

    mw = RuleBasedRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    req = FakeRequest(user=FakeUser(id=user.id))

    check("rules.starts on the default tier", await mw.get_user_tier(req) == "free")
    await checker.add_user_to_group(user.id, pro.id)
    after = await mw.get_user_tier(req)
    check("rules.the upgrade is in force", after == "pro", repr(after))


async def test_two_live_limiters_are_both_notified(db: Database) -> None:
    """A notification reaches every limiter that holds a cache, not one of them."""
    checker = await _fresh_rbac(db)
    user = await checker.create_user("shared", "pass1234")
    pro = Group(name="paid", rate_limit_tier="pro", priority=10)
    await pro.save()

    first = TieredRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    second = TieredRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    req = FakeRequest(user=FakeUser(id=user.id))
    await first.get_user_tier(req)
    await second.get_user_tier(req)

    await checker.add_user_to_group(user.id, pro.id)
    check("fanout.the first limiter sees it", await first.get_user_tier(req) == "pro")
    check("fanout.the second limiter sees it", await second.get_user_tier(req) == "pro")


# ── 2. a group's own tier edit ──────────────────────────────────────────────


async def test_editing_a_group_tier_takes_effect_now(db: Database) -> None:
    checker = await _fresh_rbac(db)
    user = await checker.create_user("member", "pass1234")
    group = Group(name="plan", rate_limit_tier="free", priority=10)
    await group.save()
    await checker.add_user_to_group(user.id, group.id)

    mw = TieredRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    req = FakeRequest(user=FakeUser(id=user.id))
    check("grouptier.starts on free", await mw.get_user_tier(req) == "free")

    # The whole plan is upgraded: one row, every member's tier.
    stored = await Group.objects.filter(id=group.id).first()
    stored.rate_limit_tier = "enterprise"
    await stored.save()

    after = await mw.get_user_tier(req)
    check(
        "grouptier.every member of the group is on the new tier",
        after == "enterprise",
        f"{after!r} — the plan was upgraded and nobody on it was told",
    )


# ── 3. the write's visibility, not the write ────────────────────────────────


async def test_the_drop_waits_for_the_commit(db: Database) -> None:
    """One reader, planted inside the pre-COMMIT window, on its own pool.

    The reader genuinely cannot see the uncommitted membership: it is a separate
    Database with its own connections. It resolves and caches the tier the user
    still has, which is the poisoning an inline drop cannot undo — the drop has
    already run. Only a drop that waits for COMMIT removes it.
    """
    checker = await _fresh_rbac(db)
    user = await checker.create_user("windowed", "pass1234")
    pro = Group(name="paid", rate_limit_tier="pro", priority=10)
    await pro.save()

    # A distinct max_size is what gives this Database its OWN pool: the pool
    # registry keys on (url, max_size, min_size), so a second Database built
    # with the same arguments would share the writer's connections and could
    # read the uncommitted row.
    reader_db = Database(DB_URL, max_size=6)
    await reader_db.connect()
    try:
        mw = TieredRateLimitMiddleware(
            tiers=TIERS,
            default_tier="free",
            db=reader_db,
            backend=InMemoryRateLimitBackend(),
        )
        req = FakeRequest(user=FakeUser(id=user.id))

        async with db.transaction():
            await checker.add_user_to_group(user.id, pro.id)
            # The window. This read cannot see the row that was just written.
            inside = await mw.get_user_tier(req)
            check(
                "window.a reader in the window still sees the old tier",
                inside == "free",
                f"{inside!r} — the uncommitted write must not be visible",
            )

        after = await mw.get_user_tier(req)
        check(
            "window.and the tier cached in the window is gone at COMMIT",
            after == "pro",
            f"{after!r} — dropped before the write was visible, so the stale "
            "answer was cached behind the drop and stands for the process",
        )
    finally:
        await reader_db.disconnect()


async def test_a_rolled_back_change_leaves_the_tier_alone(db: Database) -> None:
    """Nothing changed, so the cached answer is still the right one."""
    checker = await _fresh_rbac(db)
    user = await checker.create_user("rolledback", "pass1234")
    pro = Group(name="paid", rate_limit_tier="pro", priority=10)
    await pro.save()

    mw = TieredRateLimitMiddleware(
        tiers=TIERS, default_tier="free", db=db, backend=InMemoryRateLimitBackend()
    )
    req = FakeRequest(user=FakeUser(id=user.id))
    check("rollback.starts on free", await mw.get_user_tier(req) == "free")

    class _Abort(Exception):
        pass

    try:
        async with db.transaction():
            await checker.add_user_to_group(user.id, pro.id)
            raise _Abort
    except _Abort:
        pass

    after = await mw.get_user_tier(req)
    check(
        "rollback.the tier is what the database still says",
        after == "free",
        f"{after!r} — the membership never committed",
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        # The one DDL of the file: whatever an earlier run left, then the tables.
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        print("\n── a membership change reaches the limiter ──")
        await test_joining_a_tier_group_takes_effect_now(db)
        await test_the_rule_based_limiter_is_notified_too(db)
        await test_two_live_limiters_are_both_notified(db)

        print("\n── so does an edit to the group's own tier ──")
        await test_editing_a_group_tier_takes_effect_now(db)

        print("\n── and it lands when the write becomes visible ──")
        await test_the_drop_waits_for_the_commit(db)
        await test_a_rolled_back_change_leaves_the_tier_alone(db)

        await drop_rbac_tables(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
