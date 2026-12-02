"""Organization lifecycle signals — the one place they are declared.

Every signal here is fired by :class:`~hyperdjango.orgs.service.OrgService`
AFTER the transaction that caused it commits, so a receiver never observes a
membership, invite or ownership change that a later rollback erases. Dispatch
is robust (a raising receiver is logged, never propagated), because the write
has already happened and cannot be undone by a notification failure.

``sender`` is always the organization id, so a receiver can filter on the
organization without unpacking kwargs.

:data:`subscription_changed` is declared by
:mod:`hyperdjango.orgs.plans` — plans own the subscription write — and is
re-exported here so an application connects every organization signal from one
module.

Usage:
    from hyperdjango.orgs.signals import membership_changed, org_created

    @org_created.connect
    async def seed_workspace(sender, **kwargs):
        await Workspace.objects.create(org_id=kwargs["org_id"])

    @membership_changed.connect
    async def notify(sender, **kwargs):
        if kwargs["action"] == "removed":
            await mail(kwargs["user_id"], f"removed from {sender}")
"""

from hyperdjango.orgs.plans import subscription_changed
from hyperdjango.signals import Signal

org_created = Signal("org_created")
"""An organization was created.

kwargs: ``org_id``, ``org`` (the :class:`~hyperdjango.orgs.models.Organization`),
``actor_user_id``, ``personal``.
"""

org_changed = Signal("org_changed")
"""An organization's own state changed — one signal for the whole row rather
than one per flag, so a receiver connects once and switches on ``action``.

kwargs: ``org_id``, ``org`` (the :class:`~hyperdjango.orgs.models.Organization`
as it now stands), ``actor_user_id``, and ``action`` — one of
``"deactivated"``, ``"reactivated"``, ``"suspended"``, ``"unsuspended"``,
``"deletion_scheduled"``, ``"deletion_canceled"``, ``"settings_changed"``,
``"renamed"``. ``"settings_changed"`` also carries ``keys`` and
``public_keys`` (the names written); ``"renamed"`` carries ``old_slug`` and
``new_slug``.

Taking an organization out of service is a kill switch: nothing in it
resolves, and the policy generation is raised with it, so live sessions
re-materialize without it on their next request.
"""

org_purging = Signal("org_purging")
"""An organization whose deletion grace ran out is being deleted — NOW, inside
the purge's transaction, before its row goes.

kwargs: ``org_id``, ``org`` (the row), and ``db`` — the transaction. This is
the one signal here sent BEFORE commit, on purpose: it is where an application
deletes its own ``TenantMixin`` rows for the organization, on ``db``, so they
go in the same transaction as the organization and a failure leaves both.
Dispatch is fail-fast (``Signal.send``): a receiver that raises vetoes the
purge, which rolls back and is retried on the next run.
"""

org_purged = Signal("org_purged")
"""An organization was deleted after its grace period. Fired after COMMIT.

kwargs: ``org_id``, ``slug``, ``actor_user_id``.
"""

membership_changed = Signal("membership_changed")
"""A user's membership of an organization changed.

kwargs: ``org_id``, ``user_id``, ``action`` — one of ``"added"``,
``"removed"``, ``"roles_changed"``, ``"suspended"``, ``"unsuspended"``,
``"default_changed"`` — ``roles``, the role names the membership holds after
the change (empty for ``"removed"``), and ``actor_user_id``, who made it.

``user_id`` is who the change happened TO; ``actor_user_id`` is who made it.
They are the same only when a user acted on their own membership — accepting
an invitation, choosing a default. Without the second an application building
its own trail from these signals records that a member was added and never by
whom, which is the question such a trail exists to answer.
"""

org_switched = Signal("org_switched")
"""A session's active organization changed.

kwargs: ``org_id``, ``user_id``, ``previous_org_id``.
"""

invite_created = Signal("invite_created")
"""An invitation was issued. The raw token is deliberately NOT a kwarg: it is
returned once to the caller that issued it and never broadcast.

kwargs: ``org_id``, ``invite``, ``email``, ``roles``, ``actor_user_id``.
"""

invite_accepted = Signal("invite_accepted")
"""An invitation was accepted and the membership exists.

kwargs: ``org_id``, ``user_id``, ``invite``, ``roles``.
"""

invite_revoked = Signal("invite_revoked")
"""An invitation was withdrawn before anyone accepted it.

kwargs: ``org_id``, ``invite`` (the row, now carrying ``revoked_at`` and
``revoked_by_user_id``), ``email``, ``actor_user_id``.

The counterpart of :data:`invite_created`. Issuing a bearer credential was
announced and withdrawing one was not, so an application that emails the
invitation when it is created had no event on which to tell the recipient the
link is dead, or to undo whatever it provisioned in anticipation.

A RESEND does not fire this: the invitation stays live, and its new token is
announced as :data:`invite_created` again — because what a receiver has to act
on is the same thing either way, an invitation to deliver.
"""

api_key_created = Signal("api_key_created")
"""An API key was minted for an organization. The raw key is deliberately NOT
a kwarg: it is returned once to the caller that minted it and never broadcast.

kwargs: ``org_id``, ``api_key`` (the saved key row), ``name``, ``scopes``,
``actor_user_id``.
"""

api_key_revoked = Signal("api_key_revoked")
"""An organization API key stopped working.

kwargs: ``org_id``, ``key_id`` (None when a sweep revoked several at once),
``key_prefix`` (the non-secret display prefix, empty for a sweep), ``count``
(how many keys the revocation covered), ``actor_user_id`` (None when the
revocation came from a path that names no actor) and ``reason`` — one of
``"revoked"`` (one key, deliberately) or ``"member_removed"`` (a departing
member's keys).

The counterpart of :data:`api_key_created`. Minting a credential was
announced and withdrawing one was not, so an application could notify on the
half that grants access and not on the half that takes it away.

Fired after the write commits, like every other signal here: a caller
revoking inside a transaction passes ``announce=False`` and announces from
its own post-commit effects.
"""

ownership_transferred = Signal("ownership_transferred")
"""An organization's owner changed.

kwargs: ``org_id``, ``from_user_id``, ``to_user_id``.
"""

__all__ = [
    "api_key_created",
    "api_key_revoked",
    "invite_accepted",
    "invite_created",
    "invite_revoked",
    "membership_changed",
    "org_changed",
    "org_created",
    "org_purged",
    "org_purging",
    "org_switched",
    "ownership_transferred",
    "subscription_changed",
]
