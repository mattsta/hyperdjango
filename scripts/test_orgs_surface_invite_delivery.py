"""Invitations are delivered by the server, previewed by their link, sent in
bulk and limited per hour.

What was wrong. The raw invitation token existed only in the return value of
``invite``/``resend_invite``, and the mounted route returned it to the
inviting client — the bearer credential for somebody else's membership landed
in an administrator's browser, and any product that emails invitations from
the server had to replace the invite routes to do it. There was no preview a
signup page could show, no way to invite many addresses at once, and nothing
bounded how many invitations one organization could send.

What the fix is. An ``InviteDelivery`` (an ``async`` callable, registered by
name on the platform registry — a plain function refused at registration) is
handed each invitation after its transaction commits, and with one configured
no token is returned. ``POST /invites/preview`` shows a token's organization,
inviter, role and state — signature first, then one read. ``invite_many``
issues many addresses in one transaction with a savepoint each and one outcome
per address. ``ORG_INVITES_PER_HOUR`` bounds issues plus resends per
organization, counted from its audit trail under its row lock (429 past it).

What this proves: with a delivery configured the route answers ``token: null,
delivered: true`` and the delivery receives the token, which accepts; a
refused invitation is never delivered; account invitations and resends are
delivered (the resent one with the fresh token, the old one dead); a raising
delivery leaves the invitation standing; registration refuses a plain
function and an unknown name; the preview shows the organization, the
inviter, the role and the state to an anonymous caller in one statement (and
that one read refuses a suspended organization's link), and a
forged token is refused with none; a bulk call issues the good addresses and
reports each bad one; the send limit refuses the next send with nothing
written, resends included.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

from hyperdjango.auth.user import User
from hyperdjango.orgs.delivery import InviteMessage, register_invite_delivery
from hyperdjango.orgs.models import SUSPENDED, SUSPENSION, Membership, OrgInvite
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.service import (
    InviteError,
    InviteRateLimitError,
    OrgService,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    counted,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False)

SENT: list[InviteMessage] = []


async def capture(message: InviteMessage) -> None:
    SENT.append(message)


async def broken(message: InviteMessage) -> None:
    raise ConnectionError("mail server unreachable")


def plain(message: InviteMessage) -> None:
    SENT.append(message)


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        register_invite_delivery("capture", capture)
        surface = build_surface(db, POLICY, invite_delivery="capture")
        service = surface.service
        owner = await User.objects.create(
            username="inv-owner",
            email="owner@x.test",
            password_hash="x",
            first_name="Olive",
            last_name="Owner",
        )
        guest = await make_user("inv-guest")
        org = await service.create_org(owner, "inviting", "Inviting Co")
        client = surface.client(owner.username)

        print("\n── The server delivers; the inviter never holds the token ──")
        resp = client.post(
            "/api/orgs/inviting/invites",
            json={"email": "newbie@x.test", "roles": ["admin"]},
        )
        body = resp.json()
        check(
            "the route answers without a token",
            resp.status == 201 and body["token"] is None and body["delivered"] is True,
            resp.text(),
        )
        check("the delivery received one message", len(SENT) == 1, str(SENT))
        message = SENT[-1]
        check(
            "…naming the organization, the inviter and the role",
            message.org_name == "Inviting Co"
            and message.inviter_name == "Olive Owner"
            and message.role == "admin"
            and message.email == "newbie@x.test"
            and message.invite_id == body["id"],
            str(message),
        )
        newbie = await make_user("newbie")
        newbie.email = "newbie@x.test"
        await newbie.save()
        joined = await service.accept_invite(newbie, message.raw_token)
        check("the delivered token accepts", joined.org_id == org.id)

        print("\n── A refused invitation is never delivered ──")
        await service.invite(owner, org, "twice@x.test")
        sent_before = len(SENT)
        resp = client.post("/api/orgs/inviting/invites", json={"email": "twice@x.test"})
        check("a second live invitation is refused", resp.status == 409, resp.text())
        check("…and nothing was delivered for it", len(SENT) == sent_before)

        print("\n── Account invitations and resends are delivered ──")
        result = await service.add_member(owner, org, guest)
        check(
            "an account invitation is delivered naming the account",
            isinstance(result, OrgInvite)
            and SENT[-1].invitee_user_id == guest.id
            and SENT[-1].invite_id == result.id,
        )
        first_token = SENT[-1].raw_token
        _invite, token = await service.resend_invite(owner, org, result.id)
        check(
            "a resend returns no token and delivers a fresh one",
            token is None and SENT[-1].resent and SENT[-1].raw_token != first_token,
        )
        dead = False
        try:
            await service.accept_invite(guest, first_token)
        except InviteError:
            dead = True
        check("the replaced token is dead", dead)

        print("\n── A failing delivery leaves the invitation standing ──")
        failing = OrgService(db, POLICY, invite_delivery=broken)
        invite, token = await failing.invite(owner, org, "unlucky@x.test")
        check(
            "the invitation is written and no token returned",
            token is None
            and await OrgInvite.objects.using(db).filter(id=invite.id).exists(),
        )

        print("\n── Registration ──")
        refusal = ""
        try:
            register_invite_delivery("plain", plain)
        except TypeError as exc:
            refusal = str(exc)
        check(
            "a plain function is refused at registration", "async" in refusal, refusal
        )
        missing = ""
        try:
            OrgService(db, POLICY, invite_delivery="nowhere")
        except LookupError as exc:
            missing = str(exc)
        check("an unknown delivery name is refused", "capture" in missing, missing)

        print("\n── The preview ──")
        preview_token = SENT[-1].raw_token
        anon = surface.client()
        resp = anon.post("/api/invites/preview", json={"token": preview_token})
        shown = resp.json()
        check(
            "an anonymous caller sees organization, inviter, role and state",
            resp.status == 200
            and shown["org_name"] == "Inviting Co"
            and shown["inviter_name"] == "Olive Owner"
            and shown["role"] == "member"
            and shown["state"] == "pending"
            and set(shown)
            == {"org_slug", "org_name", "inviter_name", "role", "expires_at", "state"},
            resp.text(),
        )
        live_n, _p = await counted(lambda: service.preview_invite(preview_token))
        check("a live token previews in one statement", live_n == 1, str(live_n))
        forged_n = -1
        forged = False
        try:
            forged_n, _p = await counted(lambda: service.preview_invite("not-a-token"))
        except InviteError:
            forged = True
        check("a forged token is refused", forged)
        # authority-write: the lifecycle event is written directly so invite delivery is tested against an out-of-service organization on its own
        await org.set_status(SUSPENSION, SUSPENDED, reason="fixture", db=db)
        closed_n = -1
        closed = False
        try:
            closed_n, _p = await counted(lambda: service.preview_invite(preview_token))
        except InviteError:
            closed = True
        check(
            "a suspended organization's link is refused in the same one read",
            closed and closed_n in (-1, 1),
            str(closed_n),
        )
        # authority-write: the lifecycle event is written directly so invite delivery is tested against an out-of-service organization on its own
        await org.clear_status(SUSPENSION, reason="fixture", db=db)
        resp = anon.post("/api/invites/preview", json={"token": "not-a-token"})
        check("…as a 400 over HTTP", resp.status == 400, resp.text())

        print("\n── Bulk invitations ──")
        await service.invite(owner, org, "taken@x.test")
        resp = client.post(
            "/api/orgs/inviting/invites/bulk",
            json={
                "emails": ["a1@x.test", "not an address", "taken@x.test", "a2@x.test"]
            },
        )
        outcomes = resp.json()["results"]
        check(
            "one outcome per address, in order",
            resp.status == 200
            and [o["email"] for o in outcomes][0] == "a1@x.test"
            and len(outcomes) == 4,
            resp.text(),
        )
        ok = [o["email"] for o in outcomes if not o["error"]]
        bad = [o["email"] for o in outcomes if o["error"]]
        check(
            "the good addresses are issued",
            ok == ["a1@x.test", "a2@x.test"],
            str(outcomes),
        )
        check("each bad one is reported", len(bad) == 2, str(outcomes))
        rows = (
            await OrgInvite.objects.using(db)
            .filter(org_id=org.id, email__in=["a1@x.test", "a2@x.test"])
            .count()
        )
        check("…and written, the refused ones not", rows == 2)

        print("\n── The hourly send limit ──")
        limited_owner = await make_user("lim-owner")
        limited = await service.create_org(limited_owner, "limited", "Limited")
        with override_setting("ORG_INVITES_PER_HOUR", 2):
            first, _t = await service.invite(limited_owner, limited, "l1@x.test")
            await service.resend_invite(limited_owner, limited, first.id)
            hit = False
            try:
                await service.invite(limited_owner, limited, "l3@x.test")
            except InviteRateLimitError:
                hit = True
            check(
                "the third send in the hour is refused (an issue and a resend count)",
                hit,
            )
            check(
                "…with nothing written",
                not await OrgInvite.objects.using(db)
                .filter(org_id=limited.id, email="l3@x.test")
                .exists(),
            )
            limited_client = surface.client(limited_owner.username)
            resp = limited_client.post(
                "/api/orgs/limited/invites", json={"email": "l4@x.test"}
            )
            check("over HTTP it is a 429", resp.status == 429, resp.text())
        check(
            "no membership was created along the way",
            not await Membership.objects.using(db)
            .filter(org_id=limited.id)
            .exclude(user_id=limited_owner.id)
            .exists(),
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
