"""A revoked key stops working the moment the write that revoked it commits.

The key middleware answers from a verified-key cache held for ``cache_ttl_seconds``
seconds, and the two organization writes that take access away — deactivating
an organization and removing a member — drop that cache so the next request
pays for a fresh lookup instead of trusting a stale one.

Dropping it from inside the write transaction does not achieve that. The new
row is invisible to every other connection until COMMIT, so a request arriving
in the window between the drop and the COMMIT reads the OLD state and caches
it, and the drop that already ran cannot remove an entry written after it. The
key then keeps authenticating for a full TTL past the commit — the whole window
the kill switch exists to close.

The window is one query roundtrip wide in ``set_org_active`` and a bare COMMIT
wide in ``remove_member``, so racing it with concurrent requests would make
these checks a coin toss. ``_RacingService`` below puts exactly one reader
request in that window instead, deterministically, and the reader runs on its
own connection pool so it genuinely cannot see the uncommitted write.

Run: uv run hyper-test orgs_revocation_window
"""

# hyper-test: db_isolated

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import (
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgService,
    _PendingEffects,
    ensure_org_roles,
)
from hyperdjango.request import Request
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_revocation_window_keys"

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

# Long enough that a stale entry would outlive the whole file. A short TTL would
# let these checks pass by expiry rather than by invalidation, which is the one
# way this suite could be worthless.
CACHE_TTL_SECONDS = 600.0


class WindowKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [
            SigningKey(secret="orgs-revocation-window-secret-0123456789", version=1)
        ]
        key_display_prefix = "sk_win_"

    id: int = Field(primary_key=True, auto=True)


class _RacingService(OrgService):
    """OrgService with one reader request planted just before every COMMIT.

    This is the only deviation from production behaviour in the file, and it is
    the hazard itself rather than a simulation of it: the racer runs after the
    write's body — so after any cache drop the body performed — and before the
    transaction commits, which is precisely when a request on another
    connection still reads the pre-write row.
    """

    racer: Callable[[], Awaitable[None]] | None = None

    @asynccontextmanager
    async def _write(self, within=None):
        effects = _PendingEffects()
        async with (self.db if within is None else within).transaction() as tx:
            yield tx, effects
            if self.racer is not None:
                await self.racer()
            tx.on_commit(effects.flush)


_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def _echo(request):
    return request


async def verdict(middleware: OrgAPIKeyAuth, raw_key: str) -> str:
    """``"allowed"`` or ``"denied"``, for a Bearer request through the middleware."""
    request = Request(
        method="GET", path="/", headers={"authorization": f"Bearer {raw_key}"}
    )
    try:
        await middleware(request, _echo)
    except HTTPException:
        return "denied"
    return "allowed"


def racer_for(middleware: OrgAPIKeyAuth, raw_key: str) -> Callable[[], Awaitable[None]]:
    """A pre-COMMIT reader that caches whatever the key looks like right then."""

    async def run() -> None:
        await verdict(middleware, raw_key)

    return run


async def test_deactivating_an_org_stops_its_keys(
    service: _RacingService,
    middleware: OrgAPIKeyAuth,
    owner: User,
    org,
    raw_key: str,
) -> None:
    """The kill switch takes effect at COMMIT, not one cache_ttl_seconds later."""
    check(
        "the key works while the organization is active",
        await verdict(middleware, raw_key) == "allowed",
    )

    service.racer = racer_for(middleware, raw_key)
    try:
        await service.set_org_active(owner, org, False)
    finally:
        service.racer = None

    check(
        "the key is refused as soon as the deactivation commits",
        await verdict(middleware, raw_key) == "denied",
        "the reader that raced the write re-cached the active organization, "
        "and nothing dropped that entry after COMMIT",
    )

    check(
        "and the organization really is out of service",
        not await in_service(service.db, org.id),
    )


async def test_reactivating_an_org_restores_its_keys(
    service: _RacingService,
    middleware: OrgAPIKeyAuth,
    owner: User,
    org,
    raw_key: str,
) -> None:
    """The reverse write must be as prompt, or reactivation looks broken."""
    service.racer = racer_for(middleware, raw_key)
    try:
        await service.set_org_active(owner, org, True)
    finally:
        service.racer = None

    check(
        "the key works again as soon as the reactivation commits",
        await verdict(middleware, raw_key) == "allowed",
        "the reader that raced the write cached the still-inactive "
        "organization, and nothing dropped that entry after COMMIT",
    )


async def test_removing_a_member_stops_their_keys(
    service: _RacingService,
    middleware: OrgAPIKeyAuth,
    owner: User,
    org,
    member: User,
) -> None:
    """A departing member's integrations stop with the membership."""
    key, raw_key = await service.create_api_key(member, org, name="member-ci")
    check("the member minted a key", key.created_by_user_id == member.id)
    check(
        "the member's key works while they are a member",
        await verdict(middleware, raw_key) == "allowed",
    )

    service.racer = racer_for(middleware, raw_key)
    try:
        await service.remove_member(owner, org, member)
    finally:
        service.racer = None

    check(
        "the member's key is refused as soon as the removal commits",
        await verdict(middleware, raw_key) == "denied",
        "the reader that raced the removal re-cached the live key, and "
        "nothing dropped that entry after COMMIT",
    )

    row = await WindowKey.objects.filter(id=key.id).first()
    check("and the key row really is deactivated", row.is_active is False)


async def test_revocation_is_scoped_to_what_changed(
    middleware: OrgAPIKeyAuth, raw_key: str
) -> None:
    """One member leaving is not an outage for the rest of the organization."""
    check(
        "the owner's key still works after another member was removed",
        await verdict(middleware, raw_key) == "allowed",
    )


async def test_a_write_that_changes_nothing_revokes_nothing(
    service: _RacingService,
    middleware: OrgAPIKeyAuth,
    owner: User,
    org,
    raw_key: str,
) -> None:
    """Setting the flag to what it already is must not disturb live keys."""
    await service.set_org_active(owner, org, True)
    check(
        "a no-op deactivation leaves the key working",
        await verdict(middleware, raw_key) == "allowed",
    )


async def run_tests() -> None:
    writer = Database(DB_URL, max_size=4)
    # A SEPARATE pool, so the racing reader runs on a connection that cannot
    # see the writer's uncommitted rows. On one shared pool the hazard would be
    # unobservable and every check here would pass vacuously.
    reader = Database(DB_URL, max_size=8)
    await writer.connect()
    await reader.connect()
    set_db(writer)
    engine = MeterEngine(writer)
    try:
        await writer.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(writer)
        await drop_rbac_tables(writer)
        await ensure_rbac_tables(writer)
        await ensure_org_tables(writer)
        await engine.ensure_tables()
        await ensure_org_roles(writer)
        await create_table_for_model(WindowKey, db=writer)

        service = _RacingService(writer, POLICY, engine=engine, api_key_model=WindowKey)
        middleware = OrgAPIKeyAuth(
            model=WindowKey, db=reader, touch=False, cache_ttl_seconds=CACHE_TTL_SECONDS
        )

        owner = await make_user(unique("owner"))
        org = await service.create_org(owner, "Acme", "Acme")
        _key, raw_key = await service.create_api_key(owner, org, name="owner-ci")

        print("\n── set_org_active(False) ──")
        await test_deactivating_an_org_stops_its_keys(
            service, middleware, owner, org, raw_key
        )

        print("\n── set_org_active(True) ──")
        await test_reactivating_an_org_restores_its_keys(
            service, middleware, owner, org, raw_key
        )

        print("\n── remove_member ──")
        member = await make_user(unique("member"))
        await service.add_member(owner, org, member, roles=("member",))
        await test_removing_a_member_stops_their_keys(
            service, middleware, owner, org, member
        )
        await test_revocation_is_scoped_to_what_changed(middleware, raw_key)
        await test_a_write_that_changes_nothing_revokes_nothing(
            service, middleware, owner, org, raw_key
        )

        await writer.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        await writer.disconnect()
        await reader.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
