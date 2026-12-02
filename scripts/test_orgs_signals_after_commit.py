"""A key revocation and an organization switch are announced after COMMIT, never before.

What was wrong. ``OrgAPIKeyMixin.deactivate`` and ``revoke_for_member`` (with
``announce=True``) fired ``api_key_revoked`` through ``send_robust`` the moment
the UPDATE returned, and ``OrgService.switch`` fired ``org_switched`` the same
way. Called inside a transaction, the receivers therefore ran before the
revocation or the switch was visible to any other connection, and a rollback
of that transaction did not un-announce it: a receiver notifying an operator,
revoking a mirrored credential or auditing the switch acted on a change that
could still be erased. The platform now has one verb for "announce a write
once it is visible", ``Signal.send_after_commit``; these two dispatch sites
still bypassed it.

The fix. Both go through ``send_after_commit`` on the database the write was
made through: inside a transaction the receivers run after its COMMIT and not
at all after a rollback; outside one they run at once, as before.

What this proves. Inside a transaction, a revocation's and a switch's
receivers have not run when the call returns, run exactly once at COMMIT, and
never run when the transaction rolls back; outside a transaction both run
before the call returns, with the same arguments as before.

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
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.orgs.signals import api_key_revoked, org_switched
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
KEY_TABLE = "orgs_signals_after_commit_keys"
POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)


class AnnounceKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-signals-after-commit-0123456789", version=1)]
        key_display_prefix = "sk_ann_"

    id: int = Field(primary_key=True, auto=True)


class Rollback(Exception):
    """Raised to roll a transaction back on purpose."""


heard: list[tuple[str, dict[str, object]]] = []


async def on_revoked(sender, **kwargs) -> None:
    heard.append(("revoked", kwargs))


async def on_switched(sender, **kwargs) -> None:
    heard.append(("switched", kwargs))


async def test_revocation(service: OrgService, db: Database, owner: User, org) -> None:
    key, _raw = await service.create_api_key(owner, org, name="committed")
    heard.clear()
    async with db.transaction():
        await AnnounceKey.deactivate(key.id, db=db)
        check("inside the transaction the revocation is not yet announced", heard == [])
    check(
        "at COMMIT it is announced exactly once, with its arguments",
        [name for name, _ in heard] == ["revoked"]
        and heard[0][1]["key_id"] == key.id
        and heard[0][1]["org_id"] == org.id
        and heard[0][1]["reason"] == "revoked"
        and heard[0][1]["count"] == 1,
        repr(heard),
    )

    key2, _raw2 = await service.create_api_key(owner, org, name="rolled-back")
    heard.clear()
    try:
        async with db.transaction():
            await AnnounceKey.deactivate(key2.id, db=db)
            raise Rollback
    except Rollback:
        pass
    check("a rolled-back revocation is never announced", heard == [], repr(heard))
    check(
        "and the key it named is still live",
        (await AnnounceKey.objects.using(db).get(id=key2.id)).is_active,
    )

    heard.clear()
    await AnnounceKey.deactivate(key2.id, db=db)
    check(
        "outside a transaction the revocation is announced before the call returns",
        [name for name, _ in heard] == ["revoked"],
        repr(heard),
    )


async def test_switch(
    service: OrgService, db: Database, owner: User, first, second
) -> None:
    heard.clear()
    async with db.transaction():
        await service.switch(owner.id, second.id)
        check("inside the transaction the switch is not yet announced", heard == [])
    check(
        "at COMMIT it is announced exactly once, with its arguments",
        [name for name, _ in heard] == ["switched"]
        and heard[0][1]["org_id"] == second.id
        and heard[0][1]["user_id"] == owner.id
        and heard[0][1]["previous_org_id"] is None,
        repr(heard),
    )

    heard.clear()
    try:
        async with db.transaction():
            await service.switch(owner.id, first.id)
            raise Rollback
    except Rollback:
        pass
    check("a switch inside a rolled-back transaction is never announced", heard == [])

    heard.clear()
    await service.switch(owner.id, first.id)
    check(
        "outside a transaction the switch is announced before the call returns",
        [name for name, _ in heard] == ["switched"],
        repr(heard),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    api_key_revoked.connect(on_revoked, dispatch_uid="test.after_commit.revoked")
    org_switched.connect(on_switched, dispatch_uid="test.after_commit.switched")
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        await create_table_for_model(AnnounceKey, db=db)

        service = OrgService(db, POLICY, engine=engine, api_key_model=AnnounceKey)
        owner = await User.objects.create(
            username="announcer", email="announcer@example.test", password_hash="x"
        )
        first = await service.create_org(owner, "first-org", "First")
        second = await service.create_org(owner, "second-org", "Second")

        print("\n── api_key_revoked ──")
        await test_revocation(service, db, owner, first)
        print("\n── org_switched ──")
        # A switch rebuilds the session through the login enrichment, which
        # an application installs with the organizations layer.
        install_session_enrichment(POLICY)
        try:
            await test_switch(service, db, owner, first, second)
        finally:
            uninstall_session_enrichment()

        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        api_key_revoked.disconnect(dispatch_uid="test.after_commit.revoked")
        org_switched.disconnect(dispatch_uid="test.after_commit.switched")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
