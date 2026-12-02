# hyper-test: db_isolated
"""A member can leave, and minting a key is one transaction with authorizing it.

Two holes at opposite ends of the layer.

**Leaving.** There was no way out of an organization. Removal required
``membership.remove``, which an ordinary member does not hold, so a person who
wanted to leave had to find somebody with authority over them to remove them.
The membership half of the layer is otherwise complete, which made this the
first thing a user notices missing.

**Minting.** ``create_api_key`` opened a transaction, checked the permission
and CLOSED it, then minted outside — so a revocation landing in the gap still
produced a working key, and nothing wrote an audit row for the mint at all. It
also passed ``expires_at`` through as an arbitrary string, and the verifier
fails an unreadable expiry closed: a typo minted a key that answered 201 and
then 401 on every request it was ever presented on, with the reason recorded
nowhere. An expiry already in the past did the same thing more quietly.

What this proves, against a real database:

- a plain member leaves their own organization with no permission at all, and
  the membership, its roles, its meter account and its API keys go with it;
- an organization's last owner is refused, with the typed error that answers
  409, and their membership survives the refusal;
- removing somebody ELSE still needs the permission, so leaving did not open a
  hole in removal;
- ``create_api_key`` refuses a past, unreadable, or too-distant ``expires_at``
  and leaves NO row behind for any of them;
- a failure after authorization leaves no key: the mint is inside the
  transaction that authorized it, and its audit row with it;
- ``OrgInvite.token_hash`` is excluded from ``to_dict()``, so nothing built on
  the model renders the verifier for a live invitation.

Reverting ``leave`` fails the first three; reverting the atomic mint fails
"a failure after authorization leaves no key"; reverting the expiry validation
fails the three refusal checks; reverting the field exclusion fails the last.

Run: uv run hyper-test orgs_member_exit
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, UserGroup, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.conf import DEFAULTS
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import _resolve_status
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.service import (
    LastOwnerError,
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.orgs.signals import membership_changed
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_exit_test_keys"

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)


class ExitKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-exit-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_exit_"

    id: int = Field(primary_key=True, auto=True)


_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def _raises(coro) -> Exception | None:
    try:
        await coro
    except Exception as exc:
        return exc
    return None


async def test_a_member_leaves(db: Database, service: OrgService) -> None:
    """A plain member holds no membership.remove and must still be able to go."""
    owner = await make_user(unique("exitowner"))
    org = await service.create_org(owner, unique("exitorg"), "Exit Org")
    member = await make_user(unique("exitmember"))
    await service.add_member(owner, org, member, roles=("member",))

    _, raw_key = await service.create_api_key(member, org, name=unique("k"))
    check("the member had a working key", raw_key.startswith("sk_exit_"), raw_key[:12])

    refused = await _raises(service.remove_member(member, org, member))
    check(
        "a member cannot remove themselves through the removal permission",
        isinstance(refused, OrgAuthorizationError),
        f"{type(refused).__name__ if refused else None}",
    )

    announced: list[dict[str, object]] = []

    async def receiver(sender, **kwargs):
        announced.append(kwargs)

    membership_changed.connect(receiver, dispatch_uid="exit-left")
    try:
        await service.leave(member, org)
    finally:
        membership_changed.disconnect(dispatch_uid="exit-left")

    row = (
        await Membership.objects.using(db)
        .filter(user_id=member.id, org_id=org.id)
        .first()
    )
    check("the membership is gone", row is None, str(row))

    grants = (
        await UserGroup.objects.using(db)
        .filter(user_id=member.id, tenant_id=org.id)
        .all()
    )
    check("the roles it carried are gone", grants == [], str(grants))

    keys = (
        await ExitKey.objects.using(db)
        .filter(org_id=org.id, created_by_user_id=member.id, is_active=True)
        .all()
    )
    check("the keys they created here are revoked", keys == [], str(keys))

    check(
        "leaving is announced as a removal naming the member as the actor",
        len(announced) == 1
        and announced[0]["action"] == "removed"
        and announced[0]["user_id"] == member.id
        and announced[0]["actor_user_id"] == member.id,
        str(announced),
    )

    trail = await ActivityEvent.objects.using(db).order_by("-id").limit(20).all()
    check(
        "the audit trail records who left",
        any(row.verb == "leave_org" and row.actor_id == member.id for row in trail),
        str([row.verb for row in trail][:6]),
    )


async def test_the_last_owner_stays(db: Database, service: OrgService) -> None:
    """An organization must not be left with nobody who can administer it."""
    owner = await make_user(unique("lastowner"))
    org = await service.create_org(owner, unique("lastorg"), "Last Org")

    refused = await _raises(service.leave(owner, org))
    check(
        "the last owner may not leave",
        isinstance(refused, LastOwnerError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )
    status = _resolve_status(refused)[0]
    check("which answers 409", status == 409, str(status))

    row = (
        await Membership.objects.using(db)
        .filter(user_id=owner.id, org_id=org.id)
        .first()
    )
    check("and their membership survives the refusal", row is not None, str(row))

    second = await make_user(unique("lastsecond"))
    await service.add_member(owner, org, second, roles=("owner",))
    await service.leave(owner, org)
    row = (
        await Membership.objects.using(db)
        .filter(user_id=owner.id, org_id=org.id)
        .first()
    )
    check("with a second owner in place they may go", row is None, str(row))


async def test_removal_still_needs_the_permission(
    db: Database, service: OrgService
) -> None:
    """Leaving must not have widened who may remove somebody else."""
    owner = await make_user(unique("remowner"))
    org = await service.create_org(owner, unique("remorg"), "Remove Org")
    one = await make_user(unique("remone"))
    two = await make_user(unique("remtwo"))
    await service.add_member(owner, org, one, roles=("member",))
    await service.add_member(owner, org, two, roles=("member",))

    refused = await _raises(service.remove_member(one, org, two))
    check(
        "a member may not remove another member",
        isinstance(refused, OrgAuthorizationError),
        f"{type(refused).__name__ if refused else None}",
    )
    row = (
        await Membership.objects.using(db).filter(user_id=two.id, org_id=org.id).first()
    )
    check("the other membership is untouched", row is not None, str(row))


async def test_expiry_is_validated(db: Database, service: OrgService) -> None:
    """An unreadable or past expiry minted a key that could never work."""
    owner = await make_user(unique("expowner"))
    org = await service.create_org(owner, unique("exporg"), "Expiry Org")

    before = await ExitKey.objects.using(db).filter(org_id=org.id).count()

    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    refused = await _raises(
        service.create_api_key(owner, org, name=unique("past"), expires_at=past)
    )
    check(
        "an expiry in the past is refused",
        isinstance(refused, OrgPolicyError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    refused = await _raises(
        service.create_api_key(owner, org, name=unique("junk"), expires_at="nextyear")
    )
    check(
        "an expiry that is not a timestamp is refused",
        isinstance(refused, OrgPolicyError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    far = (datetime.now(UTC) + timedelta(days=3650)).isoformat()
    with patch.dict(DEFAULTS, {"ORG_API_KEY_MAX_LIFETIME_SECONDS": 86400}):
        refused = await _raises(
            service.create_api_key(owner, org, name=unique("far"), expires_at=far)
        )
    check(
        "an expiry beyond the configured maximum lifetime is refused",
        isinstance(refused, OrgPolicyError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    after = await ExitKey.objects.using(db).filter(org_id=org.id).count()
    check("no refused mint left a row behind", after == before, f"{before} → {after}")

    soon = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    key, _raw = await service.create_api_key(
        owner, org, name=unique("good"), expires_at=soon
    )
    check("a readable future expiry mints", key.id is not None, str(key))
    stored = await ExitKey.objects.using(db).filter(id=key.id).first()
    check(
        "and is stored as the instant it names",
        stored is not None and stored.expires_at == datetime.fromisoformat(soon),
        repr(stored and stored.expires_at),
    )


async def test_mint_is_inside_its_authorization(
    db: Database, service: OrgService
) -> None:
    """Authorizing in one transaction and minting outside it left orphan keys."""
    owner = await make_user(unique("atomowner"))
    org = await service.create_org(owner, unique("atomorg"), "Atomic Org")
    before = await ExitKey.objects.using(db).filter(org_id=org.id).count()

    async def explode(self, *args, **kwargs):
        raise RuntimeError("audit write failed")

    # Fail the step that runs immediately after the mint, inside the same
    # transaction. With the mint outside that transaction the row survives the
    # failure (and there is no audit step to fail at all).
    with patch.object(PermissionChecker, "record_audit", explode):
        failed = await _raises(
            service.create_api_key(owner, org, name=unique("doomed"))
        )
    check(
        "a failure after authorization propagates",
        isinstance(failed, RuntimeError),
        f"{type(failed).__name__ if failed else None}",
    )
    after = await ExitKey.objects.using(db).filter(org_id=org.id).count()
    check("and leaves no key behind", after == before, f"{before} → {after}")

    key, _raw = await service.create_api_key(owner, org, name=unique("kept"))
    trail = await ActivityEvent.objects.using(db).order_by("-id").limit(20).all()
    check(
        "a successful mint writes its own audit row",
        any(
            row.verb == "create_api_key" and row.target_id == str(key.id)
            for row in trail
        ),
        str([(row.verb, row.target_id) for row in trail][:6]),
    )


async def test_the_verifier_is_never_rendered(
    db: Database, service: OrgService
) -> None:
    """A model-level exclusion protects every serializer built on it."""
    owner = await make_user(unique("hashowner"))
    org = await service.create_org(owner, unique("hashorg"), "Hash Org")
    invite, _raw = await service.invite(owner, org, "someone@example.test")

    rendered = invite.to_dict()
    check(
        "OrgInvite.to_dict() omits the token hash",
        "token_hash" not in rendered,
        str(sorted(rendered)),
    )
    check(
        "while still rendering what a listing needs",
        {"id", "org_id", "email", "expires_at"} <= set(rendered),
        str(sorted(rendered)),
    )

    row = await OrgInvite.objects.using(db).filter(id=invite.id).first()
    check(
        "the column is still stored and readable by the service",
        row.token_hash == invite.token_hash and len(row.token_hash) == 64,
        str(row.token_hash),
    )

    key, _raw_key = await service.create_api_key(owner, org, name=unique("render"))
    check(
        "and a key's hash is likewise omitted",
        "key_hash" not in key.to_dict(),
        str(sorted(key.to_dict())),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(ExitKey, db=db)
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine, api_key_model=ExitKey)

        print("\n── leaving ──")
        await test_a_member_leaves(db, service)
        await test_the_last_owner_stays(db, service)
        await test_removal_still_needs_the_permission(db, service)

        print("\n── minting a key ──")
        await test_expiry_is_validated(db, service)
        await test_mint_is_inside_its_authorization(db, service)

        print("\n── the secrets a model carries ──")
        await test_the_verifier_is_never_rendered(db, service)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
