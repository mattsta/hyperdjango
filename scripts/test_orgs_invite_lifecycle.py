# hyper-test: db_isolated
"""An invitation can be seen, withdrawn and resent — and its token is signed.

The invitation surface was create-and-accept. An administrator could not see
who had been invited, and an invitation sent to the wrong address could not be
withdrawn: it stayed acceptable until it expired, which is a live bearer
credential nobody could take back. Deleting the row from the admin was the only
approximation, and it erased who had sent it along with the credential.

Separately, the token was signed only when somebody handed ``OrgService`` a
``TokenEngine``, and nothing did — ``install_organizations`` had no parameter
for one. So the unsigned branch was not an escape hatch, it was the only path
every shipped application took, and a forged token could only be refused by
hashing it and issuing a SELECT. The stored value is the SHA-256 of the
reference, so anyone who learned a reference (a leaked backup of an outbound
mail queue, a proxy log, a copied link) could present it directly.

What this proves, against a real database:

- ``list_invites`` returns the live invitations, hides the finished ones unless
  asked, refuses a caller who may not invite, and never yields a token hash;
- ``revoke_invite`` makes the token stop working, MARKS the row rather than
  deleting it (so who invited and who withdrew both survive), refuses an
  invitation belonging to another organization as if it did not exist, and
  fires ``invite_revoked``;
- ``resend_invite`` issues a working token, kills the previous one, keeps the
  address, and refuses an invitation that has ended;
- the token an invitee receives is SIGNED: presenting the stored reference
  itself — the exact string whose hash the row holds — is refused, and so is a
  token signed with a different key.

Reverting the signing (taking the raw reference when no engine is configured)
fails "the bare reference is not a token"; reverting the lifecycle methods
fails every check above them.

Run: uv run hyper-test orgs_invite_lifecycle
"""

import asyncio
import hashlib

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import (
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    InviteConsumedError,
    InviteError,
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.orgs.signals import invite_revoked
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)

ENGINE = TokenEngine(
    keys=[SigningKey(secret="orgs-invite-lifecycle-secret-0123456789", version=1)]
)
OTHER_ENGINE = TokenEngine(
    keys=[SigningKey(secret="orgs-invite-lifecycle-OTHER-0123456789", version=1)]
)

_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
    )


async def _raises(coro) -> Exception | None:
    """The exception a coroutine raised, or None if it returned."""
    try:
        await coro
    except Exception as exc:
        return exc
    return None


async def test_tokens_are_signed(db: Database, service: OrgService) -> None:
    """The stored reference must not be usable as the token."""
    owner = await make_user(unique("signowner"))
    org = await service.create_org(owner, unique("signorg"), "Sign Org")
    invitee = await make_user(unique("signinvitee"))
    invite, raw_token = await service.invite(owner, org, invitee.email)

    reference = ENGINE.decode_ref(raw_token)
    check(
        "the token carries the reference the row hashed",
        reference is not None
        and hashlib.sha256(reference.encode("utf-8")).hexdigest() == invite.token_hash,
        f"{reference!r} vs {invite.token_hash}",
    )

    # The heart of it: the bare reference matches the stored hash exactly, so
    # an unsigned path would accept it. A signed one refuses it before any
    # database read happens at all.
    refused = await _raises(service.accept_invite(invitee, reference))
    check(
        "the bare reference is not a token",
        isinstance(refused, InviteError)
        and not isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    forged = OTHER_ENGINE.encode_ref(reference)
    refused = await _raises(service.accept_invite(invitee, forged))
    check(
        "a token signed with another key is refused",
        isinstance(refused, InviteError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    refused = await _raises(service.accept_invite(invitee, raw_token[:-4]))
    check(
        "a truncated token is refused",
        isinstance(refused, InviteError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    membership = await service.accept_invite(invitee, raw_token)
    check(
        "the signed token the invitee was given works",
        membership.org_id == org.id and membership.user_id == invitee.id,
        str(membership),
    )


async def test_listing(db: Database, service: OrgService) -> None:
    """An administrator could not see who had been invited."""
    owner = await make_user(unique("listowner"))
    org = await service.create_org(owner, unique("listorg"), "List Org")
    first, _ = await service.invite(owner, org, "one@example.test")
    second, _ = await service.invite(owner, org, "two@example.test")

    rows = (await service.list_invites(owner, org)).items
    check(
        "both live invitations are listed, newest first",
        [r.id for r in rows] == [second.id, first.id],
        str([r.id for r in rows]),
    )

    other_owner = await make_user(unique("listother"))
    other = await service.create_org(other_owner, unique("listorgb"), "Other")
    await service.invite(other_owner, other, "elsewhere@example.test")
    rows = (await service.list_invites(owner, org)).items
    check(
        "another organization's invitations are not in this listing",
        [r.id for r in rows] == [second.id, first.id],
        str([r.id for r in rows]),
    )

    stranger = await make_user(unique("liststranger"))
    refused = await _raises(service.list_invites(stranger, org))
    check(
        "a non-member may not see who has been invited",
        isinstance(refused, OrgAuthorizationError),
        f"{type(refused).__name__ if refused else None}",
    )

    await service.revoke_invite(owner, org, first.id)
    rows = (await service.list_invites(owner, org)).items
    check(
        "a withdrawn invitation drops out of the live listing",
        [r.id for r in rows] == [second.id],
        str([r.id for r in rows]),
    )
    rows = (await service.list_invites(owner, org, include_finished=True)).items
    check(
        "include_finished brings it back",
        {r.id for r in rows} == {first.id, second.id},
        str([r.id for r in rows]),
    )

    rendered = rows[0].to_dict()
    check(
        "a listed invitation carries no token hash",
        "token_hash" not in rendered,
        str(sorted(rendered)),
    )


async def test_revocation(db: Database, service: OrgService) -> None:
    """A mis-sent invitation stayed valid until it expired."""
    owner = await make_user(unique("revowner"))
    org = await service.create_org(owner, unique("revorg"), "Revoke Org")
    wrong = await make_user(unique("revwrong"))
    invite, raw_token = await service.invite(owner, org, wrong.email)

    announced: list[dict[str, object]] = []

    async def receiver(sender, **kwargs):
        announced.append(kwargs)

    invite_revoked.connect(receiver, dispatch_uid="invite-lifecycle-revoked")
    try:
        await service.revoke_invite(owner, org, invite.id)
    finally:
        invite_revoked.disconnect(dispatch_uid="invite-lifecycle-revoked")

    refused = await _raises(service.accept_invite(wrong, raw_token))
    check(
        "the withdrawn token stops working",
        isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    row = await OrgInvite.objects.using(db).filter(id=invite.id).first()
    check(
        "the row survives, marked rather than deleted",
        row is not None
        and row.revoked_at is not None
        and row.revoked_by_user_id == owner.id
        and row.invited_by_user_id == owner.id,
        str(row),
    )
    check(
        "the withdrawal is announced with the address it was sent to",
        len(announced) == 1 and announced[0]["email"] == wrong.email,
        str(announced),
    )

    refused = await _raises(service.revoke_invite(owner, org, invite.id))
    check(
        "withdrawing twice is refused",
        isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}",
    )

    other_owner = await make_user(unique("revother"))
    other = await service.create_org(other_owner, unique("revorgb"), "Other")
    mine, _ = await service.invite(owner, org, "still@example.test")
    refused = await _raises(service.revoke_invite(other_owner, other, mine.id))
    check(
        "an invitation of another organization is not found, not forbidden",
        isinstance(refused, InviteError)
        and not isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )
    row = await OrgInvite.objects.using(db).filter(id=mine.id).first()
    check("and it is untouched", row.revoked_at is None, str(row))


async def test_resend(db: Database, service: OrgService) -> None:
    """There was no way to send the same invitation again."""
    owner = await make_user(unique("resowner"))
    org = await service.create_org(owner, unique("resorg"), "Resend Org")
    invitee = await make_user(unique("resinvitee"))
    invite, first_token = await service.invite(owner, org, invitee.email)

    again, second_token = await service.resend_invite(owner, org, invite.id)
    check(
        "the new token differs from the one it replaces",
        second_token != first_token,
        "identical tokens",
    )
    check(
        "the invitation is the same row, to the same address",
        again.id == invite.id and again.email == invite.email,
        f"{again.id} {again.email}",
    )

    refused = await _raises(service.accept_invite(invitee, first_token))
    check(
        "the previous token is dead",
        isinstance(refused, InviteError),
        f"{type(refused).__name__ if refused else None}: {refused}",
    )

    membership = await service.accept_invite(invitee, second_token)
    check(
        "the fresh token works",
        membership.org_id == org.id and membership.user_id == invitee.id,
        str(membership),
    )

    refused = await _raises(service.resend_invite(owner, org, invite.id))
    check(
        "an accepted invitation cannot be resent",
        isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}",
    )

    withdrawn, _ = await service.invite(owner, org, "gone@example.test")
    await service.revoke_invite(owner, org, withdrawn.id)
    refused = await _raises(service.resend_invite(owner, org, withdrawn.id))
    check(
        "a withdrawn invitation cannot be resent",
        isinstance(refused, InviteConsumedError),
        f"{type(refused).__name__ if refused else None}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine, invite_engine=ENGINE)

        print("\n── the token is signed ──")
        await test_tokens_are_signed(db, service)

        print("\n── seeing who was invited ──")
        await test_listing(db, service)

        print("\n── withdrawing an invitation ──")
        await test_revocation(db, service)

        print("\n── sending it again ──")
        await test_resend(db, service)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
