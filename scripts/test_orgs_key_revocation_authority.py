"""A member revokes their own keys; revoking anybody else's needs apikey.manage.

What was wrong. ``OrgService.revoke_api_key`` authorized on ``apikey.create`` —
the permission that mints a key — and matched the row by id and organization
only. ``member`` holds ``apikey.create`` by default, so every member of an
organization could revoke every key in it, the owner's production integration
included. The audit line named them, but the outage had already happened.

What the fix is. Whose key it is decides: the key's creator revokes it with
``apikey.create``; anybody else needs the new ``apikey.manage``, which the
``owner`` and ``admin`` templates carry. Membership is checked before the key is
looked up, so a stranger learns nothing about which ids exist.

What this proves: a plain member revoking the owner's key is refused and the key
stays active; the same member revokes their own key; an admin revokes another
member's key; the owner revokes the admin's; and a non-member's attempt is
refused without revealing anything.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import ORG_ROLE_PERMISSIONS, PERM_APIKEY_MANAGE
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)
KEY_TABLE = "orgs_revocation_authority_keys"


class RevocationKey(OrgAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-revocation-authority-secret-0123", version=1)]
        key_display_prefix = "sk_rev_"

    id: int = Field(primary_key=True, auto=True)


async def make_user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def is_active(db, key_id: int) -> bool:
    row = await RevocationKey.objects.using(db).filter(id=key_id).first()
    return row.is_active


async def refused(coro) -> bool:
    try:
        await coro
    except OrgAuthorizationError:
        return True
    return False


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(RevocationKey, db=db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)

        check(
            "apikey.manage is carried by owner and admin, not by member or billing",
            PERM_APIKEY_MANAGE in ORG_ROLE_PERMISSIONS["owner"]
            and PERM_APIKEY_MANAGE in ORG_ROLE_PERMISSIONS["admin"]
            and PERM_APIKEY_MANAGE not in ORG_ROLE_PERMISSIONS["member"]
            and PERM_APIKEY_MANAGE not in ORG_ROLE_PERMISSIONS["billing"],
        )

        service = OrgService(db, POLICY, api_key_model=RevocationKey)
        owner = await make_user("owner")
        admin = await make_user("admin_user")
        carol = await make_user("carol")
        stranger = await make_user("stranger")
        org = await service.create_org(owner, "acme", "Acme")
        await service.add_member(owner, org, admin, roles=("admin",))
        await service.add_member(owner, org, carol, roles=("member",))

        owner_key, _ = await service.create_api_key(owner, org, name="prod")
        admin_key, _ = await service.create_api_key(admin, org, name="deploy")
        carol_key, _ = await service.create_api_key(carol, org, name="laptop")
        carol_key2, _ = await service.create_api_key(carol, org, name="ci")

        check(
            "a member revoking the owner's key is refused",
            await refused(service.revoke_api_key(carol, org, owner_key.id)),
        )
        check(
            "…and the owner's key is still active",
            await is_active(db, owner_key.id),
        )
        check(
            "a member revoking an admin's key is refused",
            await refused(service.revoke_api_key(carol, org, admin_key.id)),
        )
        check("…and it is still active", await is_active(db, admin_key.id))
        check(
            "a stranger revoking a key is refused",
            await refused(service.revoke_api_key(stranger, org, owner_key.id)),
        )

        revoked = await service.revoke_api_key(carol, org, carol_key.id)
        check(
            "a member revokes a key they created",
            revoked is not None and not await is_active(db, carol_key.id),
        )
        revoked = await service.revoke_api_key(admin, org, carol_key2.id)
        check(
            "an admin revokes another member's key",
            revoked is not None and not await is_active(db, carol_key2.id),
        )
        revoked = await service.revoke_api_key(owner, org, admin_key.id)
        check(
            "the owner revokes the admin's key",
            revoked is not None and not await is_active(db, admin_key.id),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
