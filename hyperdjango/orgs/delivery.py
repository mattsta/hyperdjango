"""Invitation delivery — how an invitation reaches the person it invites.

An invitation is a bearer credential: its raw token is what the invitee
presents to join. Without a delivery the layer can only hand that token back
to whoever issued the invitation, and the routes did — so the credential for
somebody else's membership landed in an administrator's browser, and every
product that emails its invitations from the server had to replace the invite
routes to do it.

A delivery is an ``async`` callable taking one :class:`InviteMessage`. With one
configured, :class:`~hyperdjango.orgs.service.OrgService` hands it every
invitation it issues or resends — account invitations included — AFTER the
transaction that wrote the invitation commits (a rolled-back invitation is
never sent), and returns no token to the caller: the only copy leaves through
the delivery. A delivery that raises is logged and counted
(``hyperdjango_org_invites_total{result="delivery_failed"}``); the invitation
stands and a resend delivers it again.

Deliveries are registered by name on the platform's registry, so a plugin
publishes one and an application selects it by name
(``install_organizations(invite_delivery="mail")``) or passes a callable
directly. Registration refuses a plain function: the service awaits the call.

This is deliberately not built on :mod:`hyperdjango.webhooks`. That module's
outbox stores every body so it can retry it, and an invitation's body is the
bearer token, which must exist nowhere but in the message; an invitation also
goes to a person, not to a URL an owner registered. A delivery that should
reach another system calls it from here, with its own retry policy.

Usage:
    from hyperdjango.orgs.delivery import InviteMessage, register_invite_delivery

    async def mail_invite(message: InviteMessage) -> None:
        link = f"https://app.example/join?token={message.raw_token}"
        await send_mail(message.email, f"Join {message.org_name}", link)

    register_invite_delivery("mail", mail_invite)
    install_organizations(app, invite_delivery="mail")
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.extensions import Registry, require_async_callable


@dataclass(slots=True, frozen=True)
class InviteMessage:
    """Everything a delivery needs to send one invitation.

    Attributes:
        invite_id: The invitation's id.
        org_id / org_slug / org_name: The organization it invites into.
        email: The address it is addressed to; empty for an invitation bound
            to an account (``invitee_user_id``), whose address is the
            account's own.
        invitee_user_id: The account an account invitation names, else None.
        role: The role it confers on acceptance, by catalog name.
        inviter_user_id / inviter_name: Who issued it, as the invitee is shown.
        raw_token: The bearer credential. It exists here and nowhere else —
            never in the database, a log line or a signal — so a delivery must
            not log it either.
        expires_at: When it stops being acceptable.
        resent: True for a resend (the previous token is already dead).
    """

    invite_id: int
    org_id: int
    org_slug: str
    org_name: str
    email: str
    invitee_user_id: int | None
    role: str
    inviter_user_id: int | None
    inviter_name: str
    raw_token: str
    expires_at: datetime
    resent: bool = False


type InviteDelivery = Callable[[InviteMessage], Awaitable[None]]
"""An awaitable that sends one invitation."""


_DELIVERIES: Registry[str, InviteDelivery] = Registry(
    subject="invitation delivery", call="register_invite_delivery"
)


def register_invite_delivery(
    name: str, deliver: InviteDelivery, *, replace: bool = False
) -> InviteDelivery:
    """Publish an invitation delivery under ``name``.

    Duplicate policy is the platform's: the same callable twice is a no-op, a
    different one under a bound name raises unless ``replace=True``.

    Raises:
        TypeError: ``deliver`` is not an ``async`` callable — the service
            awaits it, and a plain function would fail inside the commit hook,
            far from here.
    """
    require_async_callable(deliver, owner="register_invite_delivery", param="deliver")
    return _DELIVERIES.register(name, deliver, replace=replace)


def invite_delivery(name: str) -> InviteDelivery:
    """The delivery registered as ``name``.

    Raises:
        LookupError: Nothing is registered under it; the message names what is.
    """
    found = _DELIVERIES.get(name)
    if found is None:
        known = ", ".join(sorted(_DELIVERIES.snapshot())) or "none"
        raise LookupError(
            f"no invitation delivery is registered as {name!r} (registered: "
            f"{known}); register one with register_invite_delivery()."
        )
    return found


def resolve_invite_delivery(
    given: InviteDelivery | str | None, *, owner: str
) -> InviteDelivery | None:
    """``given`` as a delivery: a registered name looked up, a callable checked
    to be ``async``, None left as none."""
    if given is None:
        return None
    if isinstance(given, str):
        return invite_delivery(given)
    require_async_callable(given, owner=owner, param="invite_delivery")
    return given


__all__ = [
    "InviteDelivery",
    "InviteMessage",
    "invite_delivery",
    "register_invite_delivery",
    "resolve_invite_delivery",
]
