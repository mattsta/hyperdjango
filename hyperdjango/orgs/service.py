"""The organization write authority — every membership mutation, in one place.

Membership, roles, invitations, ownership and plan binding are one subject with
four consumers (tenancy, RBAC, metering, sessions), so they get one writer.
:class:`OrgService` composes the existing authorities and never re-implements
them: roles go through :class:`~hyperdjango.auth.permissions.PermissionChecker`,
quotas and seats through :mod:`hyperdjango.orgs.plans`, meter accounts through
:mod:`hyperdjango.orgs.metering`, API-key revocation through
``OrgAPIKeyMixin.revoke_for_member`` and session invalidation through
``abump_auth_epoch``.

Four guarantees hold for every method that writes:

*Atomic.* The whole mutation — membership row, role grants, meter accounts,
subscription — runs inside ONE ``db.transaction()``. A failure anywhere leaves
no half-joined member: no membership without its roles, no roles without a
membership.

*Signals after commit.* Nothing is announced until the transaction commits, so
a receiver can never observe a change a rollback erased. Dispatch is robust and
receiver failures are logged, never propagated back into a committed write.

*Sessions catch up.* Every user whose membership or roles changed has their auth
epoch bumped after commit, so their live sessions re-materialize memberships on
the next request instead of acting on a stale snapshot. A ROLE change goes
further and drops their sessions outright through every registered store — also
after commit, because the permission checker doing the writing is handed this
module's post-commit sink instead of announcing from inside the transaction.

*Attributable.* Every mutation writes a row to the RBAC audit trail naming the
actor, in the same transaction as the write, so the trail rolls back with what
it describes and "who did this" has one answer in one table.

Authorization is RBAC, not a hand-rolled role check: each method asks
``PermissionChecker.has_perm`` under the organization's tenant context for the
permission the action needs (:data:`ORG_ROLE_PERMISSIONS` is the seeded matrix).
The two exceptions are the owner invariants — an organization may never lose its
last owner, and only an owner transfers ownership — which are questions about
the ``"owner"`` role itself and are answered by role name.

Usage:
    from hyperdjango.orgs.service import OrgService, ensure_org_roles

    await ensure_org_tables(db)
    await ensure_org_roles(db)
    service = OrgService(db, policy, registry=plans, api_key_model=OrgAPIKey)

    org = await service.create_org(founder, "acme", "Acme Inc")
    await service.add_member(founder, org, teammate, roles=("admin",))
    invite, raw_token = await service.invite(founder, org, "new@acme.test")
    await service.accept_invite(newcomer, raw_token)
"""

import re
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import EllipsisType

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.audit import ActivityEvent, EntityRef
from hyperdjango.auth.permissions import (
    GroupPermGrant,
    GroupSpec,
    PermissionChecker,
    PermissionSpec,
    abump_auth_epoch,
    bump_org_generation,
    invalidate_user_sessions,
)
from hyperdjango.auth.user import (
    Group,
    GroupPermission,
    Permission,
    User,
    UserGroup,
    normalize_email,
)
from hyperdjango.conf import get_setting
from hyperdjango.database import get_db
from hyperdjango.db.pgzig_connection import IntegrityError, is_unique_violation
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.identity import check_scope_name, parse_scopes
from hyperdjango.immortal_compat import immortal
from hyperdjango.intervals import LEDGER_SPAN
from hyperdjango.keyset import KeysetPage, keyset_page
from hyperdjango.limits import PAGE_LIMIT, max_in_list
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.native._crypto import sha256_hex, token_urlsafe
from hyperdjango.orgs.api_keys import (
    OrgAPIKeyMixin,
    _notify_revocation,
)
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.delivery import (
    InviteDelivery,
    InviteMessage,
    resolve_invite_delivery,
)
from hyperdjango.orgs.export import ExportChunk, export_rows
from hyperdjango.orgs.lifecycle import in_service, in_service_sql, out_of_service
from hyperdjango.orgs.metering import (
    deactivate_member_account,
    deactivate_org_accounts,
    provision_member_account,
    provision_org_account,
)
from hyperdjango.orgs.models import (
    DEACTIVATED,
    LIFECYCLE,
    MEMBERSHIP_ENTITY,
    ORG_BLOB_COLUMNS,
    ORG_ENTITY,
    ORG_NAME_MAX_LENGTH,
    ORG_REASON_MAX_LENGTH,
    ORG_SLUG_ALIAS_LIFETIME,
    ORG_SLUG_MAX_LENGTH,
    PENDING_DELETION,
    SUSPENDED,
    SUSPENSION,
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    OrgSlugAlias,
    SubscriptionPeriod,
    SubscriptionState,
    invite_state,
    validate_org_field,
)
from hyperdjango.orgs.plans import (
    Enforcement,
    PlanRegistry,
    bind_plan_registry,
    cancel_subscription,
    check_limit,
    current_plan,
    invalidate_plan_cache,
    seat_count,
    seats_available,
    set_plan,
    set_subscription_state,
    start_trial,
    subscription_history,
)
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.principal import ServiceActor, SystemActor, audit_actor
from hyperdjango.orgs.roles import (
    ADMIN_ROLE,
    BILLING_ROLE,
    MEMBER_ROLE,
    OPERATOR_PERMISSIONS,
    ORG_PERMISSIONS,
    ORG_ROLE_PERMISSIONS,
    OWNER_RANK,
    OWNER_ROLE,
    PERM_APIKEY_CREATE,
    PERM_APIKEY_MANAGE,
    PERM_MEMBER_ADD,
    PERM_MEMBER_CHANGE_ROLES,
    PERM_MEMBER_REMOVE,
    PERM_ORG_AUDIT,
    PERM_ORG_CHANGE,
    PERM_ORG_CREATE,
    PERM_ORG_DELETE,
    PERM_ORG_OPERATE,
    PERM_ORG_VIEW,
    PERM_SUBSCRIPTION_ADMIN,
    PERM_SUBSCRIPTION_CHANGE,
    display_role,
    org_role,
    org_roles,
    role_group_name,
)
from hyperdjango.orgs.roster import (
    ROSTER_DEFAULT_PAGE,
    RosterEntry,
    count_seat_holders,
    org_listing_scope,
    seat_role_group_ids,
)
from hyperdjango.orgs.roster import active_members as roster_active_members
from hyperdjango.orgs.roster import member_roles as roster_member_roles
from hyperdjango.orgs.roster import role_holders as roster_role_holders
from hyperdjango.orgs.roster import roster as roster_page
from hyperdjango.orgs.session import switch_active_org
from hyperdjango.orgs.signals import (
    api_key_created,
    api_key_revoked,
    invite_accepted,
    invite_created,
    invite_revoked,
    membership_changed,
    org_changed,
    org_created,
    org_purged,
    org_purging,
    org_switched,
    ownership_transferred,
)
from hyperdjango.signals import Signal, log_robust_responses, post_save
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.slugs import SlugError, slugify
from hyperdjango.sqlident import qi
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKey, TenantKind, site_context
from hyperdjango.timeline import StatusEvent, StatusRecord
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime
from hyperdjango.validation.core.validator import ValidationError
from hyperdjango.write_authority import authority_objects, extend_write_authority

_membership_writes_total = _tel_metrics.CounterVec(
    "hyperdjango_org_membership_writes_total",
    "Organization membership mutations by action. The label vocabulary is the "
    "membership_changed signal's, plus the ownership transfer, so a dashboard "
    "and a signal receiver describe the same event with the same word",
    label_names=("action",),
)

_seat_rejections_total = _tel_metrics.Counter(
    "hyperdjango_org_seat_rejections_total",
    "Members refused because the organization's plan had no seat left. A plan "
    "limit biting is otherwise indistinguishable from nobody trying to grow a "
    "team",
)

_invites_total = _tel_metrics.CounterVec(
    "hyperdjango_org_invites_total",
    "Invitations by outcome. One issued and never accepted shows as 'created' "
    "with no matching 'accepted'; 'revoked' and 'resent' are the two ways an "
    "administrator changes their mind about one; the refusal labels say why "
    "one that was tried did not work",
    label_names=("result",),
)

_org_lifecycle_total = _tel_metrics.CounterVec(
    "hyperdjango_org_lifecycle_total",
    "Organizations coming into existence, going out of service and returning "
    "to it. One series rather than two because they are one question — how "
    "many tenants exist and are reachable right now — and a deactivation stops "
    "every path into an organization at once",
    label_names=("action",),
)

DEFAULT_INVITE_TTL = timedelta(days=7)

#: How long a scheduled deletion waits before the organization is purged, when
#: the owner names no grace; the least an owner may name; the most anyone may.
DEFAULT_DELETION_GRACE = timedelta(days=30)
MIN_DELETION_GRACE = timedelta(days=1)
MAX_DELETION_GRACE = timedelta(days=365)

#: The longest a rotated key keeps working beside its successor. A rotation is
#: a hand-over, not a second credential: past this, both would simply be live.
MAX_ROTATION_OVERLAP = timedelta(days=30)

#: Rows one listing call returns unless asked for another page size. A listing
#: is a page, never the table: an organization that has issued twenty thousand
#: invitations answers "which are live" with the live ones, read by the
#: database, a page at a time -- at most ``REQUEST_MAX_LIMIT`` rows
#: (:func:`hyperdjango.limits.max_limit`).
DEFAULT_LIST_PAGE = 50

#: The largest id ``User.id`` can hold, read from its column's type.
_MAX_USER_ID = row_id_ceiling(User)

#: Most live account invitations one user is shown at once.
_MAX_PENDING_INVITES = 100


def default_invite_engine() -> TokenEngine:
    """The signer for invitation tokens when no application engine was given.

    An invitation token is a bearer credential, so it is signed — always, with
    no second path. The signature is what lets a forged or tampered token be
    refused with no database read at all, which is the same guarantee the
    layer's API keys already give; an unsigned token can only be refused by
    hashing it and asking the database, so every forgery costs an indexed
    lookup and the refusal arrives from the storage layer rather than from the
    credential itself.

    The key is ``SESSION_SIGNING_KEY``, whose default is random per process. An
    application that has not configured it therefore cannot accept, in one
    process, an invitation issued by another — exactly as its sessions cannot,
    since those are signed with a per-process ``SESSION_SECRET`` under the same
    conditions. :func:`~hyperdjango.orgs.install_organizations` avoids the
    question entirely by handing the application's own ``SessionAuth`` engine
    (or one built from its configured session secret) to the service, so an
    installed layer signs invitations with the same key material it signs
    sessions with, and configuring one configures both.
    """
    return TokenEngine(
        keys=[SigningKey(secret=get_setting("SESSION_SIGNING_KEY"), version=1)]
    )


class OrgAuthorizationError(OrgPolicyError):
    """The actor may not perform this organization mutation.

    Distinct from :class:`OrgPolicyError` proper — which says the request is
    impossible under the configured shape — so an authorization failure that
    escapes a handler becomes a 403 rather than a 409.
    """


register_exception_status(OrgAuthorizationError, 403, safe_detail=True)


class LastOwnerError(OrgPolicyError):
    """The write would leave an organization with no owner.

    409, which is what it already inherited — declared explicitly so it is a
    decision rather than a consequence, and so a client can tell "you are the
    last owner, hand it over first" apart from every other conflict without
    matching on the sentence. Raised by removal, suspension, a role change that
    drops the owner role, and by a member leaving on their own.
    """


register_exception_status(LastOwnerError, 409, safe_detail=True)


class SeatLimitError(OrgPolicyError):
    """The organization's plan has no seat left for another active member.

    402 rather than the 409 it would inherit: a seat limit is not a conflict
    between two requests, it is the plan's capacity, and the only thing that
    resolves it is buying more of it or freeing a seat. A client that cannot
    tell this apart from a slug collision has no way to offer the upgrade.
    """


register_exception_status(SeatLimitError, 402, safe_detail=True)


class InviteError(OrgPolicyError):
    """An invitation token is not usable as presented.

    400 for the base case — an unknown or unsigned-badly token, which is a
    malformed credential in the request, not a conflict. The two subclasses
    below carry the causes a client can actually act on differently.
    """


register_exception_status(InviteError, 400, safe_detail=True)


class InviteConsumedError(InviteError):
    """The invitation existed and is no longer acceptable: already used, or
    expired.

    410 Gone, which is exactly what happened and exactly what the client needs
    to know — the link was real, so the next step is asking for a fresh one,
    not correcting a typo.
    """


register_exception_status(InviteConsumedError, 410, safe_detail=True)


class InviteRecipientError(InviteError):
    """The invitation is valid and live, but addressed to a different person.

    403: nothing about the token is wrong and a new one will not help. The
    caller is signed in as the wrong account, which is an authorization
    answer, and it tells no holder of the token anything they did not already
    have by holding it.
    """


register_exception_status(InviteRecipientError, 403, safe_detail=True)


class OrgValidationError(OrgPolicyError):
    """A value the write would store violates its field's declared constraint.

    400: the request carried a value the organization's model refuses — a name
    with a control character, a slug a DNS label cannot hold, a setting JSON
    cannot represent. ``field`` names which one, so a route can put it in the
    ``errors`` map and a caller can fix exactly that input.
    """

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(f"{field_name}: {message}")
        self.field = field_name
        self.message = message


register_exception_status(OrgValidationError, 400, safe_detail=True)


class UnknownUserError(OrgPolicyError):
    """The user a write names does not exist.

    404, and the same answer whether the service found no row up front or the
    database refused the membership's foreign key because the row vanished
    between the two — so the difference between "no such user" and "a race"
    is never visible to the caller.
    """


register_exception_status(UnknownUserError, 404, safe_detail=True)


class OrgInactiveError(OrgPolicyError):
    """The organization is deactivated, and this write would act inside it.

    409. A deactivated organization is out of service for every path into it —
    the routes, the resolver, the key middleware — and the write authority is
    one of those paths: an invitation accepted into it, a member added to it,
    or a key minted for it would be membership nobody can use and a seat
    consumed by it. Returning it to service (``set_org_active``) and the
    operator's billing writes are the writes that still apply.
    """


register_exception_status(OrgInactiveError, 409, safe_detail=True)


class InviteRateLimitError(OrgPolicyError):
    """The organization has sent its hour's worth of invitations.

    429: nothing is wrong with the request except when it was made. An
    invitation is an email a stranger receives in the organization's name, so
    the count (``ORG_INVITES_PER_HOUR``) is what keeps an organization from
    being a spam relay.
    """


register_exception_status(InviteRateLimitError, 429, safe_detail=True)

#: The activity verbs that send an invitation, the target kind they are
#: recorded against, and the window their count is taken over.
_SEND_ACTIONS: tuple[str, ...] = ("invite", "resend_invite")
INVITE_TARGET = "orginvite"
_SEND_WINDOW = timedelta(hours=1)

# The invitation's organization is in service, folded into the preview's one
# read so a link to a suspended or closed organization costs no second query.
_INVITE_ORG_IN_SERVICE = in_service_sql(f"{OrgInvite._meta.table}.org_id", "{idx}")


def normalize_slug(raw: str) -> str:
    """Canonicalize an organization slug to a DNS label.

    Lowercased, every run of ASCII punctuation or whitespace folded to a single
    hyphen, and hyphens trimmed from both ends. Anything else is REFUSED rather
    than deleted: a non-ASCII letter (a Cyrillic ``а`` in ``аcme``), an
    invisible or bidirectional control character. Deleting them turned one
    requested slug into a different one without saying so — ``аcme`` became
    ``cme`` — which is how a look-alike squats a real organization's shortened
    name.

    The rule is the platform's one slug rule, :func:`hyperdjango.slugs.
    slugify`, without transliteration or truncation; this adapter names the
    refusal as the ``slug`` field's.

    Raises:
        OrgValidationError: ``raw`` holds a character a slug cannot carry, is
            longer than a DNS label, or holds no slug-usable character at all.
    """
    try:
        return slugify(raw, max_length=ORG_SLUG_MAX_LENGTH)
    except SlugError as exc:
        raise OrgValidationError("slug", str(exc)) from None


def _validated(model, field_name: str, value):
    """``value`` through ``model.field_name``'s declared validator, or the
    :class:`OrgValidationError` that names the field."""
    try:
        return validate_org_field(model, field_name, value)
    except (ValueError, ValidationError) as exc:
        # ValidationError carries "field: message"; a callable validator's
        # ValueError carries only the message. Either way the field is known.
        text = str(exc)
        prefix = f"{field_name}: "
        raise OrgValidationError(field_name, text.removeprefix(prefix)) from None


def invite_address(email: str) -> str:
    """An invitation address in its stored form.

    NFC, the local part exactly as written (RFC 5321 makes it case-sensitive),
    and the domain case-folded, because a domain is not. An invitation to
    ``bob@EXAMPLE.test`` is therefore an invitation to the account whose email
    is ``bob@example.test`` — the legitimate invitee is no longer refused over
    the capitalisation of a host name.
    """
    address = normalize_email(email.strip())
    local, sep, domain = address.rpartition("@")
    if not sep:
        return address
    return f"{local}@{domain.lower()}"


async def ensure_org_roles(db=None, *, actor=None) -> dict[str, Group]:
    """Create one global group per organization role in the catalog — the
    ``owner``/``admin``/``member``/``billing`` templates plus every role an
    application registered with :func:`~hyperdjango.orgs.roles.register_org_role`
    — with its rank and the permissions it carries. Idempotent.

    The roles are GLOBAL groups (``tenant_id IS NULL``): one shared template per
    role, granted to a user *inside* an organization by a role grant carrying
    that organization's id. Each is its own group — stored under
    :func:`~hyperdjango.orgs.roles.role_group_name` (``org:admin``) with
    ``org_rank`` set — so a platform group a deployment already has under a
    template's display name (a site-wide ``admin``, say) is a different row and
    is never touched: its holders keep exactly the authority they had. A grant
    of an organization role without an organization grants nothing, and a
    group that carries no rank is refused inside an organization.

    Returns the role name → :class:`~hyperdjango.auth.user.Group` mapping,
    keyed by catalog name.

    ``actor`` names who ran it — an operator at the CLI — and the run is then
    recorded as one audit row listing the roles. Startup seeding passes none:
    it is the platform provisioning itself, not a person changing anything.
    """
    checker = PermissionChecker(db, actor=audit_actor(actor))
    group_qs = authority_objects(Group, OrgService)
    if db is not None:
        group_qs = group_qs.using(db)
    catalog = org_roles()
    labels: dict[str, str] = dict(ORG_PERMISSIONS)
    for role in catalog:
        for qualified in role.permissions:
            labels.setdefault(qualified, qualified)
    specs: list[PermissionSpec] = []
    for qualified, label in labels.items():
        model_name, _, codename = qualified.partition(".")
        specs.append(PermissionSpec(model_name, codename, label))
    permissions = await checker.ensure_permissions(specs)

    # The whole catalog in a fixed number of statements: its groups ensured by
    # one read, its missing grants written as ONE policy change — a startup
    # that finds everything in place announces nothing.
    found = await checker.ensure_groups(
        [GroupSpec(role_group_name(role.name), org_rank=role.rank) for role in catalog]
    )
    roles: dict[str, Group] = {}
    grants: list[GroupPermGrant] = []
    for role in catalog:
        group = found[(role_group_name(role.name), None)]
        # The namespace CHECK makes the found group an organization role; only
        # its rank can lag the catalog (an application re-ranked the role).
        if group.org_rank != role.rank:
            await group_qs.filter(id=group.id).update(org_rank=role.rank)
            group.org_rank = role.rank
        roles[role.name] = group
        for qualified in role.permissions:
            model_name, _, codename = qualified.partition(".")
            grants.append(GroupPermGrant(group.id, codename, model_name))
    # Only the grants not yet held: a startup that finds the catalog in place
    # writes nothing, audits nothing and raises no policy generation.
    await checker.ensure_group_perms(grants, permissions=permissions)
    if actor is not None:
        await checker.record_audit(
            "ensure_org_roles",
            # The site's organization-role catalog, which the run provisions.
            EntityRef("site", "org_roles"),
            {"roles": ",".join(sorted(roles))},
        )
    return roles


@dataclass(slots=True, frozen=True)
class OrgPublicProfile:
    """What anyone may be shown about an organization.

    The public half of the organization's configuration, and nothing about
    its members: an application serves this on pages non-members reach.
    """

    id: int
    slug: str
    name: str
    public_metadata: dict[str, JSONValue]


@dataclass(slots=True, frozen=True)
class DeletionSchedule:
    """An organization's scheduled deletion: which, and when it is purged."""

    org_id: int
    purge_after: datetime


@dataclass(slots=True, frozen=True)
class RoleCatalogEntry:
    """One role an organization may grant, as its catalog shows it.

    ``assignable`` says whether the actor who asked may confer it (its rank is
    at or below theirs); ``owned`` whether the organization defined it rather
    than the application's catalog.
    """

    name: str
    rank: int
    permissions: tuple[str, ...]
    assignable: bool
    owned: bool


@dataclass(slots=True, frozen=True)
class InviteResult:
    """One address's outcome in :meth:`OrgService.invite_many`.

    Exactly one of ``invite`` and ``error`` is set. ``token`` is the raw token
    when no delivery is configured, else None.
    """

    email: str
    invite: OrgInvite | None = None
    token: str | None = None
    error: str = ""


@dataclass(slots=True, frozen=True)
class InvitePreview:
    """What an invitation shows the person holding its link, before they sign
    in or up: which organization, who invited them, what role they would get,
    and whether it can still be accepted. Nothing about the organization's
    members."""

    org_slug: str
    org_name: str
    inviter_name: str
    role: str
    expires_at: datetime
    state: str


@dataclass(slots=True, frozen=True)
class SeatUsage:
    """How many seats an organization's members occupy, and of how many.

    ``seats`` is 0 for unlimited. ``seat_roles`` is None when every active
    member takes a seat, else the roles that do (``Plan.seat_roles``).
    """

    used: int
    seats: int
    available: bool
    seat_roles: tuple[str, ...] | None


@dataclass(slots=True)
class _PendingEffects:
    """Effects held back until the transaction that produced them commits.

    Signals, auth-epoch bumps, session invalidations and verified-key cache
    drops are all announcements of a write; announcing any of them before
    COMMIT would let a receiver — or a user's very next request — act on a
    change a rollback then erases.
    """

    signals: list[tuple[Signal, int, dict[str, object]]] = field(default_factory=list)
    # Insertion-ordered dicts used as ordered sets: a membership test on a list
    # made N touches cost N²/2 comparisons, all of it inside the transaction.
    users: dict[int, None] = field(default_factory=dict)
    sessions: dict[int, None] = field(default_factory=dict)
    invalidations: dict[tuple[str | None, int | None, int | None], None] = field(
        default_factory=dict
    )
    # Success counters, bumped only once the write they count has committed:
    # a rolled-back creation is not a creation.
    counts: list[tuple[_tel_metrics.CounterVec, tuple[str, ...]]] = field(
        default_factory=list
    )
    # Invitations to hand to the configured delivery once they are committed.
    deliveries: list[tuple[InviteDelivery, InviteMessage]] = field(default_factory=list)

    def fire(self, signal: Signal, sender: int, /, **kwargs: object) -> None:
        """Queue one signal, sent with the organization id as its sender.

        ``sender`` is positional-only so a signal may carry an ``org_id`` kwarg
        of its own without colliding with it.
        """
        self.signals.append((signal, sender, kwargs))

    def count(self, counter: _tel_metrics.CounterVec, labels: tuple[str, ...]) -> None:
        """Queue one success-counter bump for after COMMIT."""
        self.counts.append((counter, labels))

    def touch(self, user_id: int | None) -> None:
        """Queue an auth-epoch bump for a user whose access just changed."""
        if user_id is not None:
            self.users[user_id] = None

    def revoke_sessions(self, user_id: int | None) -> None:
        """Queue a FULL session invalidation for a user whose authorization
        changed: the epoch bump plus every registered session-invalidation hook.

        This is the sink an in-transaction
        :class:`~hyperdjango.auth.permissions.PermissionChecker` is given. The
        checker would otherwise fire the hooks the moment it writes a role row,
        which is before COMMIT: every store and cache is told to drop the user
        while the rows that changed are still invisible to every other
        connection, so the next request re-reads the old rows and re-caches
        them behind the drop — and a rollback leaves the user signed out of
        every device for a change that never happened.
        """
        if user_id is not None:
            self.sessions[user_id] = None

    def invalidate(
        self,
        *,
        key_hash: str | None = None,
        org_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        """Queue a verified-key cache drop for after COMMIT.

        Dropping the cache while the write is still open achieves nothing: a
        request on another connection re-reads the unchanged row and re-caches
        it, so the revoked key keeps authenticating for a full TTL past the
        commit — the window the drop exists to close.
        """
        self.invalidations[(key_hash, org_id, user_id)] = None

    async def flush(self) -> None:
        """Count, drop the caches, settle the sessions, dispatch the signals.
        After COMMIT."""
        for counter, labels in self.counts:
            counter.inc_tuple(labels)
        for key_hash, org_id, user_id in self.invalidations:
            _notify_revocation(key_hash=key_hash, org_id=org_id, user_id=user_id)
        for user_id in self.sessions:
            await invalidate_user_sessions(user_id)
        for user_id in self.users:
            # invalidate_user_sessions already bumped these; a second bump
            # would be harmless but would make the epoch count announcements
            # rather than changes.
            #
            # Awaited, not handed to the loop. The synchronous entry point
            # exists for a caller that CANNOT await — a commit handler — and
            # this one can: it raised the local counter and scheduled the
            # publish to the shared store as a task, so a mutation returned
            # with the change announced in this process and nowhere else. Every
            # other app server went on serving the authorization set the write
            # had just replaced until that task happened to run. Awaiting the
            # publish makes "the mutation returned" mean "every process can
            # see it".
            if user_id not in self.sessions:
                await abump_auth_epoch(user_id)
        for signal, sender, kwargs in self.signals:
            responses = await signal.send_robust(sender, **kwargs)
            log_robust_responses(responses, signal.name)
        for deliver, message in self.deliveries:
            await _deliver_invite(deliver, message)

    def deliver(self, deliver: InviteDelivery, message: InviteMessage) -> None:
        """Queue one invitation for its delivery, after COMMIT: an invitation
        whose transaction rolls back is never sent."""
        self.deliveries.append((deliver, message))


async def _deliver_invite(deliver: InviteDelivery, message: InviteMessage) -> None:
    """Hand one committed invitation to the delivery, and count the outcome.

    A delivery that raises is logged and counted, never propagated: the
    invitation is committed and stands, and a resend delivers it again. The
    token is never logged — the message is described by its invitation id.
    """
    try:
        await deliver(message)
    # blind-except: the invitation already committed; a delivery failure (a
    # mail server down) must not turn a successful write into an error, and it
    # is recorded — counted and logged with the invitation id — so an operator
    # sees it and the administrator can resend.
    except Exception:
        _invites_total.inc_tuple(("delivery_failed",))
        logger.exception(
            "invitation delivery failed for invite {invite_id} in organization "
            "{org_id}; the invitation stands and can be resent",
            invite_id=message.invite_id,
            org_id=message.org_id,
        )
        return
    _invites_total.inc_tuple(("delivered",))


class OrgService:
    """The single writer for organizations, memberships, invites and plans.

    Args:
        db: The database the service writes through. Every mutation opens one
            transaction on it and binds every ORM call to that transaction.
            Resolved at each use rather than captured: pass ``None`` (or a pool
            the application has not opened yet) and the service falls back to
            ``hyperdjango.database.get_db()`` — see the ``db`` property.
        policy: The product shape. ``SINGLE`` membership and ``INVITE`` signup
            are enforced here, at the write, not at the read.
        registry: Plan registry. When given, a new organization is put on the
            default plan and seat limits are enforced on every path that adds an
            active member. Without one the layer is unplanned and unseated.
        engine: Meter engine, passed through to ``plans.set_plan`` so a plan's
            metered limits are projected onto the organization's meter account.
            Independently of it, an organization and each of its active members
            always get a meter account, so usage rolls up from the day the
            organization exists rather than from the day someone remembered to
            provision it — which means the metering tables must exist
            (``MeterEngine.ensure_tables()``) wherever this service writes.
        api_key_model: The application's concrete ``OrgAPIKeyMixin`` model. When
            given, removing a member also revokes the keys they created in that
            organization — otherwise their integrations outlive the membership.
        invite_engine: Signing engine for invitation tokens. The token the
            invitee receives is signed by it so a forged or tampered token is
            rejected without a database read; only the token's hash is stored.
            There is no unsigned path: omitting one takes
            :func:`default_invite_engine`, and an installed layer is handed the
            application's own session engine.
        invite_ttl: How long an invitation stays acceptable.
        invite_delivery: How invitations reach their invitee — an ``async``
            callable taking an :class:`~hyperdjango.orgs.delivery.InviteMessage`,
            or the name it was registered under
            (:func:`~hyperdjango.orgs.delivery.register_invite_delivery`). With
            one, every invitation issued or resent is handed to it after its
            transaction commits and NO token is returned to the caller: the
            credential leaves only through the delivery. Without one, the
            caller receives the token and delivers it.
    """

    def __init__(
        self,
        db,
        policy: OrgPolicy,
        *,
        registry: PlanRegistry | None = None,
        engine=None,
        api_key_model: type[OrgAPIKeyMixin] | None = None,
        invite_engine: TokenEngine | None = None,
        invite_ttl: timedelta = DEFAULT_INVITE_TTL,
        invite_delivery: InviteDelivery | str | None = None,
    ) -> None:
        self.invite_delivery = resolve_invite_delivery(
            invite_delivery, owner="OrgService"
        )
        self._db = db
        self.policy = policy
        self.registry = registry
        self.engine = engine
        if registry is not None:
            # The plan guards are built on route decorators, long before an
            # application is configured, so they read the process's bound
            # registry at evaluation time. Building the write authority with a
            # registry is what an application does to declare its plans, so it
            # is also what binds them: one declaration, not two.
            bind_plan_registry(registry)
        self.api_key_model = api_key_model
        # Never None: an invitation token is always signed, so the invite and
        # accept paths have one shape rather than a signed one and an unsigned
        # one that behave differently under forgery.
        self.invite_engine = (
            invite_engine if invite_engine is not None else default_invite_engine()
        )
        self.invite_ttl = invite_ttl

    @property
    def db(self):
        """The database every write runs on, resolved at each use.

        The handle the service was built with is used as soon as its pool is
        open. Until then — and when it was built with none — the resolution
        falls through to :func:`hyperdjango.database.get_db`, the same
        self-connecting authority the ORM uses for a query that binds no handle,
        and the one :class:`~hyperdjango.orgs.api_keys.OrgAPIKeyAuth` already
        resolves through.

        Resolving per use rather than at construction is what lets the installer
        run before anything is connected: an application's pool is opened by the
        server lifespan, which an in-process ``TestClient`` never runs, so a
        handle captured at install time would be a pool nobody ever opened and
        every organization write would fail with "Database not connected".
        """
        db = self._db
        if db is not None and db.is_connected:
            return db
        return get_db()

    # ── Transaction plumbing ─────────────────────────────────────────────

    @asynccontextmanager
    async def _write(self, within=None):
        """One transaction plus the effects that fire when it commits.

        Yields ``(tx, effects)``. ``tx`` is the transaction-bound database
        handle — on a multiplexing event loop it is a DIFFERENT object from
        ``self.db``, owning the transaction's own connection, so every ORM call
        inside the block must bind to it with ``.using(tx)`` rather than falling
        back to the process database.

        ``within`` is a caller's open transaction handle: the write then runs
        inside it as a savepoint, on its connection, sees what it has written,
        and commits or rolls back with it; the effects fire when the OUTER
        transaction commits (``on_commit`` always waits for the outermost).
        """
        effects = _PendingEffects()
        try:
            async with (self.db if within is None else within).transaction() as tx:
                yield tx, effects
                tx.on_commit(effects.flush)
        except IntegrityError as exc:
            # The invariants are checked before the write, under the
            # organization's row lock; what still reaches a constraint is a
            # write that lost a race the lock does not cover (two creators
            # naming one slug, a user deleted between the check and the
            # membership insert). The constraint held — the answer is the
            # refusal the check would have given, never a 500.
            raise _integrity_refusal(exc) from None

    async def _lock_org(
        self, tx, org_id: int, *, require_active: bool = True
    ) -> Organization:
        """Take the organization's row lock, and return the row.

        The first statement of every write that checks an invariant and then
        acts on it. "An organization always has an active owner", "no more
        active members than seats" and "the invitation is accepted or withdrawn,
        not both" are each a read followed by a write to DIFFERENT rows — role
        grants, memberships, invitations — so two READ COMMITTED transactions
        never conflict with each other and each sees the other's precondition
        still true. Serializing every such write on the one row they all share
        makes the check and the act one step: the second writer waits here,
        and when it proceeds its check reads what the first committed.

        One statement per write — two when ``require_active`` asks whether a
        lifecycle event holds it out of service — and none on any read.

        Raises:
            OrgPolicyError: The organization does not exist.
            OrgInactiveError: It is out of service and ``require_active`` is set.
        """
        record = await self._orgs(tx).filter(id=org_id).select_for_update().first()
        if record is None:
            raise OrgPolicyError(f"organization {org_id} does not exist.")
        if require_active:
            # Read under the row lock every lifecycle write also takes, so the
            # answer cannot change before this write commits.
            held = (await out_of_service(tx, (org_id,))).get(org_id)
            if held is not None:
                raise OrgInactiveError(
                    f"organization {org_id} is out of service ({held}); it takes "
                    f"no membership, invitation or key changes until it is "
                    f"returned to service."
                )
        return record

    async def _require_user(self, tx, user_id: int) -> None:
        """Refuse a write naming a user who does not exist.

        Under ``MembershipMode.SINGLE`` the user's row is also LOCKED: "one
        active membership" spans organizations, so the organization row lock
        does not serialize two unsuspends of one user in two organizations.
        The user's own row does, and it is always taken AFTER the
        organization's, so the lock order is one order everywhere.
        """
        # An id no user column can hold names no user; asking the database
        # would be a bind error rather than a miss.
        if not 0 < user_id <= _MAX_USER_ID:
            raise UnknownUserError(f"no user {user_id}.")
        qs = User.objects.using(tx).filter(id=user_id)
        if self.policy.membership is MembershipMode.SINGLE:
            qs = qs.select_for_update()
        if not await qs.exists():
            raise UnknownUserError(f"no user {user_id}.")

    def _checker(self, tx, actor, effects: _PendingEffects) -> PermissionChecker:
        """A permission checker for one mutation, bound to its transaction.

        Two things every in-transaction checker needs and a bare
        ``PermissionChecker(tx)`` has neither of. It names the actor, so the
        role grants it writes are attributable instead of anonymous. And it
        hands its session invalidations to ``effects``, so they are announced
        once the transaction commits rather than while it is still open — the
        same discipline every other announcement in this class follows, for
        the same reason.
        """
        return PermissionChecker(
            tx, actor=audit_actor(actor), defer_invalidation=effects.revoke_sessions
        )

    # ── Row helpers ──────────────────────────────────────────────────────

    def _memberships(self, tx):
        return authority_objects(Membership, OrgService).using(tx)

    def _orgs(self, tx):
        return authority_objects(Organization, OrgService).using(tx)

    def _invites(self, tx):
        return authority_objects(OrgInvite, OrgService).using(tx)

    def _live_invites(self, tx, org_id: int):
        """One organization's invitations that can still be accepted: not
        accepted, not withdrawn, not expired — decided by the database."""
        return self._invites(tx).filter(
            org_id=org_id,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=utc_now(),
        )

    async def _membership(self, tx, user_id: int, org_id: int) -> Membership | None:
        return (
            await self._memberships(tx).filter(user_id=user_id, org_id=org_id).first()
        )

    async def _active_member_count(self, tx, org_id: int) -> int:
        return (
            await self._memberships(tx)
            .filter(org_id=org_id, state=MembershipState.ACTIVE)
            .count()
        )

    async def _has_active_membership(
        self, tx, user_id: int, *, other_than: int | None = None
    ) -> bool:
        """Whether the user is an active member of any organization (optionally
        ignoring one), the question ``MembershipMode.SINGLE`` turns on."""
        qs = self._memberships(tx).filter(user_id=user_id, state=MembershipState.ACTIVE)
        if other_than is not None:
            qs = qs.exclude(org_id=other_than)
        return await qs.count() > 0

    # ── Role helpers ─────────────────────────────────────────────────────

    async def _role_group(
        self, checker: PermissionChecker, name: str, org_id: int | None = None
    ) -> Group:
        """The group a role name means inside an organization.

        ``name`` is the catalog name (``admin``); the group is stored under
        :func:`~hyperdjango.orgs.roles.role_group_name` (``org:admin``), so a
        platform group of the same display name is never what it resolves to.
        A role the organization owns (a group created in its scope, kind and id,
        an ``org_rank`` and the namespaced name) takes precedence over the
        global template of the same name, so an application may both use the
        seeded templates and define its own per-organization roles through
        ``PermissionChecker.create_group(role_group_name(name), tenant=TenantKey.org(org),
        org_rank=...)``.

        Only an ORGANIZATION role resolves: a group carrying ``org_rank``. A
        platform group (``staff``, ``superuser``, an application's site-wide
        role) is refused by name, so nobody administering an organization can
        hand out a site-wide group scoped to it — its global permissions would
        then apply inside the organization, and its name would pass every
        role check an application makes there.

        One statement. The owned role and the template are the only rows the
        name can match in the two scopes, and ``ORDER BY tenant_id`` puts the
        owned one first — PostgreSQL sorts NULL last in ascending order — so the
        first ranked row is the answer the two lookups it replaced gave in turn.
        """
        return (await self._role_groups(checker, [name], org_id))[0]

    async def _role_groups(
        self, checker: PermissionChecker, names: Iterable[str], org_id: int | None
    ) -> list[Group]:
        """:meth:`_role_group` for several role names: the group each means,
        in the order given, read by ONE statement however many there are.

        Per name the owned role wins over the template exactly as it does for
        one — the rows come back ordered by ``tenant_id`` (NULL last) and the
        first for each name is kept. The first name that is not an
        organization role is refused by name, before anything is written.
        """
        wanted = list(names)
        if not wanted:
            return []
        scope = Q(tenant_id__isnull=True)
        if org_id is not None:
            scope = Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id) | scope
        rows = (
            await Group.objects.using(checker.db)
            .filter(
                scope,
                name__in=sorted({role_group_name(n) for n in wanted}),
                org_rank__isnull=False,
            )
            .order_by("tenant_id")
            .all()
        )
        by_name: dict[str, Group] = {}
        for group in rows:
            by_name.setdefault(group.name, group)
        resolved: list[Group] = []
        for name in wanted:
            group = by_name.get(role_group_name(name))
            if group is None:
                known = ", ".join(sorted(role.name for role in org_roles()))
                raise OrgPolicyError(
                    f"{name!r} is not an organization role. The roles an "
                    f"organization grants are {known} — register another with "
                    f"register_org_role() and run ensure_org_roles(db) at startup."
                )
            resolved.append(group)
        return resolved

    async def _rank_in(self, tx, user_id: int, org_id: int) -> int:
        """The highest organization-role rank a user holds inside one
        organization, from their organization-scoped grants; 0 for none."""
        ranks = [
            row.group_id.org_rank
            for row in await self._role_rows(tx, user_id, org_id)
            if row.group_id.org_rank is not None
        ]
        return max(ranks, default=0)

    async def _actor_rank(self, tx, actor, org_id: int) -> int:
        """The ceiling an actor confers roles under: their own highest rank in
        the organization, or unbounded for a site superuser (operating the
        platform includes administering any organization on it)."""
        if _is_platform_operator(actor):
            return OWNER_RANK
        if isinstance(actor, SystemActor):
            return 0
        if isinstance(actor, ServiceActor):
            # A service account confers at most the rank of the role it acts
            # as, and only inside its own organization.
            if actor.org_id != org_id:
                return 0
            group = await self._role_group(PermissionChecker(tx), actor.role, org_id)
            return group.org_rank or 0
        return await self._rank_in(tx, _user_id(actor), org_id)

    async def _require_rank_over(
        self, tx, actor, org_id: int, groups: Iterable[Group], target_id: int | None
    ) -> None:
        """Refuse a role change the actor's rank does not reach.

        The actor may confer or withdraw a role only at or below their own
        highest rank, and may act on a member only when that member's rank does
        not exceed theirs. ``owner`` holds the top rank alone, so ownership is
        conferred only by an owner — anyone else reaches it through
        :meth:`transfer_ownership` — and an administrator can neither make
        themselves owner nor demote, remove or suspend one.

        Raises:
            OrgAuthorizationError: A role or the target outranks the actor.
        """
        ceiling = await self._actor_rank(tx, actor, org_id)
        above = sorted(
            display_role(group.name)
            for group in groups
            if (group.org_rank or 0) > ceiling
        )
        if above:
            raise OrgAuthorizationError(
                f"actor may grant or withdraw only roles at or below their own "
                f"rank in organization {org_id}; {above} rank above it."
            )
        if target_id is not None and target_id != _user_id(actor):
            if await self._rank_in(tx, target_id, org_id) > ceiling:
                raise OrgAuthorizationError(
                    f"user {target_id} holds a role ranking above the actor's in "
                    f"organization {org_id}; only someone of at least that rank "
                    f"may change their membership."
                )

    async def _require_grantable(
        self, tx, actor, org_id: int, roles: Iterable[str], target_id: int | None
    ) -> list[Group]:
        """Resolve ``roles`` as organization roles and apply the rank ceiling.

        Resolution refuses any name that is not an organization role, so a
        platform group never reaches a grant; the ceiling then refuses a role,
        or a target, ranking above the actor.

        Returns the groups, in the order of ``roles``: the caller about to
        grant them hands them to :meth:`_grant_roles` rather than having the
        same names resolved a second time inside the same transaction.
        """
        groups = await self._role_groups(PermissionChecker(tx), roles, org_id)
        await self._require_rank_over(tx, actor, org_id, groups, target_id)
        return groups

    async def _role_rows(self, tx, user_id: int, org_id: int) -> list[UserGroup]:
        """The user's role grants scoped to one organization, groups loaded."""
        rows = (
            await UserGroup.objects.using(tx)
            .select_related("group_id")
            .filter(
                user_id=user_id, tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id
            )
            .all()
        )
        return [row for row in rows if row.group_id is not None]

    async def _role_names(self, tx, user_id: int, org_id: int) -> list[str]:
        return sorted(
            {
                display_role(row.group_id.name)
                for row in await self._role_rows(tx, user_id, org_id)
            }
        )

    async def _grant_roles(
        self,
        checker: PermissionChecker,
        tx,
        user_id: int,
        org_id: int,
        roles: Iterable[str],
        groups: list[Group] | None = None,
    ) -> list[str]:
        """Grant ``roles`` inside the organization in one set-based write.

        ``groups`` is what :meth:`_require_grantable` already resolved for
        exactly these names, in their order; without it they are resolved here
        (one read). Returns the role names, sorted and distinct.
        """
        names = list(roles)
        if groups is None:
            groups = await self._role_groups(checker, names, org_id)
        await checker.grant_roles(user_id, groups, tenant=TenantKey.org(org_id))
        return sorted(set(names))

    async def _revoke_all_roles(
        self, checker: PermissionChecker, tx, user_id: int, org_id: int
    ) -> None:
        for row in await self._role_rows(tx, user_id, org_id):
            await checker.revoke_role(
                user_id, row.group_id, tenant=TenantKey.org(org_id)
            )

    async def _owner_ids(self, tx, org_id: int) -> set[int]:
        """User ids holding the owner role in an organization, restricted to
        members who can actually act (an owner role on a suspended membership
        owns nothing)."""
        return set(await self._active_owner_ids(tx, org_id))

    async def _active_owner_ids(self, tx, org_id: int) -> list[int]:
        """The active owners, in the order they were granted the role.

        Two statements, each bounded by the number of owner GRANTS: the grant
        holders, then which of them hold an active membership. The roster is
        never read — a 50 000-member organization answers this as fast as a
        five-member one, which matters because the answer is asked inside the
        write transaction, under the organization's row lock.
        """
        checker = PermissionChecker(tx)
        owner = await self._role_group(checker, OWNER_ROLE, org_id)
        holders = (
            await UserGroup.objects.using(tx)
            .filter(
                tenant_kind=TenantKind.ORGANIZATION,
                tenant_id=org_id,
                group_id=owner.id,
            )
            .order_by("id")
            .values_list("user_id", flat=True)
            .all()
        )
        if not holders:
            return []
        active = set(
            await self._memberships(tx)
            .filter(
                org_id=org_id,
                state=MembershipState.ACTIVE,
                user_id__in=list(holders),
            )
            .values_list("user_id", flat=True)
            .all()
        )
        seen: set[int] = set()
        ordered: list[int] = []
        for user_id in holders:
            if user_id in active and user_id not in seen:
                seen.add(user_id)
                ordered.append(user_id)
        return ordered

    async def _refuse_last_owner(self, tx, org_id: int, user_id: int) -> None:
        owners = await self._owner_ids(tx, org_id)
        if user_id in owners and len(owners) <= 1:
            raise LastOwnerError(
                f"user {user_id} is the last owner of organization {org_id}; "
                f"transfer ownership before removing or suspending them."
            )

    async def _repoint_owner(self, tx, record: Organization) -> None:
        """Keep ``owner_user_id`` naming an active owner.

        The column is a convenience copy of the owner role — the API, the CLI
        and applications read "the owner" from it — and every write that can
        move the role keeps it true: while the named user is still an active
        owner it stays; otherwise it names the earliest-granted active owner
        that remains. Without this, a role change moved ownership and the
        column went on naming somebody who no longer owned anything.
        """
        owners = await self._active_owner_ids(tx, record.id)
        if record.owner_user_id in owners or not owners:
            return
        record.owner_user_id = owners[0]
        await self._orgs(tx).filter(id=record.id).update(owner_user_id=owners[0])

    # ── Authorization ────────────────────────────────────────────────────

    async def _require_perm(self, tx, actor, org_id: int, perm: str) -> None:
        """Demand membership AND a permission of the actor INSIDE one organization.

        Membership first. A tenant context returns that tenant's grants plus
        every GLOBAL grant — that is deliberate, and it is why a permission
        check alone is not an organization check: a site-wide ``membership.add``
        would otherwise make a stranger an administrator of every organization
        in the deployment. This is the same rule
        :func:`~hyperdjango.orgs.guard.org_member` applies at the HTTP edge,
        applied here because the write authority is what has to be safe, not
        the routes that happen to sit in front of it.

        A site superuser is the one exemption, matching
        :meth:`_require_owner`: operating the platform includes administering
        any organization on it.

        The permission check then runs under the organization's tenant context,
        so a role granted in this organization counts and the same role granted
        in another one does not. Any cached permission set on the actor object
        is dropped first: the service mutates roles, so a memo from an earlier
        call may already be stale.

        A :class:`~hyperdjango.orgs.principal.ServiceActor` is answered from
        what it carries: its own organization only, and only a permission its
        role holds there — no database work, and nothing wider.

        A :class:`~hyperdjango.orgs.principal.SystemActor` is a member of
        nothing: it passes only when it holds ``organization.operate``, the
        platform operator's authority over every organization (the same
        exemption a site superuser has), and is refused otherwise.
        """
        if isinstance(actor, SystemActor):
            if not actor.holds(PERM_ORG_OPERATE):
                raise OrgAuthorizationError(
                    f"{actor.username} holds no authority inside organization "
                    f"{org_id}; only {PERM_ORG_OPERATE!r} reaches every "
                    f"organization."
                )
            return
        if isinstance(actor, ServiceActor):
            if actor.org_id != org_id or perm not in actor.permissions:
                raise OrgAuthorizationError(
                    f"this service account's role ({actor.role!r}) does not carry "
                    f"{perm!r} in organization {org_id}."
                )
            return
        if not (isinstance(actor, User) and actor.is_superuser):
            membership = await self._membership(tx, _user_id(actor), org_id)
            if membership is None or membership.state is not MembershipState.ACTIVE:
                raise OrgAuthorizationError(
                    f"actor is not an active member of organization {org_id}; "
                    f"a grant held outside it does not reach in."
                )
        checker = PermissionChecker(tx, actor=audit_actor(actor))
        checker.clear_cache(actor)
        with org_context(org_id):
            allowed = await checker.has_perm(actor, perm)
        if not allowed:
            raise OrgAuthorizationError(
                f"actor lacks {perm!r} in organization {org_id}."
            )

    async def _require_operator(self, actor, perm: str) -> None:
        """Demand an OPERATOR permission, held site-wide.

        Operator permissions (:data:`~hyperdjango.orgs.roles.OPERATOR_PERMISSIONS`)
        are what a vendor holds over its customers — seats, payment state, a
        negotiated plan — so no organization role carries one and no grant made
        inside an organization counts: the check runs with no tenant active. A
        site superuser holds them; so does an account an operator granted the
        permission site-wide, and so does a
        :class:`~hyperdjango.orgs.principal.SystemActor` it was given to —
        which is what a billing adapter or webhook acts as.
        """
        if isinstance(actor, User) and actor.is_superuser:
            return
        allowed = False
        if isinstance(actor, SystemActor):
            allowed = actor.holds(perm)
        elif not isinstance(actor, ServiceActor):
            checker = PermissionChecker(self.db, actor=audit_actor(actor))
            checker.clear_cache(actor)
            with site_context():
                allowed = await checker.has_perm(actor, perm)
        if not allowed:
            raise OrgAuthorizationError(
                f"{perm!r} is an operator permission, held site-wide by the "
                f"platform operator or a billing adapter; no organization role "
                f"carries it."
            )

    async def _require_owner(
        self, tx, actor, org_id: int, action: str = "transfer ownership"
    ) -> None:
        """Demand the ``owner`` ROLE itself, not a permission.

        The few operations that dispose of the whole organization — handing it
        away, taking it out of service — are owner-only by role: an admin
        holding every organization permission still may not perform them. A
        site superuser is the one exception: operating the platform includes
        taking any organization out of service, which is what the admin's
        organization actions do.

        "An owner" means what the last-owner rule means by it: an ACTIVE member
        holding the owner role granted INSIDE this organization — the same set
        :meth:`_owner_ids` counts. A suspended owner owns nothing (suspension is
        the verb that takes a member's access away while keeping the record),
        and a grant of the role held anywhere but this organization confers
        nothing here, so neither may hand the organization away or take it
        out of service. A system actor holding ``organization.operate`` is the
        platform operator and passes as a superuser does.
        """
        if _is_platform_operator(actor):
            return
        if isinstance(actor, SystemActor | ServiceActor) or _user_id(
            actor
        ) not in await self._owner_ids(tx, org_id):
            raise OrgAuthorizationError(
                f"only an active owner of organization {org_id} may {action}."
            )

    # ── Organizations ────────────────────────────────────────────────────

    async def create_org(
        self,
        actor,
        slug: str,
        name: str = "",
        *,
        personal: bool = False,
        plan: str | None = None,
        owner=None,
    ) -> Organization:
        """Create an organization owned by ``actor`` — or by ``owner``.

        Under ``SignupMode.INVITE`` organization creation is privileged: the
        actor must hold ``organization.create`` globally, or be staff or a
        superuser. Under ``SignupMode.OPEN`` any authenticated actor may create
        one.

        ``owner`` is the operator's form: a platform operator (a site
        superuser, an account holding ``organization.operate`` site-wide, or a
        :class:`~hyperdjango.orgs.principal.SystemActor` holding it) creates
        the organization FOR a named user, who becomes its owner exactly as a
        self-serve creator would; the audit row names the operator as the
        actor. Anyone else naming an owner other than themselves is refused —
        making somebody the owner of an organization they did not create is
        acting on their account.

        The whole thing is one transaction: the organization, the owner's
        membership (made their default when they have none), the owner role
        grant, the meter accounts, and the subscription on ``plan`` or the
        registry's default.

        ``plan`` is a choice made by the creator, so it is held to the same
        rule as :meth:`set_plan`: the registry's default or a plan declared
        ``self_serve``; any other plan needs the operator permission
        ``subscription.admin``. Otherwise open signup would be a free
        enterprise plan for anyone who names one.

        Raises:
            OrgAuthorizationError: Invite-only signup and the actor is not
                privileged to create organizations.
            OrgPolicyError: ``SINGLE`` membership and the actor already belongs
                to an organization, or the slug is unusable or taken.
        """
        for_other = owner is not None and (
            isinstance(actor, SystemActor) or _user_id(owner) != _user_id(actor)
        )
        if for_other:
            _require_person(owner, "own an organization")
            if not await self._is_operator(actor, PERM_ORG_OPERATE):
                raise OrgAuthorizationError(
                    "creating an organization for somebody else is an operator "
                    "action (organization.operate)."
                )
        else:
            _require_person(actor, "create an organization")
        owner_id = _user_id(owner if for_other else actor)
        actor_id = _user_id(actor)
        if (
            not for_other
            and self.policy.signup is SignupMode.INVITE
            and not await self._may_create(actor)
        ):
            raise OrgAuthorizationError(
                "organization creation is invite-only and the actor does not "
                f"hold {PERM_ORG_CREATE!r}. Grant it, or grant a role that "
                f"carries it."
            )
        canonical = _validated(Organization, "slug", normalize_slug(slug))
        display = _validated(Organization, "name", name or canonical)
        if (
            plan is not None
            and self.registry is not None
            and plan != self.registry.default
            and not self.registry.get(plan).self_serve
        ):
            await self._require_operator(actor, PERM_SUBSCRIPTION_ADMIN)

        async with self._write() as (tx, effects):
            await self._require_user(tx, owner_id)
            if self.policy.membership is MembershipMode.SINGLE and (
                await self._has_active_membership(tx, owner_id)
            ):
                raise OrgPolicyError(
                    f"user {owner_id} already belongs to an organization and the "
                    f"policy allows exactly one (MembershipMode.SINGLE)."
                )
            await locked_key(tx, SLUG_LOCK_NAMESPACE, canonical)
            if await slug_held_elsewhere(tx, canonical, None):
                raise OrgPolicyError(f"organization slug {canonical!r} is taken.")
            if (
                personal
                and await self._orgs(tx)
                .filter(owner_user_id=owner_id, is_personal=True)
                .exists()
            ):
                raise OrgPolicyError(
                    f"user {owner_id} already has a personal organization."
                )

            org = await self._orgs(tx).create(
                slug=canonical,
                name=display,
                owner_user_id=owner_id,
                is_personal=personal,
            )
            has_default = (
                await self._memberships(tx)
                .filter(user_id=owner_id, is_default=True)
                .first()
            ) is not None
            await self._memberships(tx).create(
                user_id=owner_id,
                org_id=org.id,
                state=MembershipState.ACTIVE,
                is_default=not has_default,
                joined_at=utc_now(),
            )
            checker = self._checker(tx, actor, effects)
            roles = await self._grant_roles(
                checker, tx, owner_id, org.id, (OWNER_ROLE,)
            )
            await self._provision_org(tx, org, owner_id)
            if self.registry is not None:
                await set_plan(
                    org.id,
                    plan or self.registry.default,
                    self.registry,
                    engine=self.engine,
                    db=tx,
                )

            await checker.record_audit(
                "create_org",
                EntityRef("organization", org.id),
                {"slug": canonical, "personal": personal, "owner_user_id": owner_id},
                tenant=TenantKey.org(org.id),
            )

            effects.touch(owner_id)
            effects.count(_org_lifecycle_total, ("created",))
            effects.fire(
                org_created,
                org.id,
                org_id=org.id,
                org=org,
                actor_user_id=actor_id,
                personal=personal,
            )
            effects.count(_membership_writes_total, ("added",))
            effects.fire(
                membership_changed,
                org.id,
                org_id=org.id,
                user_id=owner_id,
                action="added",
                actor_user_id=actor_id,
                roles=roles,
            )
        return org

    async def _may_create(self, actor) -> bool:
        """Whether ``actor`` may create an organization under invite-only signup.

        One authority: the ``organization.create`` permission. A site superuser
        is exempt for the same reason as everywhere else in this class.

        ``is_staff`` is deliberately not consulted. It used to short-circuit
        this check, which made a boolean column a second authorization
        authority disagreeing with the permission beside it in both directions
        — a staff member without the permission could create, and a
        non-staff member holding it could be refused if the flag were ever
        checked first. Staff-ness is a role in this platform, so an operator
        who wants staff to create organizations grants the role that carries
        the permission.
        """
        if isinstance(actor, User) and actor.is_superuser:
            return True
        checker = PermissionChecker(self.db, actor=audit_actor(actor))
        checker.clear_cache(actor)
        return await checker.has_perm(actor, PERM_ORG_CREATE)

    async def _provision_org(self, tx, org: Organization, owner_id: int) -> None:
        """Provision the organization's meter account and its owner's, so usage
        rolls up from the moment the organization exists."""
        await provision_org_account(org.id, display_name=org.name, db=tx)
        await provision_member_account(owner_id, org.id, db=tx)

    # ── Members ──────────────────────────────────────────────────────────

    async def add_member(
        self,
        actor,
        org,
        user,
        *,
        roles: Sequence[str] = (MEMBER_ROLE,),
        within=None,
    ) -> Membership | OrgInvite:
        """Add ``user`` to ``org`` with ``roles`` — or ask them to join.

        ``within`` is the caller's open transaction handle, when the membership
        must commit or roll back with something else the caller writes — an
        account being registered straight into an organization, whose
        ``register(on_created=...)`` hook receives exactly that handle. The add
        then runs inside it as a savepoint, sees the account the transaction
        just created, and a refusal here (seats, policy, permission) rolls the
        account back with it: there is never an account that was meant to be a
        member and is not. Without it the add is a transaction of its own.

        Requires ``membership.add`` in the organization, and the roles must be
        at or below the actor's own rank.

        Membership is something the user consents to. Adding a user who is not
        a member therefore issues an invitation bound to THEIR ACCOUNT (not to
        an address: only that account may accept it, whatever its email says)
        and returns the :class:`OrgInvite`; nothing about the user changes
        until they accept it through :meth:`accept_invite` or
        :meth:`accept_account_invite`. Without that, any organization owner
        made any user an active member — and, when the user had no default
        organization, their ACTIVE one, so their next session worked inside an
        organization a stranger controls; under ``SINGLE`` membership it also
        locked them out of creating their own.

        The user is made a member directly — and the :class:`Membership` is
        returned — when the actor is a site superuser, holds the operator
        permission ``organization.operate`` site-wide (a provisioning system),
        or the policy says ``direct_add``. Even then the new membership is
        never made the user's default: that is a choice about their own
        account, which they did not make.

        Raises:
            OrgAuthorizationError: The actor may not add members here.
            UnknownUserError: No such user.
            OrgPolicyError: ``SINGLE`` membership and the user already belongs
                elsewhere; they are already a member here (a suspended one is
                returned to service with :meth:`unsuspend_member`); or an
                account invitation for them is already live.
            SeatLimitError: The plan's seats are all taken.
        """
        org_id = _org_id(org)
        user_id = _user_id(user)
        wanted = tuple(roles)
        async with self._write(within) as (tx, effects):
            record = await self._lock_org(tx, org_id)
            _refuse_personal(record, "add a member")
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_ADD)
            await self._require_user(tx, user_id)
            role_groups = await self._require_grantable(
                tx, actor, org_id, wanted, user_id
            )
            if not await self._may_add_directly(actor):
                existing = await self._membership(tx, user_id, org_id)
                if existing is not None:
                    raise _already_member(user_id, org_id, existing)
                # An invitation the policy would refuse at acceptance is
                # refused now, with the same answer, rather than issued.
                if self.policy.membership is MembershipMode.SINGLE and (
                    await self._has_active_membership(tx, user_id, other_than=org_id)
                ):
                    raise OrgPolicyError(
                        f"user {user_id} already belongs to an organization and "
                        f"the policy allows exactly one (MembershipMode.SINGLE)."
                    )
                invite, _raw_token = await self._issue_invite(
                    tx, effects, actor, record, wanted, invitee_user_id=user_id
                )
                return invite
            membership = await self._join(
                tx,
                effects,
                actor,
                org_id,
                user_id,
                roles=wanted,
                role_groups=role_groups,
                make_default=False,
                audit_action="add_member",
            )
        return membership

    async def _may_add_directly(self, actor) -> bool:
        """Whether this add skips the user's acceptance.

        The policy's ``direct_add``, a site superuser, or an account holding
        the operator permission ``organization.operate`` site-wide — the
        three parties entitled to make somebody a member without asking.
        """
        if self.policy.direct_add:
            return True
        return await self._is_operator(actor, PERM_ORG_OPERATE)

    async def _is_operator(self, actor, perm: str) -> bool:
        """Whether ``actor`` holds an operator permission site-wide."""
        if isinstance(actor, User) and actor.is_superuser:
            return True
        if isinstance(actor, SystemActor):
            return actor.holds(perm)
        if isinstance(actor, int | ServiceActor):
            return False
        checker = PermissionChecker(self.db, actor=audit_actor(actor))
        checker.clear_cache(actor)
        with site_context():
            return await checker.has_perm(actor, perm)

    async def _join(
        self,
        tx,
        effects: _PendingEffects,
        actor,
        org_id: int,
        user_id: int,
        *,
        roles: Sequence[str],
        make_default: bool,
        invited_by_user_id: int | None = None,
        consuming_invite_id: int | None = None,
        audit_action: str,
        role_groups: list[Group] | None = None,
    ) -> Membership:
        """The membership write shared by ``add_member`` and ``accept_invite``.

        ``role_groups`` is ``roles`` already resolved by the caller's
        :meth:`_require_grantable` in this transaction, when it made one.

        Both paths owe the same guarantees — policy shape, seat accounting, role
        grants, meter account, epoch bump, audit row, signal — so they are one
        routine and cannot drift apart. ``actor`` is who is answerable for the
        join: the administrator who added the member, or the invitee who
        accepted, which is why ``audit_action`` names which of the two happened.

        The caller holds the organization's row lock (and, under ``SINGLE``,
        the user's), so the checks below and the insert are one step.

        A user who already has a membership here — active or suspended — is
        refused. A suspended member in particular is NOT returned to service
        by joining again: that is :meth:`unsuspend_member`, which asks for the
        authority to undo a suspension, and joining through a pending
        invitation used to let the suspended member undo their own.

        ``make_default`` is True only for a join the user performed themselves
        (accepting an invitation), and then only when they have no default.
        """
        existing = await self._membership(tx, user_id, org_id)
        if existing is not None:
            raise _already_member(user_id, org_id, existing)
        if self.policy.membership is MembershipMode.SINGLE and (
            await self._has_active_membership(tx, user_id, other_than=org_id)
        ):
            raise OrgPolicyError(
                f"user {user_id} already belongs to an organization and the "
                f"policy allows exactly one (MembershipMode.SINGLE)."
            )
        await self._require_seat(
            tx, org_id, user_id, roles=roles, consuming_invite_id=consuming_invite_id
        )

        is_default = False
        if make_default:
            is_default = not await (
                self._memberships(tx).filter(user_id=user_id, is_default=True).exists()
            )
        membership = await self._memberships(tx).create(
            user_id=user_id,
            org_id=org_id,
            state=MembershipState.ACTIVE,
            is_default=is_default,
            invited_by_user_id=invited_by_user_id,
            joined_at=utc_now(),
        )

        checker = self._checker(tx, actor, effects)
        granted = await self._grant_roles(
            checker, tx, user_id, org_id, roles, role_groups
        )
        await provision_member_account(user_id, org_id, db=tx)

        await checker.record_audit(
            audit_action,
            EntityRef("user", user_id),
            {
                "org_id": org_id,
                "roles": ",".join(granted),
                "state": MembershipState.ACTIVE.value,
            },
            tenant=TenantKey.org(org_id),
        )

        effects.touch(user_id)
        effects.count(_membership_writes_total, ("added",))
        effects.fire(
            membership_changed,
            org_id,
            org_id=org_id,
            user_id=user_id,
            action="added",
            actor_user_id=_user_id(actor),
            roles=granted,
        )
        return membership

    async def _require_seat(
        self,
        tx,
        org_id: int,
        joining_user_id: int | None,
        *,
        roles: Iterable[str],
        consuming_invite_id: int | None = None,
    ) -> None:
        """Refuse when the plan has no seat left for a member holding ``roles``.

        ``roles`` are what the member will hold once the write lands. Under a
        plan with ``seat_roles`` only a member holding one of them occupies a
        seat, so a member who will hold none needs none and the check is not
        made; with ``seat_roles`` None every active member does.

        Counted by the database, not by loading the roster: one ``count(*)``
        (after one read of the seat roles' groups) inside the write
        transaction, whatever the organization's size. The caller holds the
        organization's row lock, so no other seat-taking write can slip between
        this count and the write it guards.

        Under ``invites_reserve_seats`` every live invitation that will take a
        seat holds one too, except the one this join is consuming —
        ``joining_user_id`` is None when the seat being asked for is a new
        invitation's.
        """
        if self.registry is None:
            return
        seat_roles = (await current_plan(org_id, self.registry, db=tx)).seat_roles
        if seat_roles is not None and not seat_roles.intersection(roles):
            return
        occupied = await count_seat_holders(
            tx, org_id, seat_roles, exclude_user_id=joining_user_id
        )
        if self.policy.invites_reserve_seats:
            live = self._live_invites(tx, org_id)
            if consuming_invite_id is not None:
                live = live.exclude(id=consuming_invite_id)
            if seat_roles is not None:
                live = live.filter(
                    role_group_id__in=await seat_role_group_ids(tx, org_id, seat_roles)
                    or [0]
                )
            occupied += await live.count()
        if not await seats_available(org_id, self.registry, occupied, db=tx):
            _seat_rejections_total.inc()
            raise SeatLimitError(
                f"organization {org_id} has no seat available for another "
                f"active member ({occupied} in use)."
            )

    async def _require_seat_for_new_roles(
        self,
        tx,
        org_id: int,
        user_id: int,
        held: Iterable[str],
        target: Iterable[str],
    ) -> None:
        """Refuse a role change that makes a seatless active member take a seat.

        Under a plan with ``seat_roles``, granting one of them to a member who
        held none is a new seat, checked under the organization's row lock the
        caller holds — otherwise re-roling customers into agents would grow a
        helpdesk past its plan while every join was refused. A member who
        already held a seat role keeps the seat they had.
        """
        if self.registry is None:
            return
        seat_roles = (await current_plan(org_id, self.registry, db=tx)).seat_roles
        if seat_roles is None:
            return
        if seat_roles.intersection(target) and not seat_roles.intersection(held):
            await self._require_seat(tx, org_id, user_id, roles=target)

    async def seat_usage(self, org) -> SeatUsage:
        """How many seats the organization's active members occupy, and of how
        many — counted the way every seat check counts them (``Plan.seat_roles``
        honoured). Read-only; a count, whatever the organization's size."""
        if self.registry is None:
            raise OrgPolicyError(
                "no PlanRegistry is configured; the organization has no seats."
                " Pass plans= to install_organizations(), or registry= to OrgService()."
            )
        org_id = _org_id(org)
        db = self.db
        plan = await current_plan(org_id, self.registry, db=db)
        used = await count_seat_holders(db, org_id, plan.seat_roles)
        return SeatUsage(
            used=used,
            seats=await seat_count(org_id, self.registry, db=db),
            available=await seats_available(org_id, self.registry, used, db=db),
            seat_roles=None
            if plan.seat_roles is None
            else tuple(sorted(plan.seat_roles)),
        )

    async def remove_member(self, actor, org, user) -> None:
        """Remove ``user`` from ``org``, taking everything the membership carried.

        The membership row, the organization-scoped role grants, the member's
        meter account and — when an ``api_key_model`` is configured — the API
        keys they created in this organization all go in one transaction. The
        keys matter: the key middleware does not re-check membership per
        request, so a key left active is access that outlived the member.

        The last owner is refused: an organization without an owner cannot be
        administered back into one.
        """
        org_id = _org_id(org)
        user_id = _user_id(user)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_REMOVE)
            await self._require_rank_over(tx, actor, org_id, (), user_id)
            await self._unjoin(
                tx,
                effects,
                actor,
                record,
                user_id,
                audit_action="remove_member",
            )

    async def leave(self, actor, org) -> None:
        """Remove the ACTOR's own membership of ``org``.

        There was no way for a member to leave. Removal required
        ``membership.remove``, which an ordinary member does not hold, so the
        only exit from an organization ran through somebody with authority over
        the person who wanted out — the first thing a user notices is missing,
        and an odd shape for a layer whose whole subject is membership.

        No permission check, for the same reason :meth:`set_default` has none:
        ending your own membership is an act on yourself, not an act inside the
        organization. Every other guarantee removal carries still applies —
        the last owner is refused (transfer first), the organization-scoped
        role grants go, the meter account is deactivated, the keys the member
        created here are revoked, the audit row names them as the actor, and
        the membership signal fires after commit with ``action="removed"``.

        The caller's own sessions are invalidated by that write, so an HTTP
        caller must re-issue the session on the same response — which is what
        ``POST /orgs/{slug}/leave`` does.

        Raises:
            OrgPolicyError: The actor is not a member of ``org``.
            LastOwnerError: They are its last owner.
        """
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            await self._unjoin(
                tx, effects, actor, record, actor_id, audit_action="leave_org"
            )

    async def _unjoin(
        self,
        tx,
        effects: _PendingEffects,
        actor,
        record: Organization,
        user_id: int,
        *,
        audit_action: str,
    ) -> None:
        """The membership teardown shared by ``remove_member`` and ``leave``.

        Both owe the same guarantees — last-owner refusal, role revocation,
        meter account, key revocation, audit row, epoch bump, signal — so they
        are one routine and cannot drift apart. They differ only in who
        authorized it, which ``audit_action`` records: an administrator removed
        this member, or this member left.

        The caller holds the organization's row lock: removals are serialized
        with every other write to it, so two owners leaving (or being removed)
        at once cannot each see the other still present.
        """
        org_id = record.id
        membership = await self._membership(tx, user_id, org_id)
        if membership is None:
            raise OrgPolicyError(
                f"user {user_id} is not a member of organization {org_id}."
            )
        await self._refuse_last_owner(tx, org_id, user_id)

        checker = self._checker(tx, actor, effects)
        await self._revoke_all_roles(checker, tx, user_id, org_id)
        if membership.state is MembershipState.SUSPENDED:
            # The membership ends here, so its suspension does too: nothing on
            # the timeline stays open for a membership that no longer exists.
            await membership.clear_status(
                LIFECYCLE, reason=audit_action, actor_id=_user_id(actor), db=tx
            )
        await self._memberships(tx).filter(user_id=user_id, org_id=org_id).delete()
        await deactivate_member_account(user_id, org_id, db=tx)
        if self.api_key_model is not None:
            revoked = await self.api_key_model.revoke_for_member(
                org_id, user_id, db=tx, announce=False
            )
            effects.invalidate(org_id=org_id, user_id=user_id)
            if revoked:
                effects.fire(
                    api_key_revoked,
                    org_id,
                    org_id=org_id,
                    key_id=None,
                    key_prefix="",
                    count=revoked,
                    actor_user_id=_user_id(actor),
                    reason="member_removed",
                )

        await self._repoint_owner(tx, record)
        await checker.record_audit(
            audit_action,
            EntityRef("user", user_id),
            {"org_id": org_id},
            tenant=TenantKey.org(org_id),
        )

        effects.touch(user_id)
        effects.count(_membership_writes_total, ("removed",))
        effects.fire(
            membership_changed,
            org_id,
            org_id=org_id,
            user_id=user_id,
            action="removed",
            actor_user_id=_user_id(actor),
            roles=[],
        )

    async def set_roles(self, actor, org, user, roles: Sequence[str]) -> list[str]:
        """Replace a member's roles inside one organization.

        Roles held in other organizations and global roles are untouched — only
        the grants scoped to this organization are rewritten. Removing the last
        owner's owner role is refused for the same reason removing them is.

        Returns the role names the membership holds afterwards.
        """
        org_id = _org_id(org)
        user_id = _user_id(user)
        target = sorted(set(roles))
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_CHANGE_ROLES)
            membership = await self._membership(tx, user_id, org_id)
            if membership is None:
                raise OrgPolicyError(
                    f"user {user_id} is not a member of organization {org_id}."
                )
            current = await self._role_rows(tx, user_id, org_id)
            held_names = {display_role(row.group_id.name) for row in current}
            # Both directions are bounded by the actor's rank: conferring a
            # role above it is an escalation, and withdrawing one is acting on
            # a member who outranks them.
            adding = [r for r in target if r not in held_names]
            adding_groups = await self._require_grantable(
                tx, actor, org_id, adding, user_id
            )
            await self._require_rank_over(
                tx,
                actor,
                org_id,
                [
                    row.group_id
                    for row in current
                    if display_role(row.group_id.name) not in target
                ],
                user_id,
            )
            if OWNER_ROLE not in target:
                await self._refuse_last_owner(tx, org_id, user_id)
            if membership.state is MembershipState.ACTIVE:
                await self._require_seat_for_new_roles(
                    tx, org_id, user_id, held_names, target
                )

            checker = self._checker(tx, actor, effects)
            for row in current:
                if display_role(row.group_id.name) not in target:
                    await checker.revoke_role(
                        user_id, row.group_id, tenant=TenantKey.org(org_id)
                    )
            await self._grant_roles(checker, tx, user_id, org_id, adding, adding_groups)
            if OWNER_ROLE in held_names or OWNER_ROLE in target:
                await self._repoint_owner(tx, record)

            effects.touch(user_id)
            effects.count(_membership_writes_total, ("roles_changed",))
            effects.fire(
                membership_changed,
                org_id,
                org_id=org_id,
                user_id=user_id,
                action="roles_changed",
                actor_user_id=_user_id(actor),
                roles=target,
            )
        return target

    async def suspend_member(self, actor, org, user, *, reason: str = "") -> Membership:
        """Suspend a member: the membership is kept, and grants nothing.

        Requires ``membership.remove`` — suspension is a removal of access, and
        an actor who may not remove a member may not lock them out either. The
        last owner is refused. Recorded on the membership's status timeline —
        when, by whom, ``reason`` — and in the audit trail.
        """
        return await self._set_state(
            actor,
            org,
            user,
            MembershipState.SUSPENDED,
            PERM_MEMBER_REMOVE,
            "suspended",
            "suspend_member",
            reason,
        )

    async def unsuspend_member(
        self, actor, org, user, *, reason: str = ""
    ) -> Membership:
        """Return a suspended member to active. Takes a seat, so the plan's seat
        limit and the ``SINGLE`` membership rule both apply again. Ends the
        suspension on the membership's timeline, recording who lifted it and
        why."""
        return await self._set_state(
            actor,
            org,
            user,
            MembershipState.ACTIVE,
            PERM_MEMBER_ADD,
            "unsuspended",
            "unsuspend_member",
            reason,
        )

    async def _set_state(
        self,
        actor,
        org,
        user,
        state: MembershipState,
        perm: str,
        action: str,
        audit_action: str,
        reason: str,
    ) -> Membership:
        reason = _reason(reason)
        org_id = _org_id(org)
        user_id = _user_id(user)
        async with self._write() as (tx, effects):
            # Unsuspending grants access, so it needs the organization in
            # service; suspension takes access away and applies either way.
            record = await self._lock_org(
                tx, org_id, require_active=state is MembershipState.ACTIVE
            )
            await self._require_perm(tx, actor, org_id, perm)
            await self._require_rank_over(tx, actor, org_id, (), user_id)
            membership = await self._membership(tx, user_id, org_id)
            if membership is None:
                raise OrgPolicyError(
                    f"user {user_id} is not a member of organization {org_id}."
                )
            if state is MembershipState.ACTIVE:
                await self._require_user(tx, user_id)
                if self.policy.membership is MembershipMode.SINGLE and (
                    await self._has_active_membership(tx, user_id, other_than=org_id)
                ):
                    raise OrgPolicyError(
                        f"user {user_id} already belongs to an organization and "
                        f"the policy allows exactly one (MembershipMode.SINGLE)."
                    )
                await self._require_seat(
                    tx,
                    org_id,
                    user_id,
                    roles=await self._role_names(tx, user_id, org_id),
                )
                if membership.joined_at is None:
                    membership.joined_at = utc_now()
            else:
                await self._refuse_last_owner(tx, org_id, user_id)
                if membership.is_default:
                    # A membership that grants nothing must not stay the default
                    # one, or the user's next session activates an organization
                    # they may not act in.
                    membership.is_default = False

            # The event and its projection in one transaction: the timeline
            # says when, by whom and why; ``state`` is what every count reads.
            if state is MembershipState.ACTIVE:
                await membership.clear_status(
                    LIFECYCLE, reason=reason, actor_id=_user_id(actor), db=tx
                )
            else:
                await membership.set_status(
                    LIFECYCLE,
                    SUSPENDED,
                    reason=reason,
                    actor_id=_user_id(actor),
                    tenant_id=org_id,
                    db=tx,
                )
            membership.state = state
            await membership.save(db=tx)
            if state is MembershipState.ACTIVE:
                await provision_member_account(user_id, org_id, db=tx)
            else:
                await deactivate_member_account(user_id, org_id, db=tx)
                # A pending invitation addressed to the suspended member is a
                # way back in that bypasses unsuspend_member; it is withdrawn
                # with the suspension, by the same actor, in the same write.
                await self._withdraw_invites_for(tx, org_id, user_id, actor)
            await self._repoint_owner(tx, record)
            # The member's API keys act as the member; the key middleware
            # caches whether the creator is active, so the change reaches their
            # keys at commit rather than at the end of a cache window.
            effects.invalidate(org_id=org_id, user_id=user_id)

            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                audit_action,
                EntityRef("user", user_id),
                {"org_id": org_id, "reason": reason},
                tenant=TenantKey.org(org_id),
            )

            effects.touch(user_id)
            effects.count(_membership_writes_total, (action,))
            effects.fire(
                membership_changed,
                org_id,
                org_id=org_id,
                user_id=user_id,
                action=action,
                actor_user_id=_user_id(actor),
                roles=await self._role_names(tx, user_id, org_id),
            )
        return membership

    async def set_default(self, user, org) -> Membership:
        """Make one membership the user's default organization.

        A user has at most one default, enforced by a partial unique index, so
        the previous default is cleared and the new one set inside the same
        transaction — the database is never asked to hold two.

        No permission check: choosing which of YOUR OWN memberships is the
        default is not an act inside the organization. It is audited all the
        same, naming the user as the actor, so "why does this session open in
        that organization" has an answer in the trail.
        """
        org_id = _org_id(org)
        user_id = _user_id(user)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            membership = await self._membership(tx, user_id, org_id)
            if membership is None or membership.state is not MembershipState.ACTIVE:
                raise OrgPolicyError(
                    f"user {user_id} has no active membership of organization "
                    f"{org_id} to make default."
                )
            await (
                self._memberships(tx)
                .filter(user_id=user_id, is_default=True)
                .update(is_default=False)
            )
            membership.is_default = True
            await membership.save(db=tx)
            await self._checker(tx, user, effects).record_audit(
                "set_default",
                EntityRef("user", user_id),
                {"org_id": org_id},
                tenant=TenantKey.org(org_id),
            )

            effects.touch(user_id)
            effects.count(_membership_writes_total, ("default_changed",))
            effects.fire(
                membership_changed,
                org_id,
                org_id=org_id,
                user_id=user_id,
                action="default_changed",
                # Choosing which of your own memberships is the default is an
                # act on yourself; there is no third party to name.
                actor_user_id=user_id,
                roles=await self._role_names(tx, user_id, org_id),
            )
        return membership

    # ── Invitations ──────────────────────────────────────────────────────

    async def invite(
        self, actor, org, email: str, *, roles: Sequence[str] = (MEMBER_ROLE,)
    ) -> tuple[OrgInvite, str | None]:
        """Invite an email address to join an organization.

        Returns ``(invite, raw_token)``. The raw token is returned ONCE and is
        never stored, logged or carried on a signal — only its SHA-256 hash is
        written, so a database read cannot be replayed as an acceptance. With
        an ``invite_delivery`` configured the token is NOT returned (None): it
        is handed to the delivery once the invitation commits, and the
        administrator who issued it never holds somebody else's credential.

        An organization sends at most ``ORG_INVITES_PER_HOUR`` invitations an
        hour (issued or resent): past it, :class:`InviteRateLimitError` (429).

        Both signup modes allow invitations: invite-only signup gates who may
        create organizations, not who may be invited into one.

        The invite carries exactly one role (the model records one role group),
        so a multi-role invitation is refused rather than silently reduced —
        grant the rest with :meth:`set_roles` after acceptance.

        One live invitation per address: a second one while the first can
        still be accepted is refused, naming :meth:`resend_invite` — two live
        tokens for one person is two credentials to track and withdraw, and
        nothing the second one can do that resending the first cannot. Under
        ``invites_reserve_seats`` the invitation also takes a seat, so it is
        refused (402) when the plan could not honour its acceptance.

        The address is stored with its domain case-folded
        (:func:`invite_address`).
        """
        org_id = _org_id(org)
        address = invite_address(email)
        if not address:
            raise OrgValidationError("email", "an invitation needs an email address.")
        address = _validated(OrgInvite, "email", address)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_ADD)
            return await self._issue_invite(
                tx, effects, actor, record, tuple(roles), email=address
            )

    async def invite_many(
        self,
        actor,
        org,
        emails: Sequence[str],
        *,
        roles: Sequence[str] = (MEMBER_ROLE,),
    ) -> list[InviteResult]:
        """Invite many addresses at once: one transaction, one result each.

        Each address is issued exactly as :meth:`invite` issues one — the same
        validation, rank ceiling, one-live-invitation rule, seat reservation,
        send limit, audit row and delivery — inside a savepoint of its own, so
        an address that is refused (malformed, already invited, over the
        plan's seats or the hour's send limit) is reported in its result and
        rolls back alone while the others stand. The authorization and the
        organization's row lock are taken once, for the whole batch.

        At most ``REQUEST_MAX_IN_LIST`` addresses per call. Returns one
        :class:`InviteResult` per address, in order: the invitation and (when
        no delivery is configured) its token, or the refusal.
        """
        org_id = _org_id(org)
        ceiling = max_in_list()
        if len(emails) > ceiling:
            raise OrgValidationError(
                "emails", f"at most {ceiling} addresses per call; got {len(emails)}."
            )
        wanted = tuple(roles)
        results: list[InviteResult] = []
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_ADD)
            for raw in emails:
                address = invite_address(raw) if isinstance(raw, str) else ""
                try:
                    if not address:
                        raise OrgValidationError(
                            "email", "an invitation needs an email address."
                        )
                    address = _validated(OrgInvite, "email", address)
                    async with tx.transaction():
                        invite, token = await self._issue_invite(
                            tx, effects, actor, record, wanted, email=address
                        )
                except OrgPolicyError as exc:
                    results.append(
                        InviteResult(email=address or str(raw), error=str(exc))
                    )
                    continue
                results.append(InviteResult(email=address, invite=invite, token=token))
        return results

    async def _require_send_quota(self, tx, org_id: int) -> None:
        """Refuse an invitation past the organization's hourly send limit.

        Counted from the organization's own activity trail — every issue and
        every resend records one invitation event there, in its own
        transaction — over the last hour, by the index on (tenant, verb, time).
        The caller holds the organization's row lock, so two concurrent sends
        cannot both see one slot left, and the count is the same in every
        process.
        """
        limit = get_setting("ORG_INVITES_PER_HOUR")
        if limit is None:  # `none`: no limit
            return
        sent = (
            await ActivityEvent.objects.using(tx)
            .filter(
                tenant_kind=TenantKind.ORGANIZATION,
                tenant_id=org_id,
                verb__in=list(_SEND_ACTIONS),
                target_type=INVITE_TARGET,
                created_at__gt=utc_now() - _SEND_WINDOW,
            )
            .count()
        )
        if sent >= limit:
            _invites_total.inc_tuple(("rate_limited",))
            raise InviteRateLimitError(
                f"organization {org_id} has sent {sent} invitations in the last "
                f"hour, its limit (ORG_INVITES_PER_HOUR={limit}); try later."
            )

    def _invite_message(
        self,
        invite: OrgInvite,
        org: Organization,
        actor,
        role: str,
        raw_token: str,
        *,
        resent: bool,
    ) -> InviteMessage:
        """The delivery's view of one invitation."""
        return InviteMessage(
            invite_id=invite.id,
            org_id=org.id,
            org_slug=org.slug,
            org_name=org.name,
            email=invite.email,
            invitee_user_id=invite.invitee_user_id,
            role=role,
            inviter_user_id=invite.invited_by_user_id,
            inviter_name=_display_name(actor),
            raw_token=raw_token,
            expires_at=invite.expires_at,
            resent=resent,
        )

    async def _issue_invite(
        self,
        tx,
        effects: _PendingEffects,
        actor,
        org: Organization,
        roles: tuple[str, ...],
        *,
        email: str = "",
        invitee_user_id: int | None = None,
    ) -> tuple[OrgInvite, str | None]:
        """Write one invitation — to an address, or to an account.

        Shared by :meth:`invite` (an address), :meth:`invite_many` and
        :meth:`add_member` (an existing account that has to consent), so all
        are held to one rank ceiling, one live-invitation-per-recipient rule,
        one seat reservation, one send limit and one delivery. The caller holds
        the organization's row lock, which is what makes "no other live
        invitation to this recipient" true at the insert rather than only at
        the check.

        Returns the token, or None when a delivery carries it instead.
        """
        org_id = org.id
        actor_id = _user_id(actor)
        _refuse_personal(org, "invite anyone")
        if len(roles) != 1:
            raise OrgPolicyError(
                f"an invitation carries exactly one role, got {list(roles)}; "
                f"grant additional roles with set_roles() after acceptance."
            )
        checker = self._checker(tx, actor, effects)
        group = await self._role_group(checker, roles[0], org_id)
        # The ceiling applies here, at issue, because acceptance is the
        # invitee's act: whoever may issue an invitation for a role is the one
        # conferring it.
        await self._require_rank_over(tx, actor, org_id, (group,), None)

        live = self._live_invites(tx, org_id)
        live = (
            live.filter(invitee_user_id=invitee_user_id)
            if invitee_user_id is not None
            else live.filter(email=email, invitee_user_id__isnull=True)
        )
        if await live.exists():
            raise OrgPolicyError(
                "a live invitation to that recipient already exists; resend it "
                "(resend_invite) rather than issuing a second one."
            )
        if self.policy.invites_reserve_seats:
            await self._require_seat(tx, org_id, None, roles=roles)
        await self._require_send_quota(tx, org_id)

        token_hash, raw_token = self._mint_invite_token()
        invite = await self._invites(tx).create(
            org_id=org_id,
            email=email,
            invitee_user_id=invitee_user_id,
            role_group_id=group.id,
            token_hash=token_hash,
            invited_by_user_id=actor_id,
            expires_at=utc_now() + self.invite_ttl,
        )
        await checker.record_audit(
            "invite",
            EntityRef(INVITE_TARGET, invite.id),
            {
                "org_id": org_id,
                "email": email,
                "invitee_user_id": invitee_user_id,
                "role": roles[0],
            },
            tenant=TenantKey.org(org_id),
        )
        effects.count(_invites_total, ("created",))
        effects.fire(
            invite_created,
            org_id,
            org_id=org_id,
            invite=invite,
            email=email,
            roles=list(roles),
            actor_user_id=actor_id,
        )
        if self.invite_delivery is not None:
            effects.deliver(
                self.invite_delivery,
                self._invite_message(
                    invite, org, actor, roles[0], raw_token, resent=False
                ),
            )
            return invite, None
        return invite, raw_token

    async def accept_invite(self, user, raw_token: str) -> Membership:
        """Accept an invitation and become a member.

        Four conditions, each refused with the :class:`InviteError` that says
        what the client should do about it: the token must resolve to an
        invitation (:class:`InviteError`, 400), it must not already be accepted
        and must not be expired (:class:`InviteConsumedError`, 410 — ask for a
        new one), and its email address must equal the accepting user's
        normalized email (:class:`InviteRecipientError`, 403 — an invitation is
        addressed to a person, not merely to whoever holds the link). The
        membership itself is created
        through the same routine ``add_member`` uses, so the ``SINGLE`` rule and
        the seat limit apply exactly as they do there.
        """
        # The signature is checked FIRST and on its own: a forged or tampered
        # token is refused here, with no database work at all.
        reference = self.invite_engine.decode_ref(raw_token)
        if reference is None:
            _invites_total.inc_tuple(("invalid",))
            raise InviteError("invitation token is not valid.")
        token_hash = sha256_hex(reference.encode("utf-8"))

        async with self._write() as (tx, effects):
            found = await self._invites(tx).filter(token_hash=token_hash).first()
            if found is None:
                _invites_total.inc_tuple(("invalid",))
                raise InviteError("invitation token is not valid.")
            return await self._consume_invite(tx, effects, user, found)

    async def accept_account_invite(self, user, invite_id: int) -> Membership:
        """Accept an invitation addressed to this ACCOUNT, by its id.

        The invitation :meth:`add_member` issues when an administrator asks to
        add an existing user names that user, so the signed-in user IS the
        credential: no token has to be relayed to them. An id that is not a
        live invitation to this account — another user's, an address
        invitation, a withdrawn one — is refused with the same answer as an id
        that does not exist.
        """
        user_id = _user_id(user)
        async with self._write() as (tx, effects):
            found = (
                await self._invites(tx)
                .filter(id=int(invite_id), invitee_user_id=user_id)
                .first()
            )
            if found is None:
                _invites_total.inc_tuple(("invalid",))
                raise InviteError(f"you have no invitation {invite_id}.")
            return await self._consume_invite(tx, effects, user, found)

    async def pending_invites_for(self, user) -> list[OrgInvite]:
        """The live invitations addressed to this account, newest first —
        what a user is shown to accept or ignore. Read-only."""
        return (
            await self._invites(self.db)
            .filter(
                invitee_user_id=_user_id(user),
                accepted_at__isnull=True,
                revoked_at__isnull=True,
                expires_at__gt=utc_now(),
            )
            .order_by("-id")
            .limit(_MAX_PENDING_INVITES)
            .all()
        )

    async def preview_invite(self, raw_token: str) -> InvitePreview:
        """What an invitation link shows before anyone signs in: the
        organization, who invited them, the role, and whether it is still live.

        Public by design — the token is the credential, and this reveals
        nothing its holder could not learn by accepting it: no member, no
        address, no setting. The signature is checked first, so a forged or
        tampered token is refused with no database work; a real one costs ONE
        indexed read (the invitation with its organization, inviter and role
        joined). A withdrawn, accepted or expired invitation still previews,
        with its ``state``, so the page can say why it will not work.

        Raises:
            InviteError: The token is not an invitation (400) — the same answer
                whether it was forged or names nothing.
        """
        reference = self.invite_engine.decode_ref(raw_token)
        if reference is None:
            raise InviteError("invitation token is not valid.")
        found = await (
            self._invites(self.db)
            .select_related("org_id", "invited_by_user_id", "role_group_id")
            .defer(*(f"org_id__{column}" for column in ORG_BLOB_COLUMNS))
            .filter(token_hash=sha256_hex(reference.encode("utf-8")))
            .where_raw(_INVITE_ORG_IN_SERVICE, utc_now())
            .first()
        )
        if found is None or found.org_id is None:
            raise InviteError("invitation token is not valid.")
        inviter = found.invited_by_user_id
        group = found.role_group_id
        return InvitePreview(
            org_slug=found.org_id.slug,
            org_name=found.org_id.name,
            inviter_name="" if inviter is None else _display_name(inviter),
            role=MEMBER_ROLE if group is None else display_role(group.name),
            expires_at=found.expires_at,
            state=invite_state(found),
        )

    async def _consume_invite(
        self, tx, effects: _PendingEffects, user, found: OrgInvite
    ) -> Membership:
        """Accept ``found`` for ``user``: exactly one acceptance ever wins.

        The organization's row lock comes first, so an acceptance is serialized
        with a withdrawal, a resend, another acceptance and every seat-taking
        write in the organization. Then the invitation is CONSUMED by one
        conditional statement — accepted only while it is still unaccepted,
        unwithdrawn and unexpired — and a statement that matched nothing means
        somebody else's write got there first. The row used to be re-saved
        whole: an acceptance racing a withdrawal wrote back the ``revoked_at``
        it had read before the withdrawal committed, so the withdrawal returned
        success and was then erased from the row, and two accounts sharing an
        address both joined on one single-use token.
        """
        user_id = _user_id(user)
        await self._lock_org(tx, found.org_id)
        await self._require_user(tx, user_id)
        # Re-read under the lock: READ COMMITTED gives this statement a fresh
        # snapshot, which includes whatever the write we waited for committed.
        invite = await self._invites(tx).filter(id=found.id).first()
        if invite is None:
            _invites_total.inc_tuple(("invalid",))
            raise InviteError("invitation token is not valid.")
        now = utc_now()
        if invite.accepted_at is not None:
            _invites_total.inc_tuple(("used",))
            raise InviteConsumedError("invitation has already been accepted.")
        if invite.revoked_at is not None:
            # A refusal, labelled apart from "revoked" — the administrator's
            # withdrawal itself — so one withdrawn invitation that is then
            # tried does not count as two withdrawals.
            _invites_total.inc_tuple(("withdrawn",))
            raise InviteConsumedError("invitation has been withdrawn.")
        if _as_utc(invite.expires_at) <= now:
            _invites_total.inc_tuple(("expired",))
            raise InviteConsumedError("invitation has expired.")
        if invite.invitee_user_id is not None:
            if invite.invitee_user_id != user_id:
                _invites_total.inc_tuple(("wrong_email",))
                raise InviteRecipientError(
                    "invitation was issued to a different account."
                )
        elif invite.email != invite_address(user.email or ""):
            _invites_total.inc_tuple(("wrong_email",))
            raise InviteRecipientError(
                "invitation was issued to a different email address."
            )

        consumed = await (
            self._invites(tx)
            .filter(
                id=invite.id,
                accepted_at__isnull=True,
                revoked_at__isnull=True,
                expires_at__gt=now,
            )
            .update(accepted_at=now, returning=["id"])
        )
        if not consumed:
            _invites_total.inc_tuple(("used",))
            raise InviteConsumedError("invitation is no longer acceptable.")
        invite.accepted_at = now

        roles = await self._invite_roles(tx, invite)
        membership = await self._join(
            tx,
            effects,
            user,
            invite.org_id,
            user_id,
            roles=tuple(roles),
            make_default=True,
            invited_by_user_id=invite.invited_by_user_id,
            consuming_invite_id=invite.id,
            audit_action="accept_invite",
        )
        effects.count(_invites_total, ("accepted",))
        effects.fire(
            invite_accepted,
            invite.org_id,
            org_id=invite.org_id,
            user_id=user_id,
            invite=invite,
            roles=roles,
        )
        return membership

    def _mint_invite_token(self) -> tuple[str, str]:
        """A fresh invitation credential as ``(token_hash, raw_token)``.

        The reference is 256 bits of randomness; the row stores only its
        SHA-256, and the invitee receives that reference signed. Shared by
        issuing and resending so the two cannot drift into producing tokens of
        different strength or different shape.
        """
        reference = token_urlsafe(32)
        return (
            sha256_hex(reference.encode("utf-8")),
            self.invite_engine.encode_ref(reference),
        )

    async def list_invites(
        self,
        actor,
        org,
        *,
        include_finished: bool = False,
        limit: int = DEFAULT_LIST_PAGE,
        cursor: str | None = None,
    ) -> KeysetPage[OrgInvite]:
        """One keyset page of the organization's invitations, newest first.

        ``limit`` rows at most (``1..REQUEST_MAX_LIMIT``); ``cursor`` is the
        previous page's ``next_cursor``, bound to this organization
        (:func:`~hyperdjango.orgs.roster.org_listing_scope`). The live filter is part of the
        query, so the database answers "which invitations can still be
        accepted" — the table's history is never loaded to find out.

        Gated on ``membership.add`` — the permission that issues one is the
        permission that may see what has been issued — and scoped to this
        organization, so an administrator of one never learns who another has
        invited.

        By default only invitations that can still be accepted: not accepted,
        not withdrawn, not expired. ``include_finished`` adds the ones that
        have ended, which is what an audit of a mis-sent address needs.

        Read-only, so it opens no transaction. The rows carry no usable
        credential — ``token_hash`` is the SHA-256 of a token nobody can
        recover from it, and it is excluded from ``to_dict()`` besides.
        """
        org_id = _org_id(org)
        page = _page_size(limit)
        await self._require_perm(self.db, actor, org_id, PERM_MEMBER_ADD)
        qs = (
            self._invites(self.db).filter(org_id=org_id)
            if include_finished
            else self._live_invites(self.db, org_id)
        )
        return await keyset_page(
            qs,
            ordering="-id",
            cursor=cursor,
            limit=page,
            scope=org_listing_scope(org_id),
        )

    async def revoke_invite(self, actor, org, invite_id: int) -> OrgInvite:
        """Withdraw an invitation, so the token it issued stops working.

        An invitation is a bearer credential with a TTL: sent to the wrong
        address, it was previously valid until it expired and there was no way
        to take it back. Withdrawal MARKS the row rather than deleting it, so
        the trail — who invited this address, and who withdrew it — survives
        the correction, and :meth:`accept_invite` refuses a withdrawn one with
        the same "ask for a fresh link" answer an expired one gets.

        Scoped to ``org``: an invitation id belonging to another organization
        is not found, never revoked.

        Raises:
            OrgAuthorizationError: The actor may not manage this organization's
                invitations.
            InviteError: No such invitation in this organization.
            InviteConsumedError: It has already been accepted or withdrawn.
        """
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        async with self._write() as (tx, effects):
            # Withdrawing takes access away, so it applies to an organization
            # out of service too.
            await self._lock_org(tx, org_id, require_active=False)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_ADD)
            invite = await self._scoped_invite(tx, org_id, invite_id)
            await self._require_invite_rank(tx, actor, org_id, invite)
            _refuse_finished(
                invite,
                accepted="that invitation has already been accepted; remove the "
                "member instead.",
                withdrawn="that invitation is already withdrawn.",
            )

            # One conditional statement: the withdrawal lands only on an
            # invitation nobody accepted or withdrew in the meantime, and only
            # the two columns it owns are written — a full-row save would
            # write back whatever this transaction had read of the others.
            now = utc_now()
            withdrawn = await (
                self._invites(tx)
                .filter(id=invite.id, accepted_at__isnull=True, revoked_at__isnull=True)
                .update(revoked_at=now, revoked_by_user_id=actor_id, returning=["id"])
            )
            if not withdrawn:
                raise InviteConsumedError("that invitation is no longer live.")
            invite.revoked_at = now
            invite.revoked_by_user_id = actor_id

            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "revoke_invite",
                EntityRef(INVITE_TARGET, invite.id),
                {"org_id": org_id, "email": invite.email},
                tenant=TenantKey.org(org_id),
            )
            effects.count(_invites_total, ("revoked",))
            effects.fire(
                invite_revoked,
                org_id,
                org_id=org_id,
                invite=invite,
                email=invite.email,
                actor_user_id=actor_id,
            )
        return invite

    async def resend_invite(
        self, actor, org, invite_id: int
    ) -> tuple[OrgInvite, str | None]:
        """Issue a fresh token for a live invitation to the same address.

        With a delivery configured the fresh token goes to it after commit and
        None is returned; it counts against ``ORG_INVITES_PER_HOUR``.

        Returns ``(invite, raw_token)``, the raw token once as
        :meth:`invite` does. The previous token is DEAD the moment this
        returns: the row holds exactly one hash, and this replaces it — so a
        resend is also the way to cut a link that was forwarded to the wrong
        person while still inviting the right one. The expiry restarts from
        now, because an invitation that arrives with a day left is one the
        recipient will not manage to use.

        The address and the role are not re-decided here: resending is "send
        that one again", and changing who is invited or what they get on
        arrival is a withdrawal plus a new invitation, which is two audit rows
        saying so.

        Raises:
            OrgAuthorizationError: The actor may not manage this organization's
                invitations.
            InviteError: No such invitation in this organization.
            InviteConsumedError: It has been accepted or withdrawn — there is
                nothing live to resend.
        """
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        token_hash, raw_token = self._mint_invite_token()
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_MEMBER_ADD)
            invite = await self._scoped_invite(tx, org_id, invite_id)
            await self._require_invite_rank(tx, actor, org_id, invite)
            _refuse_finished(
                invite,
                accepted="that invitation has already been accepted; there is "
                "nothing to resend.",
                withdrawn="that invitation was withdrawn; issue a new one instead.",
            )
            # A resend is a send: it is held to the same hourly limit, or
            # resending one address in a loop is a way around it.
            await self._require_send_quota(tx, org_id)

            expires_at = utc_now() + self.invite_ttl
            reissued = await (
                self._invites(tx)
                .filter(id=invite.id, accepted_at__isnull=True, revoked_at__isnull=True)
                .update(token_hash=token_hash, expires_at=expires_at, returning=["id"])
            )
            if not reissued:
                raise InviteConsumedError("that invitation is no longer live.")
            invite.token_hash = token_hash
            invite.expires_at = expires_at

            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "resend_invite",
                EntityRef(INVITE_TARGET, invite.id),
                {"org_id": org_id, "email": invite.email},
                tenant=TenantKey.org(org_id),
            )
            roles = await self._invite_roles(tx, invite)
            effects.count(_invites_total, ("resent",))
            effects.fire(
                invite_created,
                org_id,
                org_id=org_id,
                invite=invite,
                email=invite.email,
                roles=roles,
                actor_user_id=actor_id,
            )
            if self.invite_delivery is not None:
                effects.deliver(
                    self.invite_delivery,
                    self._invite_message(
                        invite, record, actor, roles[0], raw_token, resent=True
                    ),
                )
                return invite, None
        return invite, raw_token

    async def _withdraw_invites_for(self, tx, org_id: int, user_id: int, actor) -> int:
        """Withdraw every live invitation in ``org_id`` that ``user_id`` could
        accept — addressed to their account, or to their email address.
        Returns how many."""
        row = await User.objects.using(tx).filter(id=user_id).first()
        address = invite_address(row.email or "") if row is not None else ""
        live = self._live_invites(tx, org_id)
        by_account = live.filter(invitee_user_id=user_id)
        withdrawn = await by_account.update(
            revoked_at=utc_now(), revoked_by_user_id=_user_id(actor)
        )
        if address:
            withdrawn += await live.filter(
                email=address, invitee_user_id__isnull=True
            ).update(revoked_at=utc_now(), revoked_by_user_id=_user_id(actor))
        return withdrawn

    async def _scoped_invite(self, tx, org_id: int, invite_id: int) -> OrgInvite:
        """One invitation of ONE organization, or a refusal that names neither.

        The organization is part of the lookup rather than checked afterwards,
        so an id belonging to somebody else's organization is indistinguishable
        from an id that does not exist — an administrator cannot walk the
        invitation table of a deployment they hold one organization in.
        """
        invite = (
            await self._invites(tx).filter(id=int(invite_id), org_id=org_id).first()
        )
        if invite is None:
            raise InviteError(f"organization {org_id} has no invitation {invite_id}.")
        return invite

    async def _require_invite_rank(
        self, tx, actor, org_id: int, invite: OrgInvite
    ) -> None:
        """Refuse managing an invitation whose role outranks the actor.

        A resend hands out a fresh credential for the invitation's role, so it
        is conferring that role as much as issuing it was; withdrawing one is
        overriding whoever issued it.
        """
        if invite.role_group_id is None:
            return
        group = await Group.objects.using(tx).filter(id=invite.role_group_id).first()
        if group is not None:
            await self._require_rank_over(tx, actor, org_id, (group,), None)

    # ── Role catalog ─────────────────────────────────────────────────────

    async def role_catalog(self, actor, org) -> list[RoleCatalogEntry]:
        """Every role the organization may grant, with its rank, its
        permissions, and whether the actor may confer it.

        The catalog's templates (and every role an application registered)
        plus the organization's own roles (:meth:`create_role`), highest rank
        first. ``permissions`` are the ``model.codename`` grants the role's
        group carries, read from the database — what holding it does, not
        what it was declared with. ``assignable`` is the rank ceiling
        :meth:`set_roles` applies: at or below the actor's own highest rank.

        Requires membership and ``organization.view``. A fixed number of
        statements, whatever the catalog's size.
        """
        org_id = _org_id(org)
        db = self.db
        await self._require_perm(db, actor, org_id, PERM_ORG_VIEW)
        ceiling = await self._actor_rank(db, actor, org_id)
        groups = (
            await Group.objects.using(db)
            .filter(org_rank__isnull=False)
            .filter(
                Q(tenant_id=None)
                | Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id)
            )
            .all()
        )
        # An organization-owned role shadows a template of the same name
        # inside the organization, as _role_group resolves it.
        by_name: dict[str, Group] = {}
        for group in sorted(groups, key=lambda g: g.tenant_id is not None):
            by_name[display_role(group.name)] = group
        permissions = await _group_permission_names(
            db, [g.id for g in by_name.values()]
        )
        entries = [
            RoleCatalogEntry(
                name=name,
                rank=group.org_rank or 0,
                permissions=tuple(sorted(permissions.get(group.id, ()))),
                assignable=(group.org_rank or 0) <= ceiling,
                owned=group.tenant_id is not None,
            )
            for name, group in by_name.items()
        ]
        return sorted(entries, key=lambda entry: (-entry.rank, entry.name))

    async def create_role(
        self,
        actor,
        org,
        name: str,
        *,
        rank: int,
        permissions: Sequence[str] = (),
    ) -> RoleCatalogEntry:
        """Define a role of the organization's own.

        Requires ``organization.change``. Nobody raises their own authority
        through it: the rank must be STRICTLY below the actor's own highest
        rank in the organization, and every permission must be one the actor
        holds there (``model.codename``, a permission that exists, and never
        an operator permission). The name is a new one — lowercase letters,
        digits, ``_`` and ``-`` — neither a catalog role's nor another role
        the organization owns, so a name inside the organization means one
        thing.

        The role is a group owned by the organization (its ``tenant_kind`` and ``tenant_id``),
        granted and ceilinged like every other organization role. Recorded in
        the organization's audit trail.

        Raises:
            OrgValidationError: A malformed name, rank or permission.
            OrgAuthorizationError: A rank or permission above the actor's.
            OrgPolicyError: The name is taken.
        """
        org_id = _org_id(org)
        _require_person(actor, "define organization roles")
        role_name = _role_name(name)
        wanted_rank = _role_rank(rank)
        perms = _qualified_permissions(permissions)
        if org_role(role_name) is not None:
            raise OrgPolicyError(
                f"{role_name!r} is a catalog role; an organization's own roles "
                f"take names of their own."
            )
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_CHANGE)
            await self._require_role_authority(tx, actor, org_id, wanted_rank, perms)
            checker = self._checker(tx, actor, effects)
            stored = role_group_name(role_name)
            if (
                await checker.get_group_by_name(stored, tenant=TenantKey.org(org_id))
                is not None
            ):
                raise OrgPolicyError(
                    f"organization {org_id} already has a role {role_name!r}."
                )
            group = await checker.create_group(
                stored, tenant=TenantKey.org(org_id), org_rank=wanted_rank
            )
            for qualified in sorted(perms):
                model_name, _, codename = qualified.partition(".")
                await checker.grant_group_perm(group.id, codename, model_name)
            await checker.record_audit(
                "create_role",
                EntityRef("group", group.id),
                {
                    "role": role_name,
                    "rank": wanted_rank,
                    "permissions": ",".join(sorted(perms)),
                },
                tenant=TenantKey.org(org_id),
            )
        return RoleCatalogEntry(
            name=role_name,
            rank=wanted_rank,
            permissions=tuple(sorted(perms)),
            assignable=True,
            owned=True,
        )

    async def update_role(
        self,
        actor,
        org,
        name: str,
        *,
        rank: int | None = None,
        permissions: Sequence[str] | None = None,
    ) -> RoleCatalogEntry:
        """Change one of the organization's own roles: its rank, its
        permissions, or both.

        Held to :meth:`create_role`'s rules on both sides: the role as it is
        must rank strictly below the actor (nobody edits a role they could not
        have created), and so must the rank it is given; every permission it
        is given must be one the actor holds. A permission change reaches
        every holder's session on its next request — the permission checker
        raises the organization's generation in this transaction, one row,
        however many hold the role, and no session outside the organization.
        The catalog's own roles are code, not data, and are not changed here.
        """
        org_id = _org_id(org)
        _require_person(actor, "define organization roles")
        role_name = _role_name(name)
        new_rank = None if rank is None else _role_rank(rank)
        new_perms = None if permissions is None else _qualified_permissions(permissions)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_CHANGE)
            group = await self._owned_role(tx, org_id, role_name)
            ceiling = await self._require_role_authority(
                tx,
                actor,
                org_id,
                max(group.org_rank or 0, new_rank or 0),
                new_perms or frozenset(),
            )
            checker = self._checker(tx, actor, effects)
            current = (await _group_permission_names(tx, [group.id])).get(
                group.id, set()
            )
            if new_rank is not None and new_rank != group.org_rank:
                await (
                    authority_objects(Group, OrgService)
                    .using(tx)
                    .filter(id=group.id)
                    .update(org_rank=new_rank)
                )
                group.org_rank = new_rank
            if new_perms is not None:
                for qualified in sorted(current - new_perms):
                    model_name, _, codename = qualified.partition(".")
                    await checker.revoke_group_perm(group.id, codename, model_name)
                for qualified in sorted(new_perms - current):
                    model_name, _, codename = qualified.partition(".")
                    await checker.grant_group_perm(group.id, codename, model_name)
                current = set(new_perms)
            await checker.record_audit(
                "update_role",
                EntityRef("group", group.id),
                {
                    "role": role_name,
                    "rank": group.org_rank,
                    "permissions": ",".join(sorted(current)),
                },
                tenant=TenantKey.org(org_id),
            )
        return RoleCatalogEntry(
            name=role_name,
            rank=group.org_rank or 0,
            permissions=tuple(sorted(current)),
            assignable=(group.org_rank or 0) <= ceiling,
            owned=True,
        )

    async def delete_role(self, actor, org, name: str) -> None:
        """Delete one of the organization's own roles.

        Ranked like :meth:`update_role`. Refused (409) while anybody holds it
        or a live invitation would confer it — deleting it then would take
        authority away from people, or change what an invitation grants,
        without a write that names them; withdraw those first.
        """
        org_id = _org_id(org)
        _require_person(actor, "define organization roles")
        role_name = _role_name(name)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_CHANGE)
            group = await self._owned_role(tx, org_id, role_name)
            await self._require_role_authority(
                tx, actor, org_id, group.org_rank or 0, frozenset()
            )
            held = await UserGroup.objects.using(tx).filter(group_id=group.id).count()
            pending = (
                await self._live_invites(tx, org_id)
                .filter(role_group_id=group.id)
                .count()
            )
            if held or pending:
                raise OrgPolicyError(
                    f"role {role_name!r} is held by {held} member(s) and conferred "
                    f"by {pending} live invitation(s); re-role them and withdraw "
                    f"the invitations before deleting it."
                )
            await (
                authority_objects(Group, OrgService)
                .using(tx)
                .filter(id=group.id)
                .delete()
            )
            await self._checker(tx, actor, effects).record_audit(
                "delete_role",
                EntityRef("group", group.id),
                {"role": role_name},
                tenant=TenantKey.org(org_id),
            )

    async def _owned_role(self, tx, org_id: int, role_name: str) -> Group:
        """One of the organization's OWN roles, or the refusal naming it."""
        group = await PermissionChecker(tx).get_group_by_name(
            role_group_name(role_name), tenant=TenantKey.org(org_id)
        )
        if group is None or group.org_rank is None:
            raise OrgPolicyError(
                f"organization {org_id} owns no role {role_name!r}; the catalog's "
                f"roles are code and change only there."
            )
        return group

    async def _require_role_authority(
        self,
        tx,
        actor,
        org_id: int,
        rank: int,
        permissions: frozenset[str],
    ) -> int:
        """Refuse defining a role the actor could not hold themselves.

        The rank strictly below the actor's own highest rank in the
        organization (a site superuser counts as an owner), and every
        permission one the actor holds there. Returns the actor's ceiling.
        """
        ceiling = await self._actor_rank(tx, actor, org_id)
        if rank >= ceiling:
            raise OrgAuthorizationError(
                f"a role you define or change must rank strictly below your own "
                f"rank ({ceiling}) in organization {org_id}; {rank} does not."
            )
        known = await _existing_permissions(tx, permissions)
        missing = sorted(permissions - known)
        if missing:
            raise OrgValidationError(
                "permissions", f"{missing} name no permission that exists."
            )
        if permissions and not (isinstance(actor, User) and actor.is_superuser):
            held = (
                await PermissionChecker(tx).roles_and_scoped_permissions(
                    _user_id(actor), permissions_in=TenantKey.org(org_id)
                )
            ).permissions
            beyond = sorted(permissions - held)
            if beyond:
                raise OrgAuthorizationError(
                    f"a role you define may carry only permissions you hold in "
                    f"organization {org_id}; {beyond} are not yours."
                )
        return ceiling

    # ── Roster reads ─────────────────────────────────────────────────────

    async def roster(
        self,
        org,
        *,
        state: MembershipState | None = None,
        role: str | None = None,
        search: str | None = None,
        cursor: str | None = None,
        limit: int = ROSTER_DEFAULT_PAGE,
        with_email: bool = True,
    ) -> KeysetPage[RosterEntry]:
        """One keyset page of the organization's members with their identity,
        state and roles — see :func:`hyperdjango.orgs.roster.roster`.

        A read for application code, so it authorizes nothing: the route in
        front of it (``GET /orgs/{slug}/members``) requires membership, and
        decides ``with_email`` from whether the caller may add members.
        """
        return await roster_page(
            self.db,
            _org_id(org),
            state=state,
            role=role,
            search=search,
            cursor=cursor,
            limit=limit,
            with_email=with_email,
        )

    async def member_roles(self, org, user_ids: list[int]) -> dict[int, list[str]]:
        """The roles the organization conferred on each of ``user_ids``, in two
        statements whatever their number — see
        :func:`hyperdjango.orgs.roster.member_roles`."""
        return await roster_member_roles(self.db, _org_id(org), user_ids)

    async def role_holders(self, org, role: str) -> set[int]:
        """The ACTIVE members holding ``role`` in the organization — see
        :func:`hyperdjango.orgs.roster.role_holders`."""
        return await roster_role_holders(self.db, _org_id(org), role)

    async def active_members(self, org, user_ids: list[int]) -> set[int]:
        """Which of ``user_ids`` are ACTIVE members of the organization, in one
        statement — see :func:`hyperdjango.orgs.roster.active_members`."""
        return await roster_active_members(self.db, _org_id(org), user_ids)

    async def invite_role_names(self, invites: Sequence[OrgInvite]) -> dict[int, str]:
        """The role each invitation confers, by catalog name, keyed by invite id.

        One statement for the whole page, however many invitations it holds —
        a listing renders the role a person will receive, not the RBAC group id
        the row stores. An invitation whose group is gone confers ``member``,
        which is what accepting it does (:meth:`_invite_roles`).
        """
        group_ids = {i.role_group_id for i in invites if i.role_group_id is not None}
        names: dict[int, str] = {}
        if group_ids:
            rows = (
                await Group.objects.using(self.db)
                .filter(id__in=sorted(group_ids))
                .values("id", "name")
                .all()
            )
            names = {row["id"]: display_role(row["name"]) for row in rows}
        return {
            invite.id: names.get(invite.role_group_id or 0, MEMBER_ROLE)
            for invite in invites
        }

    async def _invite_roles(self, tx, invite: OrgInvite) -> list[str]:
        """The role names an invitation confers on acceptance."""
        if invite.role_group_id is None:
            return [MEMBER_ROLE]
        group = await Group.objects.using(tx).filter(id=invite.role_group_id).first()
        return [MEMBER_ROLE if group is None else display_role(group.name)]

    # ── Ownership, switching, plans ──────────────────────────────────────

    async def transfer_ownership(
        self, actor, org, to_user, *, from_user=None
    ) -> Organization:
        """Move ownership from ``actor`` to another active member.

        Owner-only, checked by role name rather than by permission: ownership is
        a question about the ``owner`` role itself, and an admin holding every
        organization permission still may not hand the organization away.

        ``from_user`` is the operator's form: an account holding
        ``organization.operate`` (or a site superuser) moves ownership FROM a
        named owner to another member — the repair for an owner who left the
        company, which the owner themselves can no longer perform. Anybody else
        passing ``from_user`` other than themselves is refused.

        The owner role moves in one transaction — granted to the new owner
        before it is revoked from the old one, so the organization is never
        momentarily ownerless — and ``owner_user_id`` follows it. The
        organization's row lock is taken first, so a transfer cannot interleave
        with the recipient being suspended or removed.
        """
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        to_id = _user_id(to_user)
        from_id = actor_id if from_user is None else _user_id(from_user)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            _refuse_personal(record, "be transferred")
            if from_id != actor_id:
                if not await self._is_operator(actor, PERM_ORG_OPERATE):
                    raise OrgAuthorizationError(
                        "moving ownership away from somebody else is an operator "
                        "action (organization.operate)."
                    )
                if from_id not in await self._owner_ids(tx, org_id):
                    raise OrgPolicyError(
                        f"user {from_id} is not an active owner of organization "
                        f"{org_id}."
                    )
            else:
                await self._require_owner(tx, actor, org_id)
            target = await self._membership(tx, to_id, org_id)
            if target is None or target.state is not MembershipState.ACTIVE:
                raise OrgPolicyError(
                    f"user {to_id} is not an active member of organization "
                    f"{org_id} and cannot own it."
                )

            checker = self._checker(tx, actor, effects)
            owner = await self._role_group(checker, OWNER_ROLE, org_id)
            await checker.grant_role(to_id, owner, tenant=TenantKey.org(org_id))
            if to_id != from_id:
                await checker.revoke_role(from_id, owner, tenant=TenantKey.org(org_id))
            record.owner_user_id = to_id
            await record.save(db=tx)

            await checker.record_audit(
                "transfer_ownership",
                EntityRef("organization", org_id),
                {"from_user_id": from_id, "to_user_id": to_id},
                tenant=TenantKey.org(org_id),
            )

            effects.touch(from_id)
            effects.touch(to_id)
            effects.count(_membership_writes_total, ("ownership_transferred",))
            effects.fire(
                ownership_transferred,
                org_id,
                org_id=org_id,
                from_user_id=from_id,
                to_user_id=to_id,
            )
            effects.fire(
                membership_changed,
                org_id,
                org_id=org_id,
                user_id=to_id,
                action="roles_changed",
                actor_user_id=actor_id,
                roles=await self._role_names(tx, to_id, org_id),
            )
        return record

    async def set_org_active(
        self, actor, org, active: bool, *, reason: str = ""
    ) -> Organization:
        """Take an organization out of service, or return it to service.

        Owner-only by role, like :meth:`transfer_ownership`: this is the
        organization's kill switch, not one more thing an administrator of it
        may do. Deactivating records a ``deactivated`` event on the
        organization's status timeline — its start, the actor, ``reason`` —
        and reactivating ends it, recording who ended it and why. Session
        materialization omits an organization out of service, the tenant
        resolver refuses a claim on one and the key middleware refuses a key
        belonging to one, so this stops every path into it.

        It is the OWNER's switch and only ever ends the owner's own
        deactivation: an operator's suspension (:meth:`suspend_org`) is a
        separate category that reactivating does not lift, and a scheduled
        deletion is ended by :meth:`cancel_deletion`, not here.

        Deactivating raises the organization's generation — one row, in this
        transaction, whatever the member count — so the next request of every
        live session carrying it re-materializes without the organization
        instead of acting on one frozen in before the switch, and no other
        session on the platform rebuilds. Reactivating raises it too, so access
        comes back just as promptly.

        Asking for the state it is already in changes nothing: no event, no
        generation bump and no signal, so a repeated admin action cannot log
        every member out again.

        Fires :data:`~hyperdjango.orgs.signals.org_changed` after commit with
        ``action`` ``"deactivated"`` or ``"reactivated"``.
        """
        reason = _reason(reason)
        org_id = _org_id(org)
        verb = "reactivate an organization" if active else "deactivate it"
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            await self._require_owner(tx, actor, org_id, verb)
            holding = await record.get_status(LIFECYCLE, db=tx)
            if active:
                if holding is None:
                    return record
                if holding.status == PENDING_DELETION:
                    raise OrgPolicyError(
                        f"organization {org_id} is scheduled for deletion; "
                        f"cancel_deletion returns it to service."
                    )
                await record.clear_status(
                    LIFECYCLE, reason=reason, actor_id=_user_id(actor), db=tx
                )
            else:
                if holding is not None:
                    return record
                await record.set_status(
                    LIFECYCLE,
                    DEACTIVATED,
                    reason=reason,
                    actor_id=_user_id(actor),
                    tenant_id=org_id,
                    db=tx,
                )
            await self._announce_lifecycle(
                tx,
                effects,
                actor,
                record,
                "reactivated" if active else "deactivated",
                "set_org_active",
                {"active": active, "reason": reason},
            )
        return record

    async def suspend_org(self, actor, org, *, reason: str = "") -> Organization:
        """Suspend an organization: the operator's switch, beside the owner's.

        An operator action (``organization.operate`` — a site superuser, an
        account holding it site-wide, or a system actor such as a billing
        adapter suspending for non-payment). Recorded as a ``suspended`` event
        in the organization's ``suspension`` category with the actor and
        ``reason``; the organization is out of service until
        :meth:`unsuspend_org`, whatever its owner does — reactivating a
        deactivation does not lift it. The same generation bump, cache drop,
        audit row and ``org_changed`` (``action="suspended"``) as a
        deactivation. Suspending one already suspended changes nothing.
        """
        return await self._set_suspended(actor, org, True, reason)

    async def unsuspend_org(self, actor, org, *, reason: str = "") -> Organization:
        """Lift the operator's suspension (``organization.operate``). The owner's
        own deactivation, if any, still holds. ``org_changed`` with
        ``action="unsuspended"``."""
        return await self._set_suspended(actor, org, False, reason)

    async def _set_suspended(
        self, actor, org, suspended: bool, reason: str
    ) -> Organization:
        reason = _reason(reason)
        org_id = _org_id(org)
        await self._require_operator(actor, PERM_ORG_OPERATE)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            holding = await record.get_status(SUSPENSION, db=tx)
            if (holding is not None) == suspended:
                return record
            if suspended:
                await record.set_status(
                    SUSPENSION,
                    SUSPENDED,
                    reason=reason,
                    actor_id=_user_id(actor),
                    tenant_id=org_id,
                    db=tx,
                )
            else:
                await record.clear_status(
                    SUSPENSION, reason=reason, actor_id=_user_id(actor), db=tx
                )
            await self._announce_lifecycle(
                tx,
                effects,
                actor,
                record,
                "suspended" if suspended else "unsuspended",
                "suspend_org" if suspended else "unsuspend_org",
                {"reason": reason},
            )
        return record

    async def _announce_lifecycle(
        self,
        tx,
        effects: _PendingEffects,
        actor,
        record: Organization,
        action: str,
        audit_action: str,
        detail: dict[str, str | int | bool | None],
    ) -> None:
        """What every change to an organization's service state owes.

        The verified-key cache carries whether the organization is in service,
        so its entries are dropped after COMMIT — the switch reaches machine
        callers as promptly as members. The organization's own generation,
        one row raised in this transaction and published after COMMIT, reaches
        every live session that carries the organization — each compares its
        stamp on its next request and rebuilds itself — and no other session
        on the platform (it used to raise each member's epoch — one write per
        member, after commit — so a large organization cost time proportional
        to its size). The audit row, the lifecycle counter and ``org_changed``.
        """
        org_id = record.id
        effects.invalidate(org_id=org_id)
        await self._checker(tx, actor, effects).record_audit(
            audit_action,
            EntityRef("organization", org_id),
            detail,
            tenant=TenantKey.org(org_id),
        )
        await bump_org_generation(tx, org_id)
        effects.count(_org_lifecycle_total, (action,))
        effects.fire(
            org_changed,
            org_id,
            org_id=org_id,
            org=record,
            actor_user_id=_user_id(actor),
            action=action,
        )

    async def lifecycle_history(
        self, actor, org, *, limit: int = DEFAULT_LIST_PAGE
    ) -> list[StatusRecord]:
        """The organization's service history, newest first: every
        deactivation, suspension and scheduled deletion, with its start, its
        end, who did each and why.

        Requires ``organization.audit`` inside the organization (``owner`` and
        ``admin``) — the same audience as the audit trail it complements.
        Read-only; one indexed read.
        """
        org_id = _org_id(org)
        db = self.db
        await self._require_perm(db, actor, org_id, PERM_ORG_AUDIT)
        record = await self._orgs(db).defer(*ORG_BLOB_COLUMNS).filter(id=org_id).first()
        if record is None:
            raise OrgPolicyError(f"organization {org_id} does not exist.")
        return await record.get_status_history(limit=_page_size(limit), db=db)

    # ── Deletion ─────────────────────────────────────────────────────────

    async def schedule_deletion(
        self,
        actor,
        org,
        *,
        grace: timedelta = DEFAULT_DELETION_GRACE,
        reason: str = "",
    ) -> DeletionSchedule:
        """Schedule the organization's deletion ``grace`` from now.

        The owner's act (an ACTIVE owner of this organization holding
        ``organization.delete`` — the permission the owner role carries), or a
        platform operator's. It takes the organization out of service at
        once — a ``pending_deletion`` event on its timeline, replacing a
        deactivation if one holds, with the actor, the reason and the purge
        instant — with the same generation bump, key-cache drop and
        ``org_changed`` (``action="deletion_scheduled"``) as a deactivation.
        Until the grace runs out it can be cancelled (:meth:`cancel_deletion`)
        and exported (:meth:`export_organization`); after it,
        :meth:`purge_due_organizations` deletes it.

        ``grace`` is at least :data:`MIN_DELETION_GRACE` for an owner — a
        compromised owner account cannot delete an organization before anyone
        can notice — and at most :data:`MAX_DELETION_GRACE`; an operator may
        use any grace in that range down to zero. Scheduling one already
        scheduled changes nothing and returns the schedule that holds.
        """
        reason = _reason(reason)
        org_id = _org_id(org)
        operator = await self._is_operator(actor, PERM_ORG_OPERATE)
        floor = timedelta(0) if operator else MIN_DELETION_GRACE
        if not floor <= grace <= MAX_DELETION_GRACE:
            raise OrgValidationError(
                "grace",
                f"must be between {floor} and {MAX_DELETION_GRACE}, got {grace}.",
            )
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            await self._require_owner(tx, actor, org_id, "schedule its deletion")
            if not operator:
                await self._require_perm(tx, actor, org_id, PERM_ORG_DELETE)
            holding = await record.get_status(LIFECYCLE, db=tx)
            if holding is not None and holding.status == PENDING_DELETION:
                return DeletionSchedule(org_id, _purge_after(holding))
            purge_after = utc_now() + grace
            await record.set_status(
                LIFECYCLE,
                PENDING_DELETION,
                reason=reason,
                actor_id=_user_id(actor),
                due_at=purge_after,
                tenant_id=org_id,
                db=tx,
            )
            await self._announce_lifecycle(
                tx,
                effects,
                actor,
                record,
                "deletion_scheduled",
                "schedule_deletion",
                {"reason": reason, "purge_after": format_datetime(purge_after)},
            )
        return DeletionSchedule(org_id, purge_after)

    async def cancel_deletion(self, actor, org, *, reason: str = "") -> Organization:
        """Cancel a scheduled deletion inside its grace: the organization is in
        service again (unless an operator's suspension also holds).

        The owner's act, or a platform operator's — and reachable although the
        organization is out of service, since no request can claim it: the
        route is ``POST /org-deletions/{slug}/cancel``, the CLI
        ``hyper orgs cancel-deletion``. ``org_changed`` with
        ``action="deletion_canceled"``.

        Raises:
            OrgPolicyError: No deletion is scheduled (or it was already purged).
        """
        reason = _reason(reason)
        org_id = _org_id(org)
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id, require_active=False)
            await self._require_owner(tx, actor, org_id, "cancel its deletion")
            holding = await record.get_status(LIFECYCLE, db=tx)
            if holding is None or holding.status != PENDING_DELETION:
                raise OrgPolicyError(
                    f"organization {org_id} has no deletion scheduled."
                )
            await record.clear_status(
                LIFECYCLE, reason=reason, actor_id=_user_id(actor), db=tx
            )
            await self._announce_lifecycle(
                tx,
                effects,
                actor,
                record,
                "deletion_canceled",
                "cancel_deletion",
                {"reason": reason},
            )
        return record

    async def deletion_schedule(self, org) -> DeletionSchedule | None:
        """The organization's scheduled deletion, or None. A read."""
        org_id = _org_id(org)
        record = (
            await self._orgs(self.db).defer(*ORG_BLOB_COLUMNS).filter(id=org_id).first()
        )
        if record is None:
            return None
        holding = await record.get_status(LIFECYCLE, db=self.db)
        if holding is None or holding.status != PENDING_DELETION:
            return None
        return DeletionSchedule(org_id, _purge_after(holding))

    async def due_deletions(
        self, *, at: datetime | None = None, limit: int = DEFAULT_LIST_PAGE
    ) -> list[DeletionSchedule]:
        """Organizations whose deletion grace ran out by ``at`` (now), oldest
        first — what :meth:`purge_due_organizations` would delete. A read."""
        moment = at if at is not None else utc_now()
        rows = (
            await StatusEvent.objects.using(self.db)
            .filter(
                entity_type=ORG_ENTITY,
                category=LIFECYCLE,
                status=PENDING_DELETION,
                ended_at__isnull=True,
            )
            .filter(due_at__lte=moment)
            .order_by("started_at", "id")
            .limit(_page_size(limit))
            .all()
        )
        return [DeletionSchedule(row.entity_id, _due(row.due_at)) for row in rows]

    async def purge_due_organizations(
        self, actor, *, at: datetime | None = None, limit: int = DEFAULT_LIST_PAGE
    ) -> list[int]:
        """Delete the organizations whose deletion grace has run out.

        An operator action (``organization.operate`` — the ``hyper orgs``
        CLI's ``--actor system:<job>``, a scheduled task's system actor). Each
        organization is purged in a transaction of its own, under its row
        lock, after re-reading that its deletion is still scheduled and due:

        :data:`~hyperdjango.orgs.signals.org_purging` is sent INSIDE the
        transaction with ``db`` — where the application deletes its own
        ``TenantMixin`` rows — and a receiver that raises vetoes that one
        organization's purge (rolled back, logged, counted, retried on the
        next run) without stopping the others. Then the RBAC rows scoped to it
        (:meth:`~hyperdjango.auth.permissions.PermissionChecker.purge_tenant`,
        one generation bump), its members' and its own status events, and the
        organization row itself, which takes its memberships, invitations,
        subscription periods and API keys with it. Its meter accounts are
        deactivated, not deleted — recorded usage is a billing record. The
        audit trail is kept, with one ``purge_org`` row. ``org_purged`` fires
        after COMMIT.

        Returns the ids purged.
        """
        await self._require_operator(actor, PERM_ORG_OPERATE)
        moment = at if at is not None else utc_now()
        purged: list[int] = []
        for schedule in await self.due_deletions(at=moment, limit=limit):
            try:
                if await self._purge_one(actor, schedule.org_id, moment):
                    purged.append(schedule.org_id)
            # blind-except: one organization's purge failing — an application
            # receiver vetoing it, a constraint its own rows hold — must not
            # stop the others; its transaction rolled back, it stays scheduled
            # and is retried on the next run, and the failure is logged and
            # counted so an operator sees it.
            except Exception:
                _org_lifecycle_total.inc_tuple(("purge_failed",))
                logger.exception(
                    "purging organization {org_id} failed; it stays scheduled "
                    "and the next run retries it",
                    org_id=schedule.org_id,
                )
        return purged

    async def _purge_one(self, actor, org_id: int, moment: datetime) -> bool:
        """Delete one organization whose deletion is due. See
        :meth:`purge_due_organizations`."""
        async with self._write() as (tx, effects):
            record = await self._orgs(tx).filter(id=org_id).select_for_update().first()
            if record is None:
                return False
            holding = await record.get_status(LIFECYCLE, db=tx)
            if (
                holding is None
                or holding.status != PENDING_DELETION
                or _purge_after(holding) > moment
            ):
                return False
            await org_purging.send(org_id, org_id=org_id, org=record, db=tx)
            membership_ids = list(
                await self._memberships(tx)
                .filter(org_id=org_id)
                .values_list("id", flat=True)
                .all()
            )
            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "purge_org",
                EntityRef("organization", org_id),
                {"slug": record.slug, "members": len(membership_ids)},
                tenant=TenantKey.org(org_id),
            )
            await checker.purge_tenant(TenantKey.org(org_id))
            await deactivate_org_accounts(org_id, db=tx)
            await (
                authority_objects(StatusEvent, OrgService)
                .using(tx)
                .filter(entity_type=ORG_ENTITY, entity_id=org_id)
                .delete()
            )
            if membership_ids:
                await (
                    authority_objects(StatusEvent, OrgService)
                    .using(tx)
                    .filter(entity_type=MEMBERSHIP_ENTITY, entity_id__in=membership_ids)
                    .delete()
                )
            await self._orgs(tx).filter(id=org_id).delete()
            effects.invalidate(org_id=org_id)
            effects.count(_org_lifecycle_total, ("purged",))
            effects.fire(
                org_purged,
                org_id,
                org_id=org_id,
                slug=record.slug,
                actor_user_id=_user_id(actor),
            )
            tx.on_commit(lambda: invalidate_plan_cache(org_id))
        return True

    async def export_organization(self, actor, org) -> AsyncIterator[ExportChunk]:
        """Everything the platform and the application hold for the
        organization, as :class:`~hyperdjango.orgs.export.ExportChunk` pages.

        The owner's (an ACTIVE owner of this organization) or a platform
        operator's — including while its deletion is scheduled, which is when
        an owner most needs it. Authorized here, before the first row is read;
        iterate the result with ``async for``. Read-only; one page in memory
        at a time.
        """
        org_id = _org_id(org)
        db = self.db
        if not await self._orgs(db).filter(id=org_id).exists():
            raise OrgPolicyError(f"organization {org_id} does not exist.")
        await self._require_owner(db, actor, org_id, "export it")
        return export_rows(org_id, db, api_key_model=self.api_key_model)

    async def switch(
        self, user_id: int, org_id: int, **extra: object
    ) -> dict[str, object]:
        """Rebuild a session with ``org_id`` active and announce the switch.

        Delegates to :func:`hyperdjango.orgs.session.switch_active_org`, the one
        authority for how an active organization is materialized: it rebuilds the
        session rather than mutating it, so roles and permissions can never
        disagree with the organization they were computed under. The
        ``org_switched`` signal goes through ``send_after_commit`` on this
        service's database: called outside a transaction its receivers run
        now; called inside one they run after its COMMIT, and not at all if
        it rolls back, so a receiver never acts on a switch whose surrounding
        work was undone.
        """
        session = await switch_active_org(user_id, self.db, org_id, **extra)
        await org_switched.send_after_commit(
            org_id,
            db=self.db,
            org_id=org_id,
            user_id=user_id,
            previous_org_id=extra.get("active_org_id"),
        )
        return session

    async def create_api_key(
        self,
        actor,
        org,
        *,
        name: str,
        scopes: str = "*",
        expires_at: datetime | str | None = None,
        within: frozenset[str] | None = None,
        service_role: str | None = None,
    ) -> tuple[OrgAPIKeyMixin, str]:
        """Mint an API key for an organization. The one key-minting authority.

        ``service_role`` mints a SERVICE ACCOUNT instead of a member's key: a
        key the organization owns (no creator), acting as that organization
        role — its authority is the role's permissions narrowed by the key's
        scopes, never unbounded, and it outlives no member because it belongs
        to none. Minting one needs ``apikey.manage`` (it is an integration of
        the organization's, not of the caller's), and the role must be one the
        actor could grant a person: an organization role at or below their own
        rank, and never ``owner`` — no machine owns an organization.

        Returns ``(key, raw_key)``. The raw key exists exactly once, here: the
        row keeps only a hash, and the value is never logged or carried on the
        signal, so ``api_key_created`` receivers can audit the minting without
        being handed the secret.

        Requires :data:`PERM_APIKEY_CREATE` (``apikey.create``) INSIDE the
        organization — held by ``owner``, ``admin`` and ``member``, so every
        member may set up their own integration, and removable from the
        ``member`` role by an application that wants keys to be an admin
        capability. The key records its creator, which is what
        ``OrgAPIKeyMixin.revoke_for_member`` cuts when they leave.

        The row is written by the key model's own signer
        (``SignedAPIKeyMixin.generate``, which owns reference generation,
        signing and hashing) — inside this service's transaction, bound to it,
        so authorizing and minting are one act. They were two: the transaction
        that checked the permission closed before the key was written, and a
        revocation landing in the gap still produced a working key.

        ``within`` is the scope set of the credential asking — the scopes of
        the API key a request presented, or None for a person. A key never
        mints a key wider than itself: requested scopes outside ``within`` are
        refused, and ``"*"`` only comes from a person or a ``"*"`` key.
        Otherwise a narrow key could mint an unrestricted one that outlives
        its own revocation.

        ``expires_at`` is parsed and checked before anything is written. It
        used to be passed through as an arbitrary string, and the verifier
        fails an unreadable expiry closed — so a typo minted a key that
        answered 201 and then 401 forever, with the reason nowhere. An expiry
        already in the past is refused for the same reason: it mints a
        credential that has never worked. ``ORG_API_KEY_MAX_LIFETIME_SECONDS``, when
        set, additionally bounds how far ahead one may reach.

        Raises:
            OrgPolicyError: The service was built without an ``api_key_model``,
                the key has no name, or ``expires_at`` is unreadable, already
                past, or beyond the configured maximum lifetime.
            OrgValidationError: A requested scope is not written to the
                platform's scope rule (``<area>.<verb>``, see
                :func:`~hyperdjango.identity.check_scope_name`).
            OrgAuthorizationError: The actor may not mint keys here.
        """
        if self.api_key_model is None:
            raise OrgPolicyError(
                "no api_key_model is configured; OrgService cannot mint API keys."
                " Pass api_key_model= to install_organizations(), or to OrgService() "
                "when building one directly."
            )
        if not name.strip():
            raise OrgPolicyError("an API key needs a name.")
        _require_person(actor, "mint an API key")
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        expiry = _validated_expiry(expires_at)
        requested = parse_scopes(scopes)
        for scope in requested:
            try:
                check_scope_name(scope)
            except ValueError as exc:
                raise OrgValidationError("scopes", str(exc)) from exc
        if within is not None and "*" not in within:
            if "*" in requested or not requested <= within:
                raise OrgAuthorizationError(
                    f"an API key may mint only keys within its own scopes "
                    f"({sorted(within)}); {scopes!r} reaches beyond them."
                )
        if service_role is not None and (
            not service_role or service_role == OWNER_ROLE
        ):
            raise OrgValidationError(
                "service_role",
                "a service account acts as an organization role other than owner.",
            )

        fields: dict[str, object] = {}
        if expiry is not None:
            # A TIMESTAMPTZ column stores the instant: the aware datetime is
            # bound as it is, and reads back as the same instant in UTC. The
            # zone the caller named is kept by the audit row below.
            fields["expires_at"] = expiry

        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            if service_role is None:
                await self._require_perm(tx, actor, org_id, PERM_APIKEY_CREATE)
                creator: int | None = actor_id
            else:
                await self._require_perm(tx, actor, org_id, PERM_APIKEY_MANAGE)
                # The same ceiling as granting the role to a person: nobody
                # mints a machine that outranks them.
                await self._require_grantable(tx, actor, org_id, (service_role,), None)
                fields["service_role"] = service_role
                creator = None
            result = await self.api_key_model.generate(
                db=tx,
                org_id=org_id,
                created_by_user_id=creator,
                name=name,
                scopes=scopes,
                **fields,
            )
            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "create_api_key",
                EntityRef("apikey", result.instance.id),
                {
                    "org_id": org_id,
                    "name": name,
                    "scopes": scopes,
                    "service_role": service_role or "",
                    # The caller's expiry, with its zone, as the audit record.
                    "expires_at": "" if expiry is None else format_datetime(expiry),
                },
                tenant=TenantKey.org(org_id),
            )
            effects.fire(
                api_key_created,
                org_id,
                org_id=org_id,
                api_key=result.instance,
                name=name,
                scopes=scopes,
                actor_user_id=actor_id,
            )
        return result.instance, result.raw_key

    async def rotate_api_key(
        self,
        actor,
        org,
        key_id: int,
        *,
        overlap: timedelta,
        expires_at: datetime | str | None = None,
    ) -> tuple[OrgAPIKeyMixin, str, OrgAPIKeyMixin]:
        """Replace a key with a fresh one, keeping the old one valid for
        ``overlap``.

        Returns ``(new_key, raw_key, old_key)``. The new key carries the old
        one's name, scopes, owner (the same creator, or the organization and
        the same service role) and records ``rotated_from_id``; ``expires_at``
        is the NEW key's expiry, checked like any minted key's. The old key is
        marked ``superseded_at`` and its ``expires_at`` brought forward to
        ``now + overlap`` (never pushed later than it already was) — an
        INTERVAL, so deployments that still hold the old key keep working
        until they have picked up the new one, and then it stops by itself
        with nothing left to remember to revoke. ``overlap=0`` retires it now.

        Authorized like revoking it: ``apikey.create`` for your own key,
        ``apikey.manage`` for anyone else's or the organization's. Only a
        person rotates. A superseded or revoked key cannot be rotated — rotate
        its successor.

        Raises:
            OrgValidationError: ``overlap`` negative or beyond
                ``MAX_ROTATION_OVERLAP``, or ``expires_at`` unusable.
            OrgPolicyError: No such live key in this organization, or it was
                already superseded, or its creator's account is gone.
        """
        if self.api_key_model is None:
            raise OrgPolicyError(
                "no api_key_model is configured; OrgService cannot rotate API keys."
            )
        _require_person(actor, "rotate an API key")
        if overlap < timedelta(0) or overlap > MAX_ROTATION_OVERLAP:
            raise OrgValidationError(
                "overlap",
                f"must be between 0 and {int(MAX_ROTATION_OVERLAP.total_seconds())} "
                f"seconds.",
            )
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        expiry = _validated_expiry(expires_at)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_VIEW)
            old = (
                await self.api_key_model.objects.using(tx)
                .filter(id=int(key_id), org_id=org_id, is_active=True)
                .first()
            )
            if old is None:
                raise OrgPolicyError(
                    f"organization {org_id} has no live API key {key_id}."
                )
            if old.superseded_at is not None:
                raise OrgPolicyError(
                    f"API key {key_id} was already rotated; rotate its successor."
                )
            if old.created_by_user_id is None and not old.org_owned:
                raise OrgPolicyError(
                    f"API key {key_id}'s creator no longer exists; it cannot be "
                    f"rotated, only revoked."
                )
            await self._require_perm(
                tx,
                actor,
                org_id,
                PERM_APIKEY_CREATE
                if actor_id is not None and old.created_by_user_id == actor_id
                else PERM_APIKEY_MANAGE,
            )
            now = utc_now()
            retire_at = now + overlap
            current = old.expires_at
            if current is not None and current < retire_at:
                retire_at = current
            # Superseded first: it releases the name the successor takes.
            superseded = await (
                self.api_key_model.objects.using(tx)
                .filter(id=old.id, is_active=True, superseded_at__isnull=True)
                .update(
                    superseded_at=now,
                    expires_at=retire_at,
                    returning=["id"],
                )
            )
            if not superseded:
                raise OrgPolicyError(f"API key {key_id} is no longer live.")
            old.superseded_at = now
            old.expires_at = retire_at
            fields: dict[str, object] = {
                "rotated_from_id": old.id,
                "service_role": old.service_role,
            }
            if expiry is not None:
                fields["expires_at"] = expiry
            result = await self.api_key_model.generate(
                db=tx,
                org_id=org_id,
                created_by_user_id=old.created_by_user_id,
                name=old.name,
                scopes=old.scopes,
                **fields,
            )
            # The old key's cached verification carries its old expiry; drop it
            # at commit so the overlap window binds at once.
            effects.invalidate(key_hash=old.key_hash)
            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "rotate_api_key",
                EntityRef("apikey", result.instance.id),
                {
                    "org_id": org_id,
                    "rotated_from_id": old.id,
                    "overlap_seconds": int(overlap.total_seconds()),
                    "old_expires_at": format_datetime(retire_at),
                },
                tenant=TenantKey.org(org_id),
            )
            effects.fire(
                api_key_created,
                org_id,
                org_id=org_id,
                api_key=result.instance,
                name=old.name,
                scopes=old.scopes,
                actor_user_id=actor_id,
            )
        return result.instance, result.raw_key, old

    async def list_api_keys(
        self,
        actor,
        org,
        *,
        include_revoked: bool = False,
        limit: int = DEFAULT_LIST_PAGE,
        cursor: str | None = None,
    ) -> KeysetPage[OrgAPIKeyMixin]:
        """One keyset page of the organization's API keys, oldest first.
        Never the secrets.

        ``limit`` rows at most (``1..REQUEST_MAX_LIMIT``); ``cursor`` is the
        previous page's ``next_cursor``, bound to this organization
        (:func:`~hyperdjango.orgs.roster.org_listing_scope`).

        Requires membership and ``organization.view``, which every role holds:
        seeing which integrations exist is part of seeing the organization.
        The rows carry a hash and a display prefix; the raw key existed once,
        in the response that minted it.

        Revoked keys are kept for the audit trail and omitted by default,
        because what an operator usually asks is "what is authenticating
        against us right now".
        """
        if self.api_key_model is None:
            raise OrgPolicyError(
                "no api_key_model is configured; OrgService cannot list API keys."
                " Pass api_key_model= to install_organizations(), or to OrgService() "
                "when building one directly."
            )
        org_id = _org_id(org)
        page = _page_size(limit)
        db = self.db
        await self._require_perm(db, actor, org_id, PERM_ORG_VIEW)
        qs = self.api_key_model.objects.using(db).filter(org_id=org_id)
        if not include_revoked:
            qs = qs.filter(is_active=True)
        return await keyset_page(
            qs,
            ordering="id",
            cursor=cursor,
            limit=page,
            scope=org_listing_scope(org_id),
        )

    async def revoke_api_key(self, actor, org, key_id: int) -> OrgAPIKeyMixin | None:
        """Revoke one of an organization's API keys. The one revocation path.

        Returns the key that was revoked, or None when the organization has no
        live key with that id — which is the answer a caller turns into a 404,
        and is also what makes revoking somebody else's key by id impossible:
        the row is matched by id AND organization, so the two are one query
        rather than a check followed by a write.

        Who may revoke depends on whose key it is. A member revokes a key they
        created with :data:`PERM_APIKEY_CREATE` — the permission that minted it,
        so an application that narrows minting narrows this with it. Anybody
        else's key needs :data:`PERM_APIKEY_MANAGE`, held by ``owner`` and
        ``admin``: every member may create integrations, and letting every
        member take down every integration — the owner's production key
        included — made any member an outage.

        The row is deactivated rather than deleted: the verifier checks the
        flag, and a deleted row would erase the trail of a key that existed.
        The cache drop and the ``api_key_revoked`` signal are held until the
        transaction commits, for the reason every announcement here is —
        telling every process to forget a key while the write is still open
        means one of them re-reads the unchanged row and re-caches it behind
        the drop.
        """
        if self.api_key_model is None:
            raise OrgPolicyError(
                "no api_key_model is configured; OrgService cannot revoke API keys."
                " Pass api_key_model= to install_organizations(), or to OrgService() "
                "when building one directly."
            )
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        async with self._write() as (tx, effects):
            # Revocation takes access away, so it applies to an organization
            # out of service too.
            await self._lock_org(tx, org_id, require_active=False)
            # Membership before the lookup, so a stranger learns nothing about
            # which key ids exist; the permission depends on the row.
            await self._require_perm(tx, actor, org_id, PERM_ORG_VIEW)
            record = (
                await self.api_key_model.objects.using(tx)
                .filter(id=key_id, org_id=org_id, is_active=True)
                .first()
            )
            if record is None:
                return None
            await self._require_perm(
                tx,
                actor,
                org_id,
                # "Your own key" is a key a PERSON created: an
                # organization-owned key (no creator) is nobody's own, so a
                # service account (no user id either) never matches it.
                PERM_APIKEY_CREATE
                if actor_id is not None and record.created_by_user_id == actor_id
                else PERM_APIKEY_MANAGE,
            )
            await self.api_key_model.deactivate(key_id, db=tx, announce=False)
            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "revoke_api_key",
                EntityRef("apikey", key_id),
                {"org_id": org_id, "key_prefix": record.key_prefix},
                tenant=TenantKey.org(org_id),
            )
            effects.invalidate(
                key_hash=record.key_hash,
                org_id=org_id,
                user_id=record.created_by_user_id,
            )
            effects.fire(
                api_key_revoked,
                org_id,
                org_id=org_id,
                key_id=key_id,
                key_prefix=record.key_prefix,
                count=1,
                actor_user_id=actor_id,
                reason="revoked",
            )
        return record

    async def set_plan(
        self,
        actor,
        org,
        plan_name: str,
        seats: int | None = None,
        *,
        valid_until: datetime | None | EllipsisType = ...,
        reason: str = "",
    ) -> SubscriptionPeriod:
        """Put an organization on a plan, from now.

        Two authorities, because two different parties choose plans. The
        customer chooses among the plans the application declared
        ``self_serve`` — ``subscription.change``, held by the organization's
        ``owner`` and ``billing`` roles. Everything else is the vendor's
        decision about the customer and needs the operator permission
        ``subscription.admin`` (see :meth:`_require_operator`): a plan that is
        not self-serve, ANY seat override — seats are the one limit the layer
        enforces by itself, and ``seats=0`` means unlimited — and the period's
        end (``valid_until``; ``None`` holds until replaced).

        The period holding now is closed at this instant and the next opened
        (:func:`hyperdjango.orgs.plans.set_plan`): the state and the end carry
        over unless the operator sets them, so a customer choosing a plan out
        of ``PAST_DUE`` stays past due and one switching plans inside a trial
        does not extend it. The quotas are projected in this transaction and
        ``subscription_changed`` is sent after it commits. The write is
        recorded in the RBAC audit trail, naming the actor.

        Raises:
            OrgAuthorizationError: The actor may not make this change.
            LookupError: ``plan_name`` is not a declared plan.
        """
        registry = self._require_registry("set a plan")
        org_id = _org_id(org)
        plan = registry.get(plan_name)
        async with self._write() as (tx, effects):
            # Billing continues for an organization out of service — a vendor
            # cancels or downgrades a deactivated customer too.
            await self._lock_org(tx, org_id, require_active=False)
            if seats is not None or valid_until is not ... or not plan.self_serve:
                await self._require_operator(actor, PERM_SUBSCRIPTION_ADMIN)
            else:
                await self._require_perm(tx, actor, org_id, PERM_SUBSCRIPTION_CHANGE)
            period = await set_plan(
                org_id,
                plan_name,
                registry,
                engine=self.engine,
                seats=seats,
                valid_until=valid_until,
                by=_user_id(actor),
                reason=reason,
                db=tx,
            )
            await self._audit_period(
                tx, effects, actor, "set_plan", period, seat_override=seats is not None
            )
            return period

    async def start_trial(
        self,
        actor,
        org,
        plan_name: str,
        *,
        length: timedelta,
        seats: int | None = None,
        reason: str = "",
    ) -> SubscriptionPeriod:
        """Put an organization on ``plan_name`` as a trial ending ``length`` from now.

        A ``TRIALING`` period with its end on it
        (:func:`hyperdjango.orgs.plans.start_trial`): the plan applies until
        then and not an instant after, with no job to run. An operator verb
        (``subscription.admin``) — a trial is a commercial offer, made by the
        vendor or its billing adapter, not something a customer grants itself
        as often as it likes. Audited like :meth:`set_plan`.
        """
        registry = self._require_registry("start a trial")
        org_id = _org_id(org)
        registry.get(plan_name)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id)
            await self._require_operator(actor, PERM_SUBSCRIPTION_ADMIN)
            period = await start_trial(
                org_id,
                plan_name,
                registry,
                length=length,
                engine=self.engine,
                seats=seats,
                by=_user_id(actor),
                reason=reason,
                db=tx,
            )
            await self._audit_period(
                tx,
                effects,
                actor,
                "start_trial",
                period,
                seat_override=seats is not None,
            )
            return period

    async def set_subscription_state(
        self,
        actor,
        org,
        state: SubscriptionState,
        *,
        valid_until: datetime | None | EllipsisType = ...,
        external_ref: str | None = None,
        reason: str = "",
    ) -> SubscriptionPeriod:
        """Move an organization's subscription to ``state``, from now.

        The authorized entry point a billing adapter calls when a trial
        converts, a payment fails, or a payment recovers — the write itself is
        :func:`hyperdjango.orgs.plans.set_subscription_state`, a new period in
        the new state. It is authorized by the operator permission
        ``subscription.admin``, which no organization role carries: the state
        is the vendor's record of whether the customer paid, and a customer
        able to set it could clear their own dunning. Audited in the same
        transaction; announced after it commits.
        """
        org_id = _org_id(org)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id, require_active=False)
            await self._require_operator(actor, PERM_SUBSCRIPTION_ADMIN)
            period = await set_subscription_state(
                org_id,
                state,
                valid_until=valid_until,
                external_ref=external_ref,
                by=_user_id(actor),
                reason=reason,
                db=tx,
            )
            await self._audit_period(
                tx, effects, actor, "set_subscription_state", period
            )
            return period

    async def cancel_subscription(
        self, actor, org, *, reason: str = "", at: datetime | None = None
    ) -> SubscriptionPeriod | None:
        """End an organization's subscription at ``at`` (default now).

        The holding period is closed (:func:`hyperdjango.orgs.plans.cancel_subscription`)
        and from then the organization acts under the default plan. An operator
        verb (``subscription.admin``): it is the billing adapter's record of a
        cancellation the provider reported. Returns the closed period, or None
        when none was holding. Audited; announced after commit.
        """
        org_id = _org_id(org)
        async with self._write() as (tx, effects):
            await self._lock_org(tx, org_id, require_active=False)
            await self._require_operator(actor, PERM_SUBSCRIPTION_ADMIN)
            closed = await cancel_subscription(
                org_id, at=at, by=_user_id(actor), reason=reason, db=tx
            )
            if closed is not None:
                await self._audit_period(
                    tx, effects, actor, "cancel_subscription", closed
                )
            return closed

    async def subscription_history(
        self, actor, org, *, limit: int = DEFAULT_LIST_PAGE
    ) -> list[SubscriptionPeriod]:
        """The organization's subscription periods, newest first.

        Requires ``subscription.change`` inside the organization (its
        ``owner`` and ``billing`` roles), or ``subscription.admin`` site-wide:
        what the organization was on, when, and why each period ended is its
        billing record. Read-only.
        """
        org_id = _org_id(org)
        db = self.db
        if not await self._is_operator(actor, PERM_SUBSCRIPTION_ADMIN):
            await self._require_perm(db, actor, org_id, PERM_SUBSCRIPTION_CHANGE)
        return await subscription_history(org_id, db, limit=_page_size(limit))

    async def _audit_period(
        self,
        tx,
        effects: _PendingEffects,
        actor,
        action: str,
        period: SubscriptionPeriod,
        *,
        seat_override: bool = False,
    ) -> None:
        """One audit row for a subscription write, naming the period it left."""
        await self._checker(tx, actor, effects).record_audit(
            action,
            EntityRef("subscription", period.org_id),
            {
                "org_id": period.org_id,
                "period_id": period.id,
                "plan": period.plan,
                "seats": period.seats,
                "seat_override": seat_override,
                "state": period.state.value,
                "valid_until": None
                if period.valid_until is None
                else format_datetime(period.valid_until),
                "external_ref": period.external_ref,
            },
            tenant=TenantKey.org(period.org_id),
        )

    def _require_registry(self, verb: str) -> PlanRegistry:
        """The service's plan registry, or the refusal naming what to configure."""
        if self.registry is None:
            raise OrgPolicyError(
                f"no PlanRegistry is configured; OrgService cannot {verb}."
                " Pass plans= to install_organizations(), or registry= to OrgService()."
            )
        return self.registry

    async def check_limit(
        self, org, feature: str, current: float
    ) -> tuple[bool, float, Enforcement]:
        """Check a non-metered cap on ``org`` against a value the caller knows.

        Returns ``(allowed, remaining, enforcement)``. The whole of the check
        is :func:`hyperdjango.orgs.plans.check_limit`; this exists because the
        service already holds the registry that function needs, so every caller
        that has a service stops threading its plans through by hand.

        Metered caps belong to metering — ``MeterEngine.check_quota`` counts the
        organization's whole subtree instead of trusting a passed-in number.
        """
        if self.registry is None:
            raise OrgPolicyError(
                "no PlanRegistry is configured; OrgService cannot check a limit."
                " Pass plans= to install_organizations(), or registry= to OrgService()."
            )
        return await check_limit(_org_id(org), feature, current, self.registry)

    async def rename(
        self,
        actor,
        org,
        *,
        name: str | None = None,
        slug: str | None = None,
        reason: str = "",
    ) -> Organization:
        """Rename an organization: its display name, its slug, or both.

        Requires ``organization.change``. A new slug is canonicalized and held
        to the same declaration a new organization's is, and refused while any
        other organization holds it — as its slug, or as a live alias
        (:class:`~hyperdjango.orgs.models.OrgSlugAlias`). The OLD slug becomes
        an alias for :data:`~hyperdjango.orgs.models.ORG_SLUG_ALIAS_LIFETIME`:
        a route naming it redirects the organization's members to the new one,
        and nobody else can take it until it ends; renaming back to one of the
        organization's own aliases ends that alias early. Both slugs' locks are
        taken, so a creation or another rename naming either waits.

        Every live session carries the organization's slug and name in its
        membership set, and the key cache carries them too, so the rename raises
        the policy generation once and drops the organization's cached keys:
        each re-materializes on its next request. Audited;
        :data:`~hyperdjango.orgs.signals.org_changed` fires with
        ``action="renamed"``, ``old_slug`` and ``new_slug`` after COMMIT.

        Raises:
            OrgValidationError: The name or slug violates its declaration, or
                neither was given.
            OrgPolicyError: The slug is taken.
        """
        reason = _reason(reason)
        org_id = _org_id(org)
        new_name = None if name is None else _validated(Organization, "name", name)
        new_slug = (
            None
            if slug is None
            else _validated(Organization, "slug", normalize_slug(slug))
        )
        if new_name is None and new_slug is None:
            raise OrgValidationError("name", "rename needs a new name or a new slug.")
        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_CHANGE)
            old_slug, old_name = record.slug, record.name
            changed: dict[str, str | int | bool | None] = {}
            if new_slug is not None and new_slug != old_slug:
                for held in sorted({old_slug, new_slug}):
                    await locked_key(tx, SLUG_LOCK_NAMESPACE, held)
                if await slug_held_elsewhere(tx, new_slug, org_id):
                    raise OrgPolicyError(f"organization slug {new_slug!r} is taken.")
                # Taking back a slug this organization used to have ends its
                # alias; the slug is the organization's own again.
                await OrgSlugAlias.close(
                    {"slug": new_slug},
                    by=_user_id(actor),
                    reason="slug taken back",
                    db=tx,
                )
                await OrgSlugAlias.open(
                    {"slug": old_slug},
                    valid_until=utc_now() + ORG_SLUG_ALIAS_LIFETIME,
                    org_id=org_id,
                    db=tx,
                )
                record.slug = new_slug
                changed["old_slug"] = old_slug
                changed["new_slug"] = new_slug
            if new_name is not None and new_name != old_name:
                record.name = new_name
                changed["old_name"] = old_name
                changed["new_name"] = new_name
            if not changed:
                return record
            await (
                self._orgs(tx)
                .filter(id=org_id)
                .update(slug=record.slug, name=record.name)
            )
            changed["reason"] = reason
            await self._checker(tx, actor, effects).record_audit(
                "rename_org",
                EntityRef("organization", org_id),
                changed,
                tenant=TenantKey.org(org_id),
            )
            await bump_org_generation(tx, org_id)
            effects.invalidate(org_id=org_id)
            effects.fire(
                org_changed,
                org_id,
                org_id=org_id,
                org=record,
                actor_user_id=_user_id(actor),
                action="renamed",
                old_slug=old_slug,
                new_slug=record.slug,
            )
        return record

    async def update_settings(
        self,
        actor,
        org,
        patch: dict[str, JSONValue] | None = None,
        *,
        public_metadata: dict[str, JSONValue] | None = None,
    ) -> Organization:
        """Merge ``patch`` into the organization's private settings, and
        ``public_metadata`` into its public metadata.

        A shallow merge each, so one caller writing its own key never erases
        another's; a key whose value is ``None`` is REMOVED rather than stored
        as null, which is how a setting goes back to its default without a
        second verb. Requires ``organization.change``, the same permission that
        renames it, because a settings key is organization configuration and
        anyone who may change one may change the other.

        The two maps are different audiences. ``settings`` is private: only
        members holding ``organization.view`` read it
        (:meth:`organization_settings`). ``public_metadata`` is what an
        application may show to anyone it chooses (:meth:`public_profile`) — a
        logo, a tagline — so nothing private should be put there. Neither
        rides a session.

        The keys are the application's — the framework declares none and reads
        none — so this is the supported way to keep per-organization
        configuration next to the organization instead of in a parallel table
        that nothing keeps in step with membership.

        Fires :data:`~hyperdjango.orgs.signals.org_changed` with ``action``
        ``"settings_changed"``, ``keys`` (the settings keys that moved) and
        ``public_keys`` (the public ones), so a receiver can invalidate
        whatever it derived from them without diffing the columns.
        """
        org_id = _org_id(org)
        actor_id = _user_id(actor)
        patches = {
            column: dict(given)
            for column, given in (
                ("settings", patch),
                ("public_metadata", public_metadata),
            )
            if given
        }
        if not patches:
            raise OrgValidationError(
                "settings", "update_settings needs at least one key to write."
            )
        # Each patch's own keys and values are checked before any database
        # work, by the same declaration its column carries, so a refusal names
        # the offending key rather than surfacing as a server error from the
        # bind (NaN) or from PostgreSQL (a NUL inside a string).
        for column, given in patches.items():
            _validated(
                Organization,
                column,
                {key: value for key, value in given.items() if value is not None},
            )

        async with self._write() as (tx, effects):
            record = await self._lock_org(tx, org_id)
            await self._require_perm(tx, actor, org_id, PERM_ORG_CHANGE)

            changed: dict[str, dict[str, JSONValue]] = {}
            for column, given in patches.items():
                current = (
                    record.settings if column == "settings" else record.public_metadata
                )
                merged = dict(current)
                for key, value in given.items():
                    if value is None:
                        merged.pop(key, None)
                    else:
                        merged[key] = value
                if merged != current:
                    # The merged whole is held to the column's bound as well:
                    # each patch can be small and the accumulation too large.
                    changed[column] = _validated(Organization, column, merged)
            if not changed:
                return record
            record.settings = changed.get("settings", record.settings)
            record.public_metadata = changed.get(
                "public_metadata", record.public_metadata
            )
            await record.save(db=tx)

            settings_keys = sorted(patches.get("settings", ()))
            public_keys = sorted(patches.get("public_metadata", ()))
            checker = self._checker(tx, actor, effects)
            await checker.record_audit(
                "update_settings",
                EntityRef("organization", org_id),
                {"keys": settings_keys, "public_keys": public_keys},
                tenant=TenantKey.org(org_id),
            )
            effects.fire(
                org_changed,
                org_id,
                org_id=org_id,
                org=record,
                actor_user_id=actor_id,
                action="settings_changed",
                keys=settings_keys,
                public_keys=public_keys,
            )
        return record

    async def organization_settings(self, actor, org) -> Organization:
        """The organization's row with both of its settings maps, for a member.

        Requires membership and ``organization.view`` — every seeded role
        holds it — because ``settings`` is the organization's own private
        configuration. Read-only, one row; it is the only read of the private
        map, so nothing else (a session, a principal, a listing) carries it.
        """
        org_id = _org_id(org)
        db = self.db
        await self._require_perm(db, actor, org_id, PERM_ORG_VIEW)
        record = await self._orgs(db).filter(id=org_id).first()
        if record is None or not await in_service(db, org_id):
            raise OrgPolicyError(f"organization {org_id} does not exist.")
        return record

    async def public_profile(self, slug: str) -> OrgPublicProfile | None:
        """What anyone may be shown about an active organization, by slug.

        Its slug, name and ``public_metadata`` — never ``settings``, never a
        member. No actor and no permission: an application decides who it
        exposes this to (a public page, an invitation landing page). Returns
        None for a slug no active organization holds, so a caller serving it
        publicly answers a missing one and a deactivated one the same way.
        One indexed read.
        """
        if not slug or len(slug) > ORG_SLUG_MAX_LENGTH:
            return None
        row = await self._orgs(self.db).defer("settings").filter(slug=slug).first()
        if row is None or not await in_service(self.db, row.id):
            return None
        return OrgPublicProfile(
            id=row.id,
            slug=row.slug,
            name=row.name,
            public_metadata=dict(row.public_metadata),
        )

    async def audit_trail(
        self,
        actor,
        org,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIST_PAGE,
    ) -> KeysetPage[ActivityEvent]:
        """One keyset page of the organization's activity trail, newest first.

        Every write this service makes records an event carrying the
        organization's kind and id (``tenant_kind`` + ``tenant_id``) —
        memberships, roles, invitations, keys, settings, the plan and the
        subscription's state — and so does every event an application records
        inside the organization (:func:`~hyperdjango.audit.record_activity`),
        so the trail is one indexed range read of ``hyper_activity_events``.
        ``limit`` rows at most (``1..REQUEST_MAX_LIMIT``); ``cursor`` is the
        previous page's ``next_cursor``, bound to this organization
        (:func:`~hyperdjango.orgs.roster.org_listing_scope`).

        Requires ``organization.audit`` inside the organization — held by the
        ``owner`` and ``admin`` roles: who changed what is the administrators'
        record, not something every member reads. Read-only.
        """
        org_id = _org_id(org)
        page = _page_size(limit)
        db = self.db
        await self._require_perm(db, actor, org_id, PERM_ORG_AUDIT)
        qs = ActivityEvent.objects.using(db).filter(
            tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id
        )
        return await keyset_page(
            qs,
            ordering="-id",
            cursor=cursor,
            limit=page,
            scope=org_listing_scope(org_id),
        )

    # ── Operator housekeeping ────────────────────────────────────────────

    async def purge_invites(self, actor, older_than: timedelta, *, org=None) -> int:
        """Delete invitations that ended more than ``older_than`` ago.

        Two kinds end without becoming a membership: one that ran out
        unaccepted and unwithdrawn (its token is already refused), and one that
        was withdrawn. Past ``older_than`` they are only history, and the
        withdrawal is already in the audit trail naming who withdrew it —
        which is why withdrawal marks rather than deletes in the first place.
        Accepted invitations are kept: they are the record of how a member
        arrived.

        An operator action (``organization.operate``), recorded as one audit
        row with the count. Scoped to one organization when ``org`` is given.
        Returns how many rows were deleted.
        """
        await self._require_operator(actor, PERM_ORG_OPERATE)
        cutoff = utc_now() - _nonnegative_age(older_than)
        async with self._write() as (tx, effects):
            base = self._invites(tx).filter(accepted_at__isnull=True)
            if org is not None:
                base = base.filter(org_id=_org_id(org))
            deleted = await base.filter(
                revoked_at__isnull=True, expires_at__lt=cutoff
            ).delete()
            deleted += await base.filter(revoked_at__lt=cutoff).delete()
            await self._checker(tx, actor, effects).record_audit(
                "purge_invites",
                _sweep_target(org),
                {
                    "org_id": None if org is None else _org_id(org),
                    "deleted": deleted,
                    "cutoff": format_datetime(cutoff),
                },
                tenant=None if org is None else TenantKey.org(_org_id(org)),
            )
        return deleted

    async def purge_api_keys(self, actor, older_than: timedelta, *, org=None) -> int:
        """Delete API keys revoked more than ``older_than`` ago.

        A revoked key authenticates nothing and is kept so the trail of a key
        that existed survives its revocation; past ``older_than`` the audit
        row written when it was revoked is that trail. Live keys — expired or
        not — are never deleted here: an expired key still marked active is
        revoked first (``revoke_api_key``), which writes its audit row.

        An operator action (``organization.operate``), recorded as one audit
        row with the count. Returns how many rows were deleted.
        """
        if self.api_key_model is None:
            raise OrgPolicyError(
                "no api_key_model is configured; OrgService cannot purge API keys."
            )
        await self._require_operator(actor, PERM_ORG_OPERATE)
        cutoff = utc_now() - _nonnegative_age(older_than)
        async with self._write() as (tx, effects):
            qs = self.api_key_model.objects.using(tx).filter(
                is_active=False, updated_at__lt=cutoff
            )
            if org is not None:
                qs = qs.filter(org_id=_org_id(org))
            deleted = await qs.delete()
            await self._checker(tx, actor, effects).record_audit(
                "purge_api_keys",
                _sweep_target(org),
                {
                    "org_id": None if org is None else _org_id(org),
                    "deleted": deleted,
                    "cutoff": format_datetime(cutoff),
                },
                tenant=None if org is None else TenantKey.org(_org_id(org)),
            )
        return deleted


def _sweep_target(org) -> EntityRef:
    """What an operator's housekeeping sweep is recorded against: the one
    organization it was scoped to, or every organization (the site's)."""
    if org is None:
        return EntityRef("site", "organizations")
    return EntityRef("organization", _org_id(org))


def _reason(reason: str) -> str:
    """A lifecycle reason as it is recorded: printable text, bounded.

    Refused rather than trimmed: a reason is what an operator reads months
    later to learn why, and a silently shortened one says something else.
    """
    if not isinstance(reason, str):
        raise OrgValidationError("reason", "must be text.")
    if len(reason) > ORG_REASON_MAX_LENGTH:
        raise OrgValidationError(
            "reason", f"is {len(reason)} characters; at most {ORG_REASON_MAX_LENGTH}."
        )
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 for ch in reason):
        raise OrgValidationError("reason", "contains a control character.")
    return reason


def _due(due_at: datetime | None) -> datetime:
    """The purge instant a ``pending_deletion`` event carries (its due_at,
    which the scheduling always writes)."""
    if due_at is None:
        raise ValueError("a pending_deletion event without a due_at")
    return due_at


def _purge_after(record: StatusRecord) -> datetime:
    """The purge instant a ``pending_deletion`` event carries."""
    return _due(record.due_at)


def _nonnegative_age(age: timedelta) -> timedelta:
    """A purge age, refused when negative (which would reach into the future)."""
    if age < timedelta(0):
        raise OrgValidationError("older_than", "must not be negative.")
    return age


# ── Personal organizations ───────────────────────────────────────────────

PERSONAL_ORG_DISPATCH_UID = "hyperdjango.orgs.personal_org"


def install_personal_org_hook(service: OrgService):
    """Auto-create a personal organization for every new user.

    Connects a ``post_save`` receiver on :class:`~hyperdjango.auth.user.User`
    that, for a newly CREATED user and only while ``policy.personal_org`` is on,
    creates an organization named after them with a slug derived from their
    username and de-duplicated against existing slugs.

    ``post_save`` receivers run once the user's write is visible — after the
    COMMIT of the transaction the save was made in, or at once for a save made
    outside one — which has two consequences worth knowing: the organization
    is created after the user row is committed (so the owner FK always
    resolves), and a user whose transaction rolls back never gets one, because
    the receiver never runs. The organization is created in a transaction of
    its own, so a failure there leaves the committed user without a personal
    organization rather than undoing the user; ``post_save`` dispatch is
    robust, so that failure is logged loudly and never turns a successful user
    creation into an error.

    Idempotent, and returns the receiver so a test or a second application can
    disconnect it; :func:`uninstall_personal_org_hook` does the same by name.
    """

    async def create_personal_org(sender, **kwargs) -> None:
        if not (isinstance(sender, type) and issubclass(sender, User)):
            return
        if not service.policy.personal_org or not kwargs["created"]:
            return
        user = kwargs["instance"]
        slug = await _unique_slug(service, _personal_slug_base(user))
        await service.create_org(
            user, slug, user.username[:ORG_NAME_MAX_LENGTH] or slug, personal=True
        )

    post_save.connect(create_personal_org, dispatch_uid=PERSONAL_ORG_DISPATCH_UID)
    return create_personal_org


def uninstall_personal_org_hook() -> bool:
    """Stop auto-creating personal organizations. True if a hook was removed."""
    return post_save.disconnect(dispatch_uid=PERSONAL_ORG_DISPATCH_UID)


def _personal_slug_base(user) -> str:
    """The slug a personal organization is derived from.

    The username's slug when it has one — cut to leave room for a ``-N``
    de-duplication suffix — and ``user-<id>`` when the username holds nothing
    a slug can carry. This is a DERIVATION the platform makes, not a slug
    somebody asked for, so falling back is right here where silently
    rewriting a requested slug is not.
    """
    try:
        base = normalize_slug(user.username)
    except OrgValidationError:
        return f"user-{user.id}"
    return base[: ORG_SLUG_MAX_LENGTH - 7].rstrip("-") or f"user-{user.id}"


async def _unique_slug(service: OrgService, base: str) -> str:
    """``base``, or the first ``base-N`` no organization holds — as its slug
    or as a live alias.

    Two accounts created concurrently from the same username can still collide
    on the unique index; that raises rather than silently producing a second
    organization with a taken slug.
    """
    candidate = base
    suffix = 2
    while await slug_held_elsewhere(service.db, candidate, None):
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


#: The ``locked_key`` namespace a slug is claimed under — by a creation or a
#: rename — so two writers naming one slug are ordered and the second sees the
#: first's organization or alias.
SLUG_LOCK_NAMESPACE = "hyperdjango.orgs.slug"


#: Whether a slug ($1) is held by an organization other than $2 (NULL: any) —
#: as its canonical slug, or as an alias whose interval contains $3. One round
#: trip, and it reads no organization row: the question used to load the whole
#: row, settings blob included, and then ask the alias ledger in a second
#: statement. The alias half is the ledger's own range expression, so the
#: table's exclusion index answers it.
_SLUG_HELD_SQL = (
    f"SELECT EXISTS (SELECT 1 FROM {qi(Organization._meta.table)} "
    f"WHERE {qi('slug')} = $1 AND {qi('id')} IS DISTINCT FROM $2) "
    f"OR EXISTS (SELECT 1 FROM {qi(OrgSlugAlias._meta.table)} "
    f"WHERE {qi(OrgSlugAlias._meta.table)}.{qi('slug')} = $1 "
    f"AND {qi('org_id')} IS DISTINCT FROM $2 "
    f"AND {LEDGER_SPAN.sql(OrgSlugAlias._meta.table)} @> $3::timestamptz)"
)


async def slug_held_elsewhere(db, slug: str, org_id: int | None) -> bool:
    """Whether an organization other than ``org_id`` holds ``slug`` — as its
    slug, or as an alias that has not ended."""
    return bool(await db.query_val(_SLUG_HELD_SQL, slug, org_id, utc_now()))


async def resolve_alias(db, slug: str) -> Organization | None:
    """The organization a live alias ``slug`` names, or None. Read on the
    path a canonical slug missed — never on a request that named one."""
    alias = await OrgSlugAlias.objects.using(db).filter(slug=slug).current().first()
    if alias is None:
        return None
    return (
        await Organization.objects.using(db)
        .defer(*ORG_BLOB_COLUMNS)
        .filter(id=alias.org_id)
        .first()
    )


# ── Small conversions ────────────────────────────────────────────────────


#: The unique constraints a lost race reaches, and the refusal its winner's
#: pre-check would have given. Matched by constraint name in the driver's
#: message, which PostgreSQL always includes for a unique violation.
_UNIQUE_REFUSALS: tuple[tuple[str, str], ...] = (
    ("hyper_organizations_slug_key", "that organization slug is taken."),
    (
        "idx_membership_org_state",
        "that user is already a member of the organization.",
    ),
    (
        "idx_membership_default",
        "the user's default organization changed concurrently; retry.",
    ),
    ("idx_org_personal_owner", "the user already has a personal organization."),
)


def _already_member(user_id: int, org_id: int, existing: Membership) -> OrgPolicyError:
    """The refusal for joining an organization the user already has a
    membership of, naming the verb that does apply."""
    if existing.state is MembershipState.ACTIVE:
        return OrgPolicyError(
            f"user {user_id} is already an active member of organization {org_id}."
        )
    return OrgPolicyError(
        f"user {user_id} is a suspended member of organization {org_id}; an "
        f"administrator returns them to service with unsuspend_member()."
    )


def _integrity_refusal(exc: IntegrityError) -> OrgPolicyError:
    """The named refusal for a constraint a write reached.

    A unique violation is the loser of a race the pre-check was right about;
    a foreign-key violation on a user column is a user deleted between the
    check and the write — the same answer as "no such user". Anything else
    is a write the service did not expect to be refused: it is still a 409
    rather than a 500, and the constraint's own message goes to the log, not
    to the caller.
    """
    text = str(exc)
    lowered = text.lower()
    if is_unique_violation(exc):
        for constraint, message in _UNIQUE_REFUSALS:
            if constraint in text:
                return OrgPolicyError(message)
        return OrgPolicyError("the write conflicts with an existing row.")
    if "foreign key" in lowered and "user" in lowered:
        return UnknownUserError("no such user.")
    logger.warning("organization write refused by a constraint: {err}", err=text)
    return OrgPolicyError("the write conflicts with the organization's stored state.")


#: A role an organization defines: a lowercase identifier, as the catalog's own
#: names are, short enough for a group name with its namespace.
_ROLE_NAME_PATTERN = immortal(re.compile(r"[a-z][a-z0-9_-]{0,62}\Z"))
_PERMISSION_NAME_MAX_LENGTH = 200


def _role_name(name: str) -> str:
    """An organization-defined role's name, or the refusal naming it."""
    if not isinstance(name, str) or not _ROLE_NAME_PATTERN.match(name):
        raise OrgValidationError(
            "name",
            "a role name is 1 to 63 lowercase letters, digits, '_' or '-', "
            "starting with a letter.",
        )
    return name


def _role_rank(rank: int) -> int:
    """An organization-defined role's rank: positive, below the owner's."""
    if isinstance(rank, bool) or not isinstance(rank, int) or not 0 < rank < OWNER_RANK:
        raise OrgValidationError(
            "rank", f"a role's rank is an integer from 1 to {OWNER_RANK - 1}."
        )
    return rank


def _qualified_permissions(permissions: Sequence[str]) -> frozenset[str]:
    """``model.codename`` permission names, bounded, never an operator's."""
    ceiling = max_in_list()
    if len(permissions) > ceiling:
        raise OrgValidationError(
            "permissions", f"at most {ceiling} permissions; got {len(permissions)}."
        )
    names: set[str] = set()
    for raw in permissions:
        model_name, dot, codename = (
            raw.partition(".") if isinstance(raw, str) else ("", "", "")
        )
        if (
            not dot
            or not model_name
            or not codename
            or len(raw) > _PERMISSION_NAME_MAX_LENGTH
        ):
            raise OrgValidationError(
                "permissions", f"{raw!r} is not a model.codename permission."
            )
        if raw in OPERATOR_PERMISSIONS:
            raise OrgValidationError(
                "permissions",
                f"{raw!r} is an operator permission; no organization role holds it.",
            )
        names.add(raw)
    return frozenset(names)


async def _existing_permissions(db, permissions: frozenset[str]) -> set[str]:
    """Which of ``permissions`` exist in the permission table. One statement."""
    if not permissions:
        return set()
    codenames = sorted({name.partition(".")[2] for name in permissions})
    rows = (
        await Permission.objects.using(db)
        .filter(codename__in=codenames)
        .values("codename", "model_name")
        .all()
    )
    return {f"{row['model_name']}.{row['codename']}" for row in rows} & set(permissions)


async def _group_permission_names(db, group_ids: list[int]) -> dict[int, set[str]]:
    """Each group's ``model.codename`` grants, for a set of groups. One
    statement for the grants and one for their permission rows."""
    if not group_ids:
        return {}
    grants = (
        await GroupPermission.objects.using(db)
        .filter(group_id__in=group_ids)
        .values("group_id", "permission_id")
        .all()
    )
    if not grants:
        return {}
    perms = {
        row["id"]: f"{row['model_name']}.{row['codename']}"
        for row in await Permission.objects.using(db)
        .filter(id__in=sorted({g["permission_id"] for g in grants}))
        .values("id", "codename", "model_name")
        .all()
    }
    by_group: dict[int, set[str]] = {}
    for grant in grants:
        name = perms.get(grant["permission_id"])
        if name is not None:
            by_group.setdefault(grant["group_id"], set()).add(name)
    return by_group


def _display_name(actor) -> str:
    """How an actor is shown to somebody they invited: their full name, else
    their username; empty for an actor given as a bare id."""
    if isinstance(actor, int):
        return ""
    if isinstance(actor, ServiceActor | SystemActor):
        return actor.display_name
    full = f"{actor.first_name} {actor.last_name}".strip()
    return full or actor.username or ""


def _user_id(user) -> int | None:
    """The id of a user given as a model instance, a session user, or an id;
    None for a :class:`~hyperdjango.orgs.principal.ServiceActor` or
    :class:`~hyperdjango.orgs.principal.SystemActor`, which is no user — the
    rows and signals that name an actor record it as nobody, and the audit
    trail by its ``username``."""
    if isinstance(user, int):
        return user
    return user.id


def _require_person(actor, verb: str) -> None:
    """Refuse a verb only a person performs, when a service account asks.

    Minting and rotating keys and defining roles create authority; a service
    account acting on its own role must not be able to widen itself or
    perpetuate itself past its own revocation.
    """
    if isinstance(actor, ServiceActor):
        raise OrgAuthorizationError(
            f"a service account may not {verb}; a member of the organization does."
        )
    if isinstance(actor, SystemActor):
        raise OrgAuthorizationError(f"{actor.username} may not {verb}; a person does.")


def _refuse_personal(org: Organization, verb: str) -> None:
    """A personal organization has one member, its owner: it may not ``verb``."""
    if org.is_personal:
        raise OrgPolicyError(
            f"organization {org.id} is its owner's personal organization and "
            f"cannot {verb}; create a team organization to work with others."
        )


def _is_platform_operator(actor) -> bool:
    """Whether ``actor`` operates the platform: a site superuser, or a system
    actor holding ``organization.operate``. Both administer any organization
    without being a member of it."""
    if isinstance(actor, SystemActor):
        return actor.holds(PERM_ORG_OPERATE)
    return isinstance(actor, User) and actor.is_superuser


def _org_id(org) -> int:
    """The id of an organization given as a model instance or an id."""
    if isinstance(org, int):
        return org
    return org.id


def _refuse_finished(invite: OrgInvite, *, accepted: str, withdrawn: str) -> None:
    """Refuse managing an invitation that has already ended."""
    if invite.accepted_at is not None:
        raise InviteConsumedError(accepted)
    if invite.revoked_at is not None:
        raise InviteConsumedError(withdrawn)


def _page_size(limit: int) -> int:
    """A listing's page size, refused outside ``1..REQUEST_MAX_LIMIT``
    (:data:`hyperdjango.limits.PAGE_LIMIT`)."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise OrgValidationError("limit", "must be an integer.")
    refused = PAGE_LIMIT.refusal(limit)
    if refused is not None:
        raise OrgValidationError("limit", f"{refused}.")
    return limit


def _as_utc(moment: datetime) -> datetime:
    """A stored timestamp as an aware UTC one, so comparisons never raise."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _validated_expiry(raw: datetime | str | None) -> datetime | None:
    """One ``expires_at`` as an aware UTC datetime, or None for "never".

    Refuses, before any row is written, the three values that mint a key that
    cannot work: one that is not a timestamp at all (the verifier fails an
    unreadable expiry closed, so the key 401s forever and says nothing about
    why), one already in the past, and one beyond
    ``ORG_API_KEY_MAX_LIFETIME_SECONDS`` when a deployment has set that bound.

    Raises:
        OrgPolicyError: Any of those three.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        parsed = raw
    else:
        try:
            parsed = parse_datetime(raw)
        except TypeError, ValueError:
            raise OrgValidationError(
                "expires_at",
                f"{raw!r} is not an ISO-8601 timestamp. A key minted with an "
                f"unreadable expiry is refused on every request it is ever "
                f"presented on.",
            ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        # A wall-clock time with no zone names no instant: read as UTC it is
        # hours off for every caller who meant their own zone, and the key
        # expires at a moment nobody chose.
        raise OrgValidationError(
            "expires_at",
            f"{raw!r} has no UTC offset; give the instant with its offset "
            f"(2031-01-01T00:00:00+00:00) or zone.",
        )
    # Kept in the caller's own zone: the audit row records the expiry the
    # caller gave, zone and all, and comparisons between aware datetimes are
    # made on the instant.
    moment = parsed
    now = utc_now()
    if moment <= now:
        raise OrgPolicyError(
            f"expires_at {format_datetime(moment)} is in the past; that key would "
            f"never authenticate a single request."
        )
    maximum = get_setting("ORG_API_KEY_MAX_LIFETIME_SECONDS")
    if maximum is not None and (moment - now) > timedelta(seconds=int(maximum)):
        raise OrgPolicyError(
            f"expires_at {format_datetime(moment)} is further ahead than "
            f"ORG_API_KEY_MAX_LIFETIME_SECONDS allows ({maximum} seconds)."
        )
    return moment


# The organization layer writes these core tables when it is installed: its
# role catalog and its members' grants, and its organizations' and memberships'
# status events (removed with the organization). Each core model declares its
# own writer; this adds OrgService beside it, at import, so the core never
# names this package. Its audit lines go through hyperdjango.audit's writer.
for _core_model in (Group, UserGroup, StatusEvent):
    extend_write_authority(_core_model, OrgService)
del _core_model

__all__ = [
    "ADMIN_ROLE",
    "BILLING_ROLE",
    "DEFAULT_DELETION_GRACE",
    "DEFAULT_INVITE_TTL",
    "DeletionSchedule",
    "MAX_DELETION_GRACE",
    "MIN_DELETION_GRACE",
    "DEFAULT_LIST_PAGE",
    "MAX_ROTATION_OVERLAP",
    "MEMBER_ROLE",
    "ORG_PERMISSIONS",
    "ORG_ROLE_PERMISSIONS",
    "OWNER_ROLE",
    "PERM_APIKEY_CREATE",
    "PERM_APIKEY_MANAGE",
    "InviteError",
    "InvitePreview",
    "InviteRateLimitError",
    "InviteResult",
    "LastOwnerError",
    "OrgAuthorizationError",
    "OrgInactiveError",
    "OrgPublicProfile",
    "OrgService",
    "OrgValidationError",
    "RoleCatalogEntry",
    "SeatLimitError",
    "SeatUsage",
    "UnknownUserError",
    "default_invite_engine",
    "ensure_org_roles",
    "install_personal_org_hook",
    "invite_address",
    "normalize_slug",
    "resolve_alias",
    "slug_held_elsewhere",
    "uninstall_personal_org_hook",
]
